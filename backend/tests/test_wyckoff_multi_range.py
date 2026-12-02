import gzip
import json
from dataclasses import asdict, replace

import numpy as np
import pandas as pd
import pytest

from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2, engine
from app.wyckoff.v2.backtest import run_event_backtest_frames
from app.wyckoff.v2.range_diagnostics import distance_band, multi_range_diagnostics
from app.wyckoff.v2.range_engine import (
    AdaptiveRangeCandidate,
    AdaptiveRangeScan,
    prepare_range_inputs,
    scan_adaptive_ranges,
    select_adaptive_range,
)
from app.wyckoff.v2.replay_archive import AnalysisArchive, RangeScanArchive


def _scan():
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    close = 11 + .75 * np.sin(np.linspace(0, 12 * np.pi, 121))
    frame = pd.DataFrame({
        "date": pd.bdate_range("2025-01-01", periods=len(close)),
        "open": close - .05, "high": close + .3, "low": close - .3,
        "close": close, "volume": np.full(len(close), 1000.),
    })
    scan = scan_adaptive_ranges(prepare_range_inputs(frame, cfg), len(frame) - 1, cfg)
    assert scan.selected is not None
    primary = replace(scan.selected, support=10., creek=12., atr=1., selected_window=20)
    candidates = tuple(AdaptiveRangeCandidate(
        window=window, window_start=primary.window_start, window_end=primary.window_end,
        support=support, creek=creek, resistance=creek, quality=quality,
        width_atr=creek-support, atr=1., support_tests=2, resistance_tests=2,
    ) for window, support, creek, quality in (
        (20, 10., 12., .85), (30, 9.5, 12.5, .80), (45, 9., 13., .65), (60, 8., 14., .75),
    ))
    return frame, cfg, AdaptiveRangeScan(primary, candidates)


@pytest.mark.parametrize(("value", "expected"), [
    (0, "within_0_5_atr"), (.5, "within_0_5_atr"),
    (.50001, "within_1_atr"), (1, "within_1_atr"),
    (1.00001, "within_2_atr"), (2, "within_2_atr"), (2.00001, "above_2_atr"),
])
def test_distance_categories_include_their_upper_boundary(value, expected):
    assert distance_band(value) == expected


def test_all_qualified_ranges_survive_even_outside_the_primary_quality_band():
    _, cfg, scan = _scan()
    assert select_adaptive_range(scan.candidates, cfg).window == 20
    evidence = multi_range_diagnostics(scan, as_of="2025-07-01", close=12.7, low=11.8)
    assert [row["window"] for row in evidence["ranges"]] == [20, 30, 45, 60]
    assert evidence["ranges"][2]["quality"] == .65  # below best - 0.10
    assert [row["is_primary"] for row in evidence["ranges"]] == [True, False, False, False]
    assert evidence["ranges"][1]["creek_distance_atr"] == .5
    assert evidence["ranges"][2]["support_distance_atr"] == 1.


def test_sos_reports_nearest_unbroken_longer_creek_without_running_another_detector():
    _, _, scan = _scan()
    evidence = multi_range_diagnostics(scan, as_of="2025-07-01", close=12.7, low=11.8)
    sos = evidence["sos"]
    assert sos["crossed_windows"] == [20, 30]
    assert sos["unbroken_windows"] == [45, 60]
    assert sos["longer_above_primary_windows"] == [30, 45, 60]
    assert sos["nearest_overhead_window"] == 45
    assert sos["overhead_distance_atr"] == pytest.approx(.3)
    assert sos["overhead_distance_pct"] == pytest.approx((13/12.7-1)*100)
    assert multi_range_diagnostics(scan, as_of="d", close=14.1, low=12.)["sos"]["nearest_overhead_window"] is None
    equal = multi_range_diagnostics(scan, as_of="d", close=13., low=12.)["sos"]
    assert 45 in equal["unbroken_windows"] and 45 not in equal["crossed_windows"]
    assert equal["nearest_overhead_window"] == 60


@pytest.mark.parametrize(("low", "close", "context", "reclaimed", "unreclaimed"), [
    (9.8, 10.2, "primary_only_reclaimed", [20], []),
    (9.2, 10.2, "multiple_reclaimed", [20, 30], []),
    (9.2, 9.8, "partially_reclaimed", [30], [20]),
    (9.2, 9.5, "no_reclaimed_support", [], [20, 30]),
])
def test_spring_separates_local_multi_window_and_partial_recovery(low, close, context, reclaimed, unreclaimed):
    _, _, scan = _scan()
    evidence = multi_range_diagnostics(scan, as_of="d", close=close, low=low)["spring"]
    assert evidence["context"] == context
    assert evidence["reclaimed_windows"] == reclaimed
    assert evidence["unreclaimed_windows"] == unreclaimed
    assert evidence["longer_support_windows"] == [30, 45, 60]


def test_invalid_or_absent_primary_and_rejected_candidates_do_not_create_evidence():
    _, _, scan = _scan()
    assert multi_range_diagnostics(AdaptiveRangeScan(None, scan.candidates), as_of="d", close=12., low=10.) == {}
    for atr in (0., float("nan")):
        assert multi_range_diagnostics(replace(scan, selected=replace(scan.selected, atr=atr)), as_of="d", close=12., low=10.) == {}
    rejected = replace(scan.candidates[-1], rejection_reasons=("INSUFFICIENT_TESTS",))
    evidence = multi_range_diagnostics(replace(scan, candidates=(*scan.candidates[:-1], rejected)), as_of="d", close=12., low=10.)
    assert [row["window"] for row in evidence["ranges"]] == [20, 30, 45]


def _event_frame(kind):
    frame, cfg, _ = _scan()
    row = {"date": frame.date.iloc[-1] + pd.offsets.BDay(), "volume": 5000.}
    if kind == "SOS":
        row.update(open=11.8, high=13.4, low=11.7, close=13.3)
    else:
        row.update(open=10.2, high=10.9, low=9.5, close=10.7, volume=600.)
    frame = pd.concat([frame, pd.DataFrame([row])], ignore_index=True)
    return frame, cfg


@pytest.mark.parametrize("kind", ["SOS", "SPRING"])
def test_diagnostics_preserve_signals_and_freeze_pre_event_atr(monkeypatch, kind):
    frame, cfg = _event_frame(kind)
    result = analyze_wyckoff_v2("TEST", frame, cfg)
    events = [event for event in result.events if event.detected_at == str(frame.date.iloc[-1].date())]
    assert any(event.event_type.startswith(kind) for event in events)
    target = next(event for event in events if event.event_type.startswith(kind))
    inputs = prepare_range_inputs(frame, cfg)
    assert target.range_diagnostics["reference_atr"] == inputs.atr[-2]
    assert target.range_diagnostics["reference_atr"] != inputs.atr[-1]
    later = pd.concat([frame, frame.tail(1).assign(date=frame.date.iloc[-1]+pd.offsets.BDay(), high=15., close=14.)], ignore_index=True)
    replay = analyze_wyckoff_v2("TEST", later, cfg)
    historical = next(event for event in replay.events if event.event_id == target.event_id)
    assert historical.range_snapshot == target.range_snapshot
    assert historical.range_diagnostics == target.range_diagnostics
    monkeypatch.setattr(engine, "multi_range_diagnostics", lambda *_args, **_kwargs: {})
    without = analyze_wyckoff_v2("TEST", frame, cfg)
    assert result.entries == without.entries
    assert result.state_transitions == without.state_transitions
    assert [replace(event, range_diagnostics={}) for event in result.events] == list(without.events)
    assert result.diagnostics["selected_range"] == without.diagnostics["selected_range"]


def test_archive_hit_restores_candidates_and_complete_event_snapshots(tmp_path):
    frame, cfg = _event_frame("SOS")
    archive = RangeScanArchive(tmp_path, "TEST", cfg)
    fresh = analyze_wyckoff_v2("TEST", frame, cfg, range_archive=archive)
    archive.flush()
    cached_archive = RangeScanArchive(tmp_path, "TEST", cfg)
    assert analyze_wyckoff_v2("TEST", frame, cfg, range_archive=cached_archive) == fresh
    assert cached_archive.hits > 0
    full = AnalysisArchive(tmp_path, "TEST", cfg, frame)
    full.save(fresh)
    assert full.load() == fresh
    before = asdict(fresh.events[-1].range_snapshot)
    assert asdict(full.load().events[-1].range_snapshot) == before


def test_research_statistics_count_detection_events_without_changing_entries():
    frame, cfg = _event_frame("SOS")
    future = frame.tail(1).copy()
    future["date"] += pd.offsets.BDay()
    frame = pd.concat([frame, future], ignore_index=True)
    report = run_event_backtest_frames([("TEST", frame)], cfg, horizons=(1,))
    evidence = report["multi_range"]
    assert sum(evidence["primary_window_proportions"].values()) == pytest.approx(1.)
    assert evidence["events"]["sos"] >= 1
    assert evidence["outcomes"]["sos_overhead"]
    assert report["affects_formal_selection"] is False


def test_candidate_archive_checksum_prevents_corrupt_historical_diagnostics(tmp_path):
    frame, cfg = _event_frame("SOS")
    archive = RangeScanArchive(tmp_path, "TEST", cfg)
    fresh = analyze_wyckoff_v2("TEST", frame, cfg, range_archive=archive)
    archive.flush()
    with gzip.open(archive.path, "rt", encoding="utf-8") as handle:
        payload = json.load(handle)
    for record in payload["records"].values():
        record["candidates"].append({"window": 999})
        for candidate in record["candidates"]:
            candidate["creek"] = 999.
    with gzip.open(archive.path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle)
    corrupt = RangeScanArchive(tmp_path, "TEST", cfg)
    assert analyze_wyckoff_v2("TEST", frame, cfg, range_archive=corrupt) == fresh
    assert corrupt.hits == 0
