from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.backtest import run_parameter_grid
from app.wyckoff.v2.engine import _identify_range_id
from app.wyckoff.v2.range_engine import (
    AdaptiveRangeCandidate,
    _independent_tests,
    prepare_range_inputs,
    scan_adaptive_ranges,
    select_adaptive_range,
)
from app.wyckoff.v2.replay_archive import RangeScanArchive


def _recent_platform() -> pd.DataFrame:
    downtrend = np.linspace(18.0, 11.0, 60)
    platform = 11.0 + 0.75 * np.sin(np.linspace(0, 6 * np.pi, 30))
    close = np.concatenate((downtrend, platform, [11.0]))
    return pd.DataFrame({
        "date": pd.bdate_range("2025-01-01", periods=len(close)),
        "open": close - 0.05,
        "high": close + 0.30,
        "low": close - 0.30,
        "close": close,
        "volume": np.full(len(close), 1_000.0),
    })


def _candidate(window: int, quality: float) -> AdaptiveRangeCandidate:
    return AdaptiveRangeCandidate(window=window, window_start="2025-01-01", window_end="2025-02-01", quality=quality)


def test_adaptive_finds_recent_platform_without_changing_default_fixed_mode() -> None:
    frame = _recent_platform()
    adaptive = WyckoffV2Config(range_detection_mode="adaptive")
    scan = scan_adaptive_ranges(prepare_range_inputs(frame, adaptive), len(frame) - 1, adaptive)

    assert scan.selected is not None
    assert scan.selected.selected_window in {20, 30}
    assert scan.selected.window_end == str(frame["date"].iloc[-2].date())
    assert len(scan.candidates) == len(adaptive.adaptive_range_windows)
    assert analyze_wyckoff_v2("000001.SZ", frame).diagnostics == analyze_wyckoff_v2(
        "000001.SZ", frame, WyckoffV2Config(range_detection_mode="fixed"),
    ).diagnostics


def test_range_archive_reuses_rolling_history_with_identical_events(tmp_path) -> None:
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    frame = _recent_platform()
    continuation_close = 11.0 + 0.35 * np.sin(np.linspace(0, 8 * np.pi, 100))
    continuation = pd.DataFrame({
        "date": pd.bdate_range(frame["date"].iloc[-1] + pd.offsets.BDay(1), periods=100),
        "open": continuation_close - 0.05,
        "high": continuation_close + 0.30,
        "low": continuation_close - 0.30,
        "close": continuation_close,
        "volume": np.full(100, 1_000.0),
    })
    frame = pd.concat((frame, continuation), ignore_index=True)
    first_archive = RangeScanArchive(tmp_path, "000001.SZ", cfg)
    analyze_wyckoff_v2("000001.SZ", frame, cfg, range_archive=first_archive)
    first_archive.flush()

    last = frame.iloc[[-1]].copy()
    last["date"] = last["date"] + pd.offsets.BDay(1)
    last["close"] = 11.2
    last["open"] = 11.15
    last["high"] = 11.5
    last["low"] = 10.9
    next_frame = pd.concat((frame.iloc[1:], last), ignore_index=True)
    archive = RangeScanArchive(tmp_path, "000001.SZ", cfg)
    cached = analyze_wyckoff_v2("000001.SZ", next_frame, cfg, range_archive=archive)
    fresh = analyze_wyckoff_v2("000001.SZ", next_frame, cfg)
    assert archive.hits > 0
    assert cached == fresh
    archive.flush()

    revised = next_frame.copy()
    revised.loc[70, "low"] -= 0.25
    revised_archive = RangeScanArchive(tmp_path, "000001.SZ", cfg)
    revised_result = analyze_wyckoff_v2("000001.SZ", revised, cfg, range_archive=revised_archive)
    assert revised_result == analyze_wyckoff_v2("000001.SZ", revised, cfg)
    assert revised_archive.misses > 1


def test_range_archive_invalidates_changed_config_and_corrupt_file(tmp_path) -> None:
    frame = _recent_platform()
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    archive = RangeScanArchive(tmp_path, "000001.SZ", cfg)
    analyze_wyckoff_v2("000001.SZ", frame, cfg, range_archive=archive)
    archive.flush()

    changed_cfg = replace(cfg, adaptive_min_quality=0.72)
    changed = RangeScanArchive(tmp_path, "000001.SZ", changed_cfg)
    changed_result = analyze_wyckoff_v2("000001.SZ", frame, changed_cfg, range_archive=changed)
    assert changed_result == analyze_wyckoff_v2("000001.SZ", frame, changed_cfg)
    assert changed.hits == 0

    archive.path.write_bytes(b"invalid gzip archive")
    corrupt = RangeScanArchive(tmp_path, "000001.SZ", cfg)
    assert analyze_wyckoff_v2("000001.SZ", frame, cfg, range_archive=corrupt) == analyze_wyckoff_v2(
        "000001.SZ", frame, cfg,
    )
    assert corrupt.hits == 0


def test_quality_band_selects_shortest_qualified_window() -> None:
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    assert select_adaptive_range((_candidate(20, 0.61), _candidate(45, 0.83)), cfg).window == 45
    assert select_adaptive_range((_candidate(30, 0.80), _candidate(45, 0.83)), cfg).window == 30
    assert select_adaptive_range((_candidate(20, 0.59),), cfg) is None


def test_consecutive_boundary_bars_count_as_one_test() -> None:
    values = np.asarray([10.0, 10.0, 10.0, 10.0, 10.6, 10.7, 10.8, 10.0, 10.0])
    assert _independent_tests(values, 10.0, 0.2, 3, side="support") == 2
    early_return = np.asarray([10.0, 10.6, 10.0, 10.0, 10.0])
    assert _independent_tests(early_return, 10.0, 0.2, 3, side="support") == 1


def test_trend_and_insufficient_history_are_rejected() -> None:
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    short = _recent_platform().head(15)
    scan = scan_adaptive_ranges(prepare_range_inputs(short, cfg), len(short) - 1, cfg)
    assert scan.selected is None
    assert all("INSUFFICIENT_HISTORY" in item.rejection_reasons for item in scan.candidates)

    trend = _recent_platform()
    trend.loc[trend.index[-31:], "close"] = np.linspace(11.0, 17.0, 31)
    trend["open"] = trend["close"] - 0.05
    trend["high"] = trend["close"] + 0.30
    trend["low"] = trend["close"] - 0.30
    scan = scan_adaptive_ranges(prepare_range_inputs(trend, cfg), len(trend) - 1, cfg)
    assert scan.selected is None


def test_isolated_spring_wick_does_not_erase_recent_platform() -> None:
    frame = _recent_platform()
    frame.loc[len(frame) - 2, "low"] -= 1.0
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    scan = scan_adaptive_ranges(prepare_range_inputs(frame, cfg), len(frame) - 1, cfg)
    assert scan.selected is not None


def test_zero_atr_is_rejected_without_nan_levels() -> None:
    frame = _recent_platform()
    frame[["open", "high", "low", "close"]] = 11.0
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    scan = scan_adaptive_ranges(prepare_range_inputs(frame, cfg), len(frame) - 1, cfg)
    assert scan.selected is None
    assert all("INVALID_ATR" in item.rejection_reasons for item in scan.candidates)


def test_future_bars_cannot_change_an_already_confirmed_range() -> None:
    frame = _recent_platform()
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    first = scan_adaptive_ranges(prepare_range_inputs(frame, cfg), len(frame) - 1, cfg)
    later = pd.concat([frame, frame.tail(10).assign(date=pd.bdate_range(frame.date.iloc[-1] + pd.offsets.BusinessDay(), periods=10))], ignore_index=True)
    replayed = scan_adaptive_ranges(prepare_range_inputs(later, cfg), len(frame) - 1, cfg)
    assert replayed == first


def test_rolling_window_keeps_platform_identity_and_separates_new_levels() -> None:
    frame = _recent_platform()
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    snapshot = scan_adaptive_ranges(prepare_range_inputs(frame, cfg), len(frame) - 1, cfg).selected
    assert snapshot is not None
    known = []
    first = _identify_range_id("000001.SZ", snapshot, known, update_match=True)
    for offset in range(1, 12):
        shifted = replace(
            snapshot,
            window_start=str(pd.Timestamp(snapshot.window_start) + pd.offsets.BusinessDay(offset))[:10],
            window_end=str(pd.Timestamp(snapshot.window_end) + pd.offsets.BusinessDay(offset))[:10],
        )
        identified = _identify_range_id("000001.SZ", shifted, known, update_match=True)
        assert identified.range_id == first.range_id
    new_platform = replace(snapshot, support=snapshot.support + 5, resistance=snapshot.resistance + 5)
    assert _identify_range_id("000001.SZ", new_platform, known, update_match=True).range_id != first.range_id


def test_full_and_tail_replay_agree_on_latest_range_fields() -> None:
    frame = _recent_platform()
    more = 90
    close = 11.0 + 0.75 * np.sin(np.linspace(0, 18 * np.pi, more))
    appended = pd.DataFrame({
        "date": pd.bdate_range(frame.date.iloc[-1] + pd.offsets.BusinessDay(), periods=more),
        "open": close - 0.05, "high": close + 0.30, "low": close - 0.30,
        "close": close, "volume": np.full(more, 1_000.0),
    })
    frame = pd.concat([frame, appended], ignore_index=True)
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    full = analyze_wyckoff_v2("000001.SZ", frame, cfg, full_replay=True)
    tail = analyze_wyckoff_v2("000001.SZ", frame, cfg)
    assert tail.diagnostics["selected_range"] == full.diagnostics["selected_range"]
    assert tail.events == full.events
    assert tail.entries == full.entries


def test_sos_snapshot_stays_frozen_after_follow_through_and_lps() -> None:
    close = 11.0 + 0.8 * np.sin(np.linspace(0, 10 * np.pi, 120))
    frame = pd.DataFrame({
        "date": pd.bdate_range("2025-01-01", periods=125),
        "open": np.concatenate((close - 0.05, [11.55, 12.20, 12.05, 12.00, 12.30])),
        "high": np.concatenate((close + 0.25, [12.85, 12.75, 12.25, 12.35, 12.75])),
        "low": np.concatenate((close - 0.25, [11.45, 12.05, 11.90, 11.95, 12.20])),
        "close": np.concatenate((close, [12.65, 12.55, 12.05, 12.25, 12.65])),
        "volume": np.concatenate((np.full(120, 1_000.0), [4_000, 1_200, 900, 850, 1_300])),
    })
    cfg = WyckoffV2Config(range_detection_mode="adaptive", sos_volume_lookback=20)
    detected = analyze_wyckoff_v2("000001.SZ", frame.head(121), cfg, full_replay=True)
    completed = analyze_wyckoff_v2("000001.SZ", frame, cfg, full_replay=True)
    assert completed == analyze_wyckoff_v2("000001.SZ", frame, cfg)
    first_sos = next(event for event in detected.events if event.event_type == "SOS")
    payload = detected.latest_payload(first_sos.detected_at)
    assert payload["events"][0]["range_snapshot"]["selected_window"] in cfg.adaptive_range_windows
    later_sos = next(event for event in completed.events if event.event_id == first_sos.event_id)
    assert later_sos.state == "SOS_CONFIRMED"
    assert later_sos.range_snapshot == first_sos.range_snapshot
    assert any(event.event_type == "LPS" and event.parent_event_id == first_sos.event_id for event in completed.events)


def test_adaptive_configuration_rejects_invalid_settings() -> None:
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    with pytest.raises(ValueError):
        replace(cfg, adaptive_range_windows=(20, 20))
    with pytest.raises(ValueError):
        replace(cfg, adaptive_min_quality=1.2)


def test_research_parameter_grid_can_vary_adaptive_thresholds() -> None:
    reports = run_parameter_grid(
        {"000001.SZ": _recent_platform()},
        {"adaptive_min_quality": (0.60, 0.80)},
        WyckoffV2Config(range_detection_mode="adaptive"),
        horizons=(1,),
    )
    assert [item["parameters"]["adaptive_min_quality"] for item in reports] == [0.60, 0.80]
    assert all(item["report"]["mode"] == "research_only" for item in reports)
