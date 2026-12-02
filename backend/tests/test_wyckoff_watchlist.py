from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import polars as pl
import pytest
from fastapi import HTTPException

from app.api import screener as screener_api
from app.api import wyckoff_watchlist as watchlist_api
from app.jobs import daily_pipeline
from app.market_time import CN_TZ
from app.services import wyckoff_watchlist as watchlist
from app.strategy.engine import StrategyDataContext, StrategyEngine
from app.wyckoff.config import FunnelConfig
from app.wyckoff.funnel import FunnelResult

DATES = [str(day.date()) for day in pd.bdate_range("2026-07-01", periods=22)]
SYMBOL = "000001.SZ"


def _event(event_id: str, day: str, state: str = "SOS_DETECTED", **dates):
    return {
        "event_id": event_id, "event_type": "SOS", "state": state,
        "detected_at": day, "confirmed_at": dates.get("confirmed_at"),
        "invalidated_at": dates.get("invalidated_at"),
    }


def _observation(day: str, events: list[dict], *, checked: bool = True):
    return {SYMBOL: {"as_of": day, "checked": checked, "name": "测试股", "price": 10.0, "events": events}}


def test_watchlist_same_event_idempotent_and_manual_removal(tmp_path):
    first = _event("sos-1", DATES[0])
    assert watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], [first]), trading_dates=DATES)
    assert not watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], [first]), trading_dates=DATES)
    row = watchlist.list_rows(tmp_path)[0]
    assert (row["added_date"], row["initial_signal"], row["event_id"]) == (DATES[0], "SOS 观察", "sos-1")

    confirmed = _event("sos-1", DATES[0], "SOS_CONFIRMED", confirmed_at=DATES[1])
    watchlist.update(tmp_path, as_of=DATES[1], observations=_observation(DATES[1], [confirmed]), trading_dates=DATES)
    row = watchlist.list_rows(tmp_path)[0]
    assert row["latest_signal"] == "SOS"
    assert row["events"]["sos-1"]["origin_date"] == DATES[0]
    assert row["observed_trading_days"] == 2

    assert watchlist.remove(tmp_path, SYMBOL)
    watchlist.update(tmp_path, as_of=DATES[1], observations=_observation(DATES[1], [confirmed]), trading_dates=DATES)
    assert watchlist.active_symbols(tmp_path) == []
    assert watchlist.list_rows(tmp_path)[0]["exit_reason"] == "manual"

    independent = _event("sos-2", DATES[2])
    watchlist.update(tmp_path, as_of=DATES[2], observations=_observation(DATES[2], [independent]), trading_dates=DATES)
    row = watchlist.list_rows(tmp_path)[0]
    assert row["status"] == "active" and row["added_date"] == DATES[2]
    assert set(row["events"]) == {"sos-1", "sos-2"}


def test_watchlist_expiry_and_invalid_event_do_not_clear_other_structure(tmp_path):
    first = _event("sos-1", DATES[0])
    watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], [first]), trading_dates=DATES)
    watchlist.update(tmp_path, as_of=DATES[14], observations=_observation(DATES[14], []), trading_dates=DATES)
    assert watchlist.active_symbols(tmp_path) == [SYMBOL]
    watchlist.update(tmp_path, as_of=DATES[16], observations=_observation(DATES[16], [], checked=False), trading_dates=DATES)
    assert watchlist.active_symbols(tmp_path) == [SYMBOL]
    watchlist.update(tmp_path, as_of=DATES[16], observations=_observation(DATES[16], []), trading_dates=DATES)
    assert watchlist.list_rows(tmp_path)[0]["exit_reason"] == "expired"
    watchlist.update(tmp_path, as_of=DATES[17], observations=_observation(DATES[17], [first]), trading_dates=DATES)
    assert watchlist.active_symbols(tmp_path) == []

    another = _event("sos-2", DATES[18])
    watchlist.update(tmp_path, as_of=DATES[18], observations=_observation(DATES[18], [another]), trading_dates=DATES)
    third = {**_event("lps-1", DATES[19], "LPS_CANDIDATE"), "event_type": "LPS"}
    watchlist.update(tmp_path, as_of=DATES[19], observations=_observation(DATES[19], [third]), trading_dates=DATES)
    failed = {**_event("lps-1", DATES[19], "LPS_FAILED", invalidated_at=DATES[20]), "event_type": "LPS"}
    watchlist.update(tmp_path, as_of=DATES[20], observations=_observation(DATES[20], [failed]), trading_dates=DATES)
    assert watchlist.active_symbols(tmp_path) == [SYMBOL]
    assert watchlist.list_rows(tmp_path)[0]["latest_signal"] == "SOS 观察"


def test_same_event_confirmation_does_not_extend_deadline(tmp_path):
    first = _event("sos-1", DATES[0])
    watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], [first]), trading_dates=DATES)
    confirmed = _event("sos-1", DATES[0], "SOS_CONFIRMED", confirmed_at=DATES[5])
    watchlist.update(tmp_path, as_of=DATES[5], observations=_observation(DATES[5], [confirmed]), trading_dates=DATES)
    watchlist.update(tmp_path, as_of=DATES[15], observations=_observation(DATES[15], []), trading_dates=DATES)
    row = watchlist.list_rows(tmp_path)[0]
    assert row["status"] == "removed" and row["exit_reason"] == "expired"
    assert row["latest_signal_date"] == DATES[5]


def test_independent_event_starts_new_cycle_when_old_event_expires(tmp_path):
    watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], [_event("sos-1", DATES[0])]), trading_dates=DATES)
    watchlist.update(tmp_path, as_of=DATES[15], observations=_observation(DATES[15], [_event("sos-2", DATES[15])]), trading_dates=DATES)
    row = watchlist.list_rows(tmp_path)[0]
    assert row["status"] == "active"
    assert row["added_date"] == DATES[15]
    assert row["observed_trading_days"] == 1


def test_diagnostics_and_failed_events_never_enter(tmp_path):
    events = [
        {**_event("evr-1", DATES[0], "OBSERVATION"), "event_type": "EVR"},
        _event("sos-failed", DATES[0], "SOS_FAILED", invalidated_at=DATES[0]),
    ]
    assert not watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], events), trading_dates=DATES)
    assert watchlist.list_rows(tmp_path) == []


def test_watched_stock_outside_l1_is_scanned_without_formal_selection(monkeypatch, tmp_path):
    watched = "000002.SZ"
    snapshot = FunnelResult(
        layer1_symbols=[SYMBOL], layer2_symbols=[], layer3_symbols=[],
        top_sectors=[], channel_map={}, pre_ignition_symbols=[], triggers={},
        stage_map={}, trading_ranges={},
    )
    monkeypatch.setattr("app.wyckoff.funnel.run_funnel", lambda *_a, **_kw: snapshot)
    monkeypatch.setattr("app.services.wyckoff_watchlist.active_symbols", lambda _path: [watched])
    scanned = []

    class Analysis:
        def __init__(self, symbol):
            self.symbol = symbol
            self.diagnostics = {"event_counts": {}, "selected_range": None}

        def latest_payload(self, day):
            events = [_event(f"{watched}:SOS:{day}", day)] if self.symbol == watched else []
            return {"events": events, "entries": [], "signals": [], "active_event": None}

    def replay(symbols, _frames, _config, _workers, _root):
        scanned.extend(symbols)
        for symbol in symbols:
            yield symbol, Analysis(symbol), None, 0, 0, 0

    monkeypatch.setattr("app.strategy.engine._iter_wyckoff_v2", replay)
    monkeypatch.setattr("app.services.wyckoff_candidate_ranking.rank_wyckoff_candidates", lambda _repo, *, as_of, candidates: candidates)
    monkeypatch.setattr("app.services.volume_profile.VolumeProfileService.prepare_batch_context", lambda *_a, **_kw: object())
    monkeypatch.setattr("app.services.volume_profile.VolumeProfileService.build_batch", lambda *_a, **_kw: {})
    history = pl.DataFrame({
        "symbol": [SYMBOL, watched], "date": [DATES[0], DATES[0]],
        "open": [10.0, 10.0], "high": [11.0, 11.0], "low": [9.0, 9.0],
        "close": [10.0, 10.0], "raw_close": [10.0, 10.0], "volume": [100.0, 100.0],
    }).with_columns(pl.col("date").str.to_date())
    context = StrategyDataContext(
        asset_type="stock", timeframe="1d", as_of=history["date"][0],
        history=history, current=history, market={"wyckoff_benchmark": history.drop("symbol")},
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
    )
    strategy = SimpleNamespace(wyckoff_config=FunnelConfig(), basic_filter={})
    result = StrategyEngine(strategy_dirs=[])._run_wyckoff_funnel(
        "wyckoff_funnel", strategy, context, started_at=0.0,
    )
    assert scanned == [SYMBOL, watched]
    assert result.rows == [] and result.total == 0
    assert watched in result.evidence["watchlist_observations"]


def test_watchlist_api_uses_raw_price_and_keeps_removal_history(tmp_path):
    watchlist.update(tmp_path, as_of=DATES[0], observations=_observation(DATES[0], [_event("sos-1", DATES[0])]), trading_dates=DATES)
    frame = pl.DataFrame({"symbol": [SYMBOL], "name": ["现名"], "raw_close": [11.0], "change_pct": [0.02]})
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_enriched_latest=lambda: (frame, DATES[0]))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))
    listed = watchlist_api.list_watchlist(request, include_removed=False)
    assert len(listed["rows"]) == 1
    assert listed["rows"][0]["signal_return_pct"] == pytest.approx(10.0)
    assert listed["rows"][0]["change_pct"] == 0.02
    assert watchlist_api.remove_watchlist(SYMBOL, request) == {"removed": SYMBOL}
    assert watchlist_api.list_watchlist(request, include_removed=False)["rows"] == []
    assert watchlist_api.list_watchlist(request, include_removed=True)["rows"][0]["exit_reason"] == "manual"
    try:
        watchlist_api.remove_watchlist(SYMBOL, request)
    except HTTPException as exc:
        assert exc.status_code == 404
    else:
        raise AssertionError("a removed stock must return 404")


def test_watchlist_update_failure_does_not_change_formal_result(monkeypatch, tmp_path):
    def fail(*_args, **_kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(watchlist, "update", fail)
    result = {"total": 1, "rows": [{"symbol": SYMBOL}], "evidence": {
        "watchlist_observations": _observation(DATES[0], [_event("sos-1", DATES[0])]),
        "watchlist_trading_dates": DATES,
    }}
    screener_api._update_wyckoff_watchlist(tmp_path, DATES[0], result)
    assert result["rows"] == [{"symbol": SYMBOL}]


def test_intraday_run_does_not_write_observation_pool(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr("app.market_time.cn_now", lambda: datetime(2026, 7, 1, 11, 0, tzinfo=CN_TZ))
    monkeypatch.setattr(watchlist, "update", lambda *_args, **_kwargs: called.append(True))
    screener_api._update_wyckoff_watchlist(tmp_path, DATES[0], {
        "evidence": {"watchlist_observations": {}, "watchlist_trading_dates": DATES},
    })
    assert called == []


def test_historical_run_does_not_write_observation_pool_when_latest_data_is_stale(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr("app.market_time.cn_now", lambda: datetime(2026, 7, 3, 16, 0, tzinfo=CN_TZ))
    monkeypatch.setattr(watchlist, "update", lambda *_args, **_kwargs: called.append(True))
    screener_api._update_wyckoff_watchlist(tmp_path, DATES[0], {
        "evidence": {
            "watchlist_observations": _observation(DATES[0], [_event("sos-1", DATES[0])]),
            "watchlist_trading_dates": DATES,
        },
    })
    assert called == []


def test_scheduled_wyckoff_uses_latest_day_and_existing_screener(monkeypatch):
    calls = []
    repo = SimpleNamespace(latest_enriched_date=lambda: pd.Timestamp(DATES[0]).date())
    engine = SimpleNamespace(has=lambda sid: sid == "wyckoff_funnel")
    state = SimpleNamespace(strategy_engine=engine)
    monkeypatch.setattr(daily_pipeline, "_get_app_state", lambda: state)
    monkeypatch.setattr("app.market_time.cn_today", lambda: pd.Timestamp(DATES[0]).date())
    monkeypatch.setattr(screener_api, "run_all", lambda request, body: calls.append((request.app.state, body)))
    daily_pipeline._run_scheduled_wyckoff(repo)
    assert calls[0][0] is state
    assert calls[0][1]["strategy_ids"] == ["wyckoff_funnel"]
    monkeypatch.setattr("app.market_time.cn_today", lambda: pd.Timestamp(DATES[1]).date())
    daily_pipeline._run_scheduled_wyckoff(repo)
    assert len(calls) == 1
