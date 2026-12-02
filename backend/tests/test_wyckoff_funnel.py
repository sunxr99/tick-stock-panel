from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import polars as pl

from app.services.volume_profile import (
    DataGranularity,
    ProfileType,
    VolumeProfileEngine,
    VolumeProfileMode,
    VolumeProfileRequest,
)
from app.strategy.engine import (
    StrategyDataContext,
    StrategyEngine,
    _iter_wyckoff_v2,
    _run_wyckoff_v2_one,
)
from app.wyckoff.config import FunnelConfig
from app.wyckoff.funnel import FunnelResult, _liquid_enough, run_funnel
from app.wyckoff.v2 import WyckoffV2Config


def _history(multiplier: float) -> pd.DataFrame:
    close = np.linspace(10.0, 10.0 * multiplier, 120)
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2025-01-01", periods=120),
            "open": close * 0.995,
            "high": close * 1.02,
            "low": close * 0.98,
            "close": close,
            "volume": np.full(120, 1_000_000.0),
            "amount": close * 1_000_000.0,
            "pct_chg": pd.Series(close).pct_change().fillna(0.0) * 100,
        }
    )


def test_parallel_v2_replay_matches_serial_and_preserves_errors(tmp_path) -> None:
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ"]
    frames = {
        symbols[0]: _history(1.2),
        symbols[1]: _history(1.5),
        symbols[2]: _history(1.1).drop(columns="volume"),
    }
    config = WyckoffV2Config(range_detection_mode="adaptive")

    serial = list(_iter_wyckoff_v2(symbols, frames, config, workers=1, archive_root=tmp_path))
    parallel = list(_iter_wyckoff_v2(symbols, frames, config, workers=2, archive_root=tmp_path))

    assert [(symbol, analysis, error) for symbol, analysis, error, _, _, _ in parallel] == [
        (symbol, analysis, error) for symbol, analysis, error, _, _, _ in serial
    ]
    assert [row[0] for row in parallel] == symbols
    assert sum(row[5] for row in parallel) == 2
    assert parallel[2][1] is None
    assert "volume" in parallel[2][2]


def test_v2_replay_continues_if_range_archive_cannot_be_written(tmp_path) -> None:
    blocked = tmp_path / "not_a_directory"
    blocked.write_text("occupied", encoding="utf-8")
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    analysis, error, _, _, _ = _run_wyckoff_v2_one("000001.SZ", _history(1.2), cfg, blocked)
    assert error is None
    assert analysis is not None


def test_v2_full_archive_invalidates_revised_prices_and_config(tmp_path, monkeypatch) -> None:
    frame = _history(1.2)
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    initial, error, _, _, full_hit = _run_wyckoff_v2_one("000001.SZ", frame, cfg, tmp_path)
    assert error is None and initial is not None and full_hit == 0
    cached, error, _, _, full_hit = _run_wyckoff_v2_one("000001.SZ", frame, cfg, tmp_path)
    assert error is None and cached == initial and full_hit == 1

    with monkeypatch.context() as changed_code:
        changed_code.setattr("app.wyckoff.v2.replay_archive._algorithm_digest", lambda: "changed")
        recompiled, error, range_hits, _, full_hit = _run_wyckoff_v2_one(
            "000001.SZ", frame, cfg, tmp_path,
        )
        assert error is None and recompiled == initial
        assert full_hit == 0 and range_hits == 0
        from app.wyckoff.v2.replay_archive import AnalysisArchive
        assert AnalysisArchive(tmp_path, "000001.SZ", cfg, frame).load() == recompiled

    next(tmp_path.glob("*.analysis.json.gz")).write_bytes(b"invalid gzip archive")
    recovered, error, _, _, full_hit = _run_wyckoff_v2_one("000001.SZ", frame, cfg, tmp_path)
    assert error is None and recovered == initial and full_hit == 0

    revised = frame.copy()
    revised.loc[60, "close"] += 0.1
    changed, error, _, _, full_hit = _run_wyckoff_v2_one("000001.SZ", revised, cfg, tmp_path)
    assert error is None and changed is not None and full_hit == 0
    assert changed == _run_wyckoff_v2_one("000001.SZ", revised, cfg)[0]

    changed_config = WyckoffV2Config(range_detection_mode="adaptive", adaptive_min_quality=0.7)
    _, error, _, _, full_hit = _run_wyckoff_v2_one("000001.SZ", revised, changed_config, tmp_path)
    assert error is None and full_hit == 0


def test_funnel_keeps_each_layer_and_snapshot_evidence() -> None:
    symbols = ["000001", "000002", "000003"]
    histories = {symbol: _history(1.2 + index * 0.1) for index, symbol in enumerate(symbols)}
    config = FunnelConfig(
        ma_short=10,
        ma_long=30,
        enable_rps_filter=False,
        enable_rs_filter=False,
        min_avg_amount_wan=100,
        sector_min_count=2,
    )

    result = run_funnel(
        symbols,
        histories,
        benchmark=None,
        sector_map={symbol: "半导体" for symbol in symbols},
        cfg=config,
    )
    snapshot = result.to_snapshot()

    assert result.layer1_symbols == symbols
    assert result.layer2_symbols == symbols
    assert result.layer3_symbols == symbols
    assert snapshot["layer3_symbols"] == symbols
    assert set(snapshot["triggers"]) == {"sos", "spring", "lps", "evr"}
    assert snapshot["diagnostics"]["stage_counts"]["final"]["strategy_total"] == len(symbols)
    assert snapshot["diagnostics"]["stage_counts"]["research_trigger_pool"] == {
        "count": 0,
        "affects_formal_selection": False,
    }
    assert snapshot["diagnostics"]["sample_final_traces"][0]["source"] == "L3 strict"
    assert snapshot["diagnostics"]["sample_final_traces"][0]["l4"] == "reject"


def test_funnel_labels_legacy_l4_hits_as_research_only(monkeypatch) -> None:
    symbols = ["000001", "000002", "000003"]
    histories = {symbol: _history(1.2 + index * 0.1) for index, symbol in enumerate(symbols)}
    monkeypatch.setattr(
        "app.wyckoff.funnel.detect_structure_triggers",
        lambda *_args, **_kwargs: SimpleNamespace(
            triggers={"sos": [("000002", 1.0)], "spring": [], "lps": [], "evr": []},
            stage_map={},
            trading_ranges={},
        ),
    )
    result = run_funnel(
        symbols,
        histories,
        benchmark=None,
        sector_map={symbol: "半导体" for symbol in symbols},
        cfg=FunnelConfig(
            ma_short=10,
            ma_long=30,
            enable_rps_filter=False,
            enable_rs_filter=False,
            min_avg_amount_wan=100,
            sector_min_count=2,
        ),
    )

    assert result.layer3_symbols == symbols
    assert result.research_trigger_symbols == ["000002"]
    assert result.final_traces["000002"]["research_trigger"] is True
    assert result.diagnostics["stage_counts"]["research_trigger_pool"] == {
        "count": 1,
        "affects_formal_selection": False,
    }


def test_funnel_records_missing_group_metadata_fallback() -> None:
    symbols = ["000001", "000002", "000003"]
    result = run_funnel(
        symbols,
        {symbol: _history(1.2) for symbol in symbols},
        benchmark=None,
        cfg=FunnelConfig(
            ma_short=10,
            ma_long=30,
            enable_rps_filter=False,
            enable_rs_filter=False,
            min_avg_amount_wan=100,
        ),
    )

    diagnostics = result.to_snapshot()["diagnostics"]

    assert result.layer3_symbols == []
    assert diagnostics["l3_fallback"]["missing_group_metadata"] is False
    assert diagnostics["source_counts"] == {"L3 strict": 0, "L3 fallback": 0}
    assert diagnostics["stage_counts"]["final"]["strategy_total"] == 0


def test_funnel_l1_excludes_st_before_any_later_layer() -> None:
    histories = {"000001": _history(1.3), "000002": _history(1.2), "000003": _history(1.1)}
    config = FunnelConfig(ma_short=10, ma_long=30, enable_rps_filter=False, enable_rs_filter=False, min_avg_amount_wan=100)

    result = run_funnel(
        list(histories),
        histories,
        benchmark=None,
        name_map={"000002": "*ST 测试"},
        cfg=config,
    )

    assert "000002" not in result.layer1_symbols
    assert "000002" not in result.layer2_symbols


def test_funnel_l1_rejects_missing_liquidity_data() -> None:
    frame = _history(1.2).drop(columns=["amount", "volume"])

    assert _liquid_enough(frame, FunnelConfig()) is False


def test_engine_keeps_wyckoff_snapshot_once_at_result_level(monkeypatch) -> None:
    snapshot = FunnelResult(
        layer1_symbols=["000001.SZ", "000002.SZ"],
        layer2_symbols=["000001.SZ", "000002.SZ"],
        layer3_symbols=["000001.SZ", "000002.SZ"],
        top_sectors=["测试行业"],
        channel_map={"000001.SZ": "trend"},
        pre_ignition_symbols=[],
        triggers={"sos": [("000001.SZ", 1.0)]},
        stage_map={"000001.SZ": "Markup"},
        trading_ranges={
            "000001.SZ": {
                "support": 9.0,
                "resistance": 11.0,
                "range_start": "2026-05-01",
                "range_confirmed_at": "2026-07-20",
            },
        },
    )
    monkeypatch.setattr("app.wyckoff.funnel.run_funnel", lambda *_args, **_kwargs: snapshot)
    monkeypatch.setattr(
        "app.custom.chanlun.filter_daily_czsc_buy_points",
        lambda _history: (_ for _ in ()).throw(AssertionError("CZSC must remain paused")),
    )
    ranking_calls = []

    def _rank(_repo, *, as_of, candidates):
        ranking_calls.append((as_of, candidates))
        ranked = [
            {
                **candidate,
                "sector_score": 70.0,
                "rs_score": 80.0 - index,
                "strength_score": 76.0 - index,
                "final_rank_score": 80.0 - index,
                "priority_level": "PRIORITY_B",
                "rank": index + 1,
            }
            for index, candidate in enumerate(candidates)
        ]
        return list(reversed(ranked))

    monkeypatch.setattr(
        "app.services.wyckoff_candidate_ranking.rank_wyckoff_candidates", _rank
    )
    def profile():
        return VolumeProfileEngine().build_profile(
            [{"date": "2026-07-20", "low": 9.0, "high": 11.0, "close": 10.5, "volume": 1200}],
            VolumeProfileRequest(ProfileType.VP5, pd.Timestamp("2026-07-20").date()),
            symbol="000001.SZ",
            data_granularity=DataGranularity.MINUTE_1M,
            required_trading_days=5, actual_trading_days=5,
            expected_minute_bars=1200, actual_minute_bars=1200, minute_coverage_ratio=1.0,
        )
    vp_calls = []

    def prepare(_self, **kwargs):
        vp_calls.append(kwargs["mode"])
        return object()

    def build_batch(_self, _context, *, symbols, mode):
        vp_calls.append(mode)
        return {symbol: {"vp5": profile()} for symbol in symbols}

    monkeypatch.setattr(
        "app.services.volume_profile.VolumeProfileService.prepare_batch_context",
        prepare,
    )
    monkeypatch.setattr(
        "app.services.volume_profile.VolumeProfileService.build_batch",
        build_batch,
    )
    history = pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ"],
        "date": ["2026-07-20", "2026-07-20"],
        "open": [1.0, 1.0], "high": [1.1, 1.1], "low": [0.9, 0.9],
        "close": [1.0, 1.0], "volume": [1.0, 1.0], "amount": [1.0, 1.0],
    }).with_columns(pl.col("date").str.to_date())
    context = StrategyDataContext(
        asset_type="stock", timeframe="1d", as_of=history["date"][0], history=history,
        current=pl.DataFrame({
            "symbol": ["000001.SZ", "000002.SZ"],
            "close": [10.5, 20.5],
            "change_pct": [0.021, -0.013],
            "amount": [123_000_000.0, 456_000_000.0],
            "vol_ratio_5d": [1.7, 0.8],
            "rsi_14": [63.2, 42.1],
            "momentum_20d": [0.16, -0.04],
        }),
        market={"wyckoff_benchmark": history.drop("symbol")},
        repo=object(),
    )
    strategy = type("Strategy", (), {"wyckoff_config": FunnelConfig()})()

    result = StrategyEngine(strategy_dirs=[])._run_wyckoff_funnel(
        "wyckoff_funnel", strategy, context, started_at=0.0
    )

    assert all("wyckoff_snapshot" not in row for row in result.rows)
    evidence_snapshot = result.evidence["wyckoff_snapshot"]
    expected_snapshot = snapshot.to_snapshot()
    expected_snapshot["l3_grouping"] = {
        "kind": "industry",
        "level": 1,
        "source": "current_enriched_industry",
    }
    assert {key: value for key, value in evidence_snapshot.items() if key != "v2"} == expected_snapshot
    assert result.rows[0]["wyckoff_signals"] == []
    assert result.rows[0]["wyckoff_legacy_signals"] == ["sos"]
    assert result.rows[0]["close"] == 10.5
    assert result.rows[0]["change_pct"] == 0.021
    assert result.rows[0]["amount"] == 123_000_000.0
    assert result.rows[0]["vol_ratio_5d"] == 1.7
    assert result.rows[0]["rsi_14"] == 63.2
    assert result.rows[0]["momentum_20d"] == 0.16
    assert result.rows[0]["czsc_buy_types"] == []
    assert result.rows[0]["czsc_confirmation_time"] is None
    assert result.rows[0]["wyckoff_range_start"] == "2026-05-01"
    assert result.rows[0]["wyckoff_range_confirmed_at"] == "2026-07-20"
    assert result.rows[1]["czsc_buy_types"] == []
    assert result.rows[1]["czsc_confirmation_time"] is None
    assert result.rows[0]["czsc_event_identity_version"] == 0
    assert result.rows[1]["czsc_event_identity_version"] == 0
    assert result.rows[0]["research_candidate_rank"] == 1
    assert result.rows[0]["research_candidate_score"] == 76.0
    assert result.rows[0]["research_candidate_score_status"] == "UNVERIFIED_RESEARCH"
    assert result.rows[0]["score"] is None
    assert result.rows[0]["vp_risk_bucket"] is None
    assert result.rows[0]["vp_risk_score"] is None
    assert result.rows[0]["vp_profile"] == "VP5"
    assert result.rows[0]["vp5_quality"] == "FULL"
    assert result.rows[0]["vp5_complete"] is True
    assert result.rows[0]["vp5_poc"] is not None
    assert "vp20_extension" not in result.rows[0]
    assert "vp5_acceptance" not in result.rows[0]
    assert vp_calls == [VolumeProfileMode.SHORT_TERM, VolumeProfileMode.SHORT_TERM]
    assert result.rows[0]["timing_status"] is None
    assert result.evidence["all_wyckoff_candidate_count"] == 2
    assert result.evidence["wyckoff_research_trigger_count"] == 0
    assert result.evidence["wyckoff_research_trigger_affects_formal_selection"] is False
    assert result.evidence["vp5_quality_distribution"] == {
        "FULL": 2,
        "PARTIAL": 0,
        "INSUFFICIENT": 0,
        "UNAVAILABLE": 0,
        "NOT_COVERED": 0,
    }
    assert "risk_distribution" not in result.evidence
    assert result.rows[0]["research_context_score"] == 80.0
    assert result.rows[1]["research_context_score"] == 79.0
    assert [row["symbol"] for row in result.rows] == ["000001.SZ", "000002.SZ"]
    assert result.rows[0]["research_context_rank"] == 1
    assert result.rows[1]["research_context_rank"] == 2
    assert result.rows[0]["research_context_level"] == "NEUTRAL_STATE"
    assert result.rows[0]["research_candidate_rank"] == 1
    assert result.rows[1]["research_candidate_rank"] == 2
    assert "final_rank_score" not in result.rows[0]
    assert ranking_calls[0][0] == history["date"][0]
    assert result.scores == {}
    assert result.evidence["formal_candidate_selection"] == "l3_union_l1_v2_signal_plus_basic_filter"
    assert result.evidence["research_candidate_order_status"] == "UNVERIFIED_RESEARCH"
    assert result.evidence["vp_research_coverage_count"] == 2
    assert result.evidence["wyckoff_snapshot"]["v2"]["affects_formal_selection"] is True


def test_engine_applies_saved_board_filter_after_full_market_wyckoff_funnel(monkeypatch) -> None:
    snapshot = FunnelResult(
        layer1_symbols=["600000.SH", "300001.SZ"],
        layer2_symbols=["600000.SH", "300001.SZ"],
        layer3_symbols=["600000.SH", "300001.SZ"],
        top_sectors=[],
        channel_map={},
        pre_ignition_symbols=[],
        triggers={},
        stage_map={},
        trading_ranges={},
    )
    funnel_symbols: list[str] = []

    def _run_funnel(symbols, *_args, **_kwargs):
        funnel_symbols.extend(symbols)
        return snapshot

    monkeypatch.setattr("app.wyckoff.funnel.run_funnel", _run_funnel)
    monkeypatch.setattr(
        "app.services.wyckoff_candidate_ranking.rank_wyckoff_candidates",
        lambda _repo, *, as_of, candidates: [
            {**candidate, "strength_score": 80.0, "final_rank_score": 80.0, "rank": 1}
            for candidate in candidates
        ],
    )
    monkeypatch.setattr(
        "app.services.volume_profile.VolumeProfileService.prepare_batch_context",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        "app.services.volume_profile.VolumeProfileService.build_batch",
        lambda *_args, **_kwargs: {},
    )
    history = pl.DataFrame({
        "symbol": ["600000.SH", "300001.SZ"],
        "date": ["2026-07-20", "2026-07-20"],
        "open": [10.0, 10.0], "high": [11.0, 11.0], "low": [9.0, 9.0],
        "close": [10.0, 10.0], "volume": [1.0, 1.0], "amount": [1.0, 1.0],
    }).with_columns(pl.col("date").str.to_date())
    context = StrategyDataContext(
        asset_type="stock",
        timeframe="1d",
        as_of=history["date"][0],
        history=history,
        current=pl.DataFrame({
            "symbol": ["600000.SH", "300001.SZ"],
            "close": [10.0, 10.0],
            "amount": [1.0, 1.0],
        }),
        market={"wyckoff_benchmark": history.drop("symbol")},
        repo=object(),
    )
    strategy = type(
        "Strategy",
        (),
        {"wyckoff_config": FunnelConfig(), "basic_filter": {}},
    )()

    result = StrategyEngine(strategy_dirs=[])._run_wyckoff_funnel(
        "wyckoff_funnel",
        strategy,
        context,
        overrides={"basic_filter": {"enabled": True, "boards": ["沪主板"]}},
        started_at=0.0,
    )

    # The full universe still reaches Wyckoff, so cross-sectional strength is
    # unchanged; the saved board selection only gates visible L3 candidates.
    assert funnel_symbols == ["600000.SH", "300001.SZ"]
    assert [row["symbol"] for row in result.rows] == ["600000.SH"]
    assert result.evidence["all_wyckoff_candidate_count"] == 2
    assert result.evidence["basic_filter_candidate_count"] == 1
    assert result.evidence["basic_filter_applied"] is True


def test_engine_unions_l1_today_v2_signals_with_l3_without_czsc(monkeypatch) -> None:
    symbols = ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"]
    snapshot = FunnelResult(
        layer1_symbols=symbols,
        layer2_symbols=[symbols[0]],
        layer3_symbols=[symbols[0]],
        top_sectors=[], channel_map={}, pre_ignition_symbols=[],
        triggers={}, stage_map={}, trading_ranges={},
    )
    monkeypatch.setattr("app.wyckoff.funnel.run_funnel", lambda *_a, **_kw: snapshot)

    scanned: list[str] = []

    def analyze(symbol, _frame, _config):
        scanned.append(symbol)
        event_type = {symbols[0]: "LPS", symbols[1]: "SOS", symbols[2]: "EVR_BULLISH_ABSORPTION", symbols[3]: "SPRING_NEUTRAL"}.get(symbol)
        state = "SPRING_TEST_CANDIDATE" if symbol == symbols[3] else "SOS_CANDIDATE"
        events = ([{"event_type": event_type, "state": state}] if event_type else [])
        return SimpleNamespace(
            latest_payload=lambda _as_of: {
                "signals": [], "entries": [], "events": events, "active_event": None,
            },
            diagnostics={"selected_range": None, "event_counts": {}},
        )

    monkeypatch.setattr("app.wyckoff.v2.analyze_wyckoff_v2", analyze)
    monkeypatch.setattr(
        "app.custom.chanlun.filter_daily_czsc_buy_points",
        lambda _history: (_ for _ in ()).throw(AssertionError("CZSC must remain paused")),
    )
    monkeypatch.setattr(
        "app.services.wyckoff_candidate_ranking.rank_wyckoff_candidates",
        lambda _repo, *, as_of, candidates: candidates,
    )
    monkeypatch.setattr(
        "app.services.volume_profile.VolumeProfileService.prepare_batch_context",
        lambda *_a, **_kw: object(),
    )
    monkeypatch.setattr(
        "app.services.volume_profile.VolumeProfileService.build_batch",
        lambda *_a, **_kw: {},
    )
    history = pl.DataFrame({
        "symbol": symbols,
        "date": ["2026-07-20"] * len(symbols),
        "open": [10.0] * len(symbols), "high": [11.0] * len(symbols),
        "low": [9.0] * len(symbols), "close": [10.0] * len(symbols),
        "volume": [1.0] * len(symbols), "amount": [1.0] * len(symbols),
    }).with_columns(pl.col("date").str.to_date())
    context = StrategyDataContext(
        asset_type="stock", timeframe="1d", as_of=history["date"][0],
        history=history, current=pl.DataFrame({"symbol": symbols}),
        market={"wyckoff_benchmark": history.drop("symbol")}, repo=object(),
    )
    strategy = type("Strategy", (), {"wyckoff_config": FunnelConfig(), "basic_filter": {}})()

    result = StrategyEngine(strategy_dirs=[])._run_wyckoff_funnel(
        "wyckoff_funnel", strategy, context, started_at=0.0,
    )

    assert scanned == symbols
    assert {row["symbol"] for row in result.rows} == set(symbols[:2])
    assert {row["symbol"]: row["wyckoff_source"] for row in result.rows} == {
        symbols[0]: "L3+V2", symbols[1]: "V2 signal",
    }
    assert result.evidence["wyckoff_snapshot"]["v2"]["signal_only_count"] == 1
    assert all(row["czsc_buy_types"] == [] for row in result.rows)
