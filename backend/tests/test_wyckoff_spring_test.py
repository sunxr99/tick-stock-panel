from __future__ import annotations

from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest

from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.backtest import run_event_backtest_frames
from app.wyckoff.v2.lps_rejection import evaluate_lps_rejection, evaluate_negative_evidence
from app.wyckoff.v2.models import TradingRangeSnapshot
from app.wyckoff.v2.replay_archive import AnalysisArchive
from app.wyckoff.v2.research_service import WyckoffV2ResearchService
from app.wyckoff.v2.spring_test import evaluate_spring_test


def _frame(volume: float = 100.0, spring_volume: float = 300.0) -> pd.DataFrame:
    frame = pd.DataFrame({
        "date": pd.bdate_range("2026-01-01", periods=23),
        "open": [14.0] * 23, "high": [14.5] * 23, "low": [13.5] * 23,
        "close": [14.0] * 23, "volume": [100.0] * 23,
        "signal_limit_down": [False] * 23,
    })
    frame.loc[21, ["open", "high", "low", "close", "volume"]] = [13.5, 14.8, 12.7, 14.5, spring_volume]
    frame.loc[22, ["open", "high", "low", "close", "volume"]] = [13.5, 13.7, 13.2, 13.25, volume]
    return frame


def _range() -> TradingRangeSnapshot:
    return TradingRangeSnapshot(
        "r", 14.0, 18.0, 18.0, "2025-11-01", "2026-01-28", "2026-01-29",
        atr=1.6, width_atr=2.5, width_pct=28.57, tolerance=0.3,
        support_tests=2, resistance_tests=2, quality=0.8,
    )


def _evaluate(frame: pd.DataFrame, **changes) -> dict:
    return evaluate_spring_test(
        frame, len(frame) - 1, spring_index=21, trading_range=_range(),
        previous_atr=2.0, cfg=replace(WyckoffV2Config(), **changes),
    )


@pytest.mark.parametrize(("volume", "spring_volume", "valid"), [
    (80.0, 60.0, True),  # Normal-volume route needs no contraction vs low-supply Spring.
    (100.0, 300.0, True), (120.0, 200.0, True),
    (120.01, 300.0, False), (100.0, 150.0, False), (158.0, 1000.0, False),
])
def test_two_volume_routes_and_historical_ceiling(volume, spring_volume, valid):
    check = _evaluate(_frame(volume, spring_volume))
    assert check["checks"]["volume_contraction"] is valid
    assert check["rvol20"] == pytest.approx(volume / 100)
    assert check["rvol_spring"] == pytest.approx(volume / spring_volume)


def test_low_close_and_close_below_frozen_support_are_valid_supply_tests():
    check = _evaluate(_frame())
    assert check["clv"] == pytest.approx(0.1)
    assert check["support_floor"] == pytest.approx(13.2)
    assert check["valid"] is True
    assert check["tr_to_spring"] is not None
    assert check["spread_to_spring"] == pytest.approx(0.5 / 2.1)
    frame = _frame()
    frame.loc[22, "close"] = 13.19
    assert _evaluate(frame)["checks"]["support_valid"] is False
    frame.loc[22, ["low", "close"]] = [12.7, 13.3]
    assert _evaluate(frame)["checks"]["spring_low_valid"] is False


def test_volume_baseline_skips_zero_volume_and_excludes_current_day():
    frame = _frame()
    frame.loc[10, "volume"] = 0
    assert _evaluate(frame)["rvol20"] == 1.0
    frame.loc[22, "volume"] = 10000
    assert _evaluate(frame)["rvol20"] == 100.0
    frame.loc[9, "volume"] = 0
    frame.loc[8, "volume"] = 0
    check = _evaluate(frame)
    assert check["rvol20"] is None
    assert check["checks"]["volume_contraction"] is False


def test_true_range_rejects_gap_with_narrow_intraday_spread():
    frame = _frame(60)
    frame.loc[21, "close"] = 15.5
    check = _evaluate(frame)
    assert check["spread_to_spring"] < 0.8
    assert check["range_atr"] == pytest.approx(2.3 / 2.0)
    assert check["checks"]["spread_valid"] is False


@pytest.mark.parametrize(("close", "low", "high", "volume", "expected"), [
    (12.0, 12.0, 12.0, 50, "LIMIT_DOWN"),
    (12.0, 11.9, 13.0, 150, "HIGH_VOLUME_DECLINE"),
    (11.4, 11.3, 12.5, 60, "LARGE_WEAK_DECLINE"),
    (9.4, 8.0, 9.5, 60, "EXTREME_DECLINE"),
])
def test_test_negative_filters_share_lps_formulas(close, low, high, volume, expected):
    frame = _frame(volume)
    frame.loc[22, ["close", "low", "high"]] = [close, low, high]
    if expected == "LIMIT_DOWN":
        frame.loc[22, "signal_limit_down"] = True
    cfg = WyckoffV2Config()
    before = evaluate_lps_rejection(frame, 22, 2.0, cfg)
    test = evaluate_negative_evidence(frame, 22, 2.0, cfg, context="spring_test")
    assert expected in test["reasons"]
    assert before == test


def test_lps_and_test_thresholds_and_limit_input_cache_are_independent(tmp_path):
    frame = _frame(60)
    frame.loc[22, ["close", "low", "high"]] = [11.4, 11.3, 12.5]
    cfg = replace(WyckoffV2Config(), spring_test_negative_large_decline_atr_min=3.0)
    assert "LARGE_WEAK_DECLINE" in evaluate_lps_rejection(frame, 22, 2.0, cfg)["reasons"]
    assert "LARGE_WEAK_DECLINE" not in evaluate_negative_evidence(frame, 22, 2.0, cfg, context="spring_test")["reasons"]
    cfg = replace(cfg, lps_negative_filter_enabled=False)
    changed = frame.copy()
    changed.loc[22, "signal_limit_down"] = True
    assert AnalysisArchive(tmp_path, "a", cfg, frame).input_digest != AnalysisArchive(tmp_path, "a", cfg, changed).input_digest


def _spring_history() -> pd.DataFrame:
    close = 11 + 0.8 * np.sin(np.linspace(0, 10 * np.pi, 120))
    frame = pd.DataFrame({
        "date": pd.bdate_range("2025-01-01", periods=120), "open": close - 0.05,
        "high": close + 0.25, "low": close - 0.25, "close": close, "volume": 1000.0,
        "signal_limit_down": False,
    })
    return _append(frame, 10.25, 10.7, 9.65, 10.5, 4000)


def _append(frame, open_, high, low, close, volume, limit_down=False):
    return pd.concat([frame, pd.DataFrame({
        "date": [frame.date.iloc[-1] + pd.offsets.BusinessDay()], "open": [open_],
        "high": [high], "low": [low], "close": [close], "volume": [volume],
        "signal_limit_down": [limit_down],
    })], ignore_index=True)


def _cfg():
    return WyckoffV2Config(range_width_atr_min=3, range_width_atr_max=14, sos_volume_lookback=20)


def test_rejected_day_keeps_spring_waiting_and_can_test_next_day():
    frame = _append(_spring_history(), 10.4, 10.4, 9.98, 9.98, 500, limit_down=True)
    rejected = analyze_wyckoff_v2("a", frame, _cfg())
    spring = next(event for event in rejected.events if event.event_type == "SPRING_HIGH_EFFORT")
    assert spring.state == "WAIT_TEST"
    assert spring.invalidated_at is None
    assert spring.tested_at is None
    assert rejected.diagnostics["spring_test_checks"][-1]["negative_reasons"] == ["LIMIT_DOWN"]
    frame = _append(frame, 10.1, 10.4, 10.0, 10.3, 500)
    tested = analyze_wyckoff_v2("a", frame, _cfg(), full_replay=True)
    event = next(event for event in tested.events if event.event_id == spring.event_id)
    assert event.state == "TEST_VALID"
    assert event.tested_at == str(frame.date.iloc[-1].date())


def test_low_clv_test_needs_later_confirmation_and_cannot_reappear_after_confirmation():
    frame = _append(_spring_history(), 10.4, 10.45, 9.98, 10.02, 1000)
    tested = analyze_wyckoff_v2("a", frame, _cfg(), full_replay=True)
    entry = next(entry for entry in tested.entries if entry.entry_type == "spring_standard")
    event = next(event for event in tested.events if event.event_id == entry.event_id)
    assert event.state == "TEST_VALID" and event.confirmed_at is None
    assert event.range_snapshot == next(e for e in analyze_wyckoff_v2("a", frame.iloc[:-1], _cfg(), full_replay=True).events if e.event_id == event.event_id).range_snapshot
    frozen_check = tested.diagnostics["spring_test_checks"][-1]
    frame = _append(frame, 10.4, 10.8, 10.2, 10.6, 1000)
    frame = _append(frame, 10.3, 10.4, 10.1, 10.15, 500)
    later = analyze_wyckoff_v2("a", frame, _cfg(), full_replay=True)
    confirmed = next(e for e in later.events if e.event_id == entry.event_id)
    assert confirmed.confirmed_at == str(frame.date.iloc[-2].date())
    assert [check for check in later.diagnostics["spring_test_checks"] if check["event_id"] == entry.event_id] == [frozen_check]
    assert len([e for e in later.entries if e.entry_type == "spring_standard" and e.event_id == entry.event_id]) == 1
    report = run_event_backtest_frames([("a", frame)], _cfg(), entry_start=date(2025, 6, 1))
    assert report["spring_test_checks"]


def test_structural_invalidation_still_precedes_test_filter():
    frame = _append(_spring_history(), 9.5, 9.8, 8.9, 9.1, 500)
    event = next(e for e in analyze_wyckoff_v2("a", frame, _cfg()).events if e.event_type == "SPRING_HIGH_EFFORT")
    assert event.state == "HARD_INVALIDATION"


def test_research_overrides_accept_and_validate_test_parameters():
    request = {"start_date": "2026-01-01", "end_date": "2026-11-25", "v2_config": {
        "spring_test_volume_to_spring_max": 0.5, "spring_test_negative_filter_enabled": False,
    }}
    cfg = WyckoffV2ResearchService._canonical_request(request)["v2_config"]
    assert cfg["spring_test_volume_to_spring_max"] == 0.5
    assert cfg["lps_negative_filter_enabled"] is True
    for invalid in (float("nan"), 0, -1, True):
        with pytest.raises(ValueError):
            WyckoffV2Config(spring_test_range_atr_max=invalid)
