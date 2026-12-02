from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd

import app.wyckoff.v2.engine as v2_engine
from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.models import TradingRangeSnapshot, WyckoffEvent, WyckoffV2Analysis


def test_latest_payload_includes_new_confirmation_but_not_stale_event() -> None:
    range_snapshot = TradingRangeSnapshot(
        range_id="r", support=9.0, resistance=11.0, creek=11.0,
        window_start="2026-01-01", window_end="2026-02-01", established_at="2026-02-02",
        atr=1.0, width_atr=2.0, width_pct=0.2, tolerance=0.1,
        support_tests=2, resistance_tests=2, quality=0.8,
    )
    events = (
        WyckoffEvent("old", "000001.SZ", "SOS", "r", "SOS_CONFIRMED", "2026-02-03", range_snapshot, confirmed_at="2026-02-04"),
        WyckoffEvent("stale", "000001.SZ", "LPS", "r", "LPS_CANDIDATE", "2026-02-02", range_snapshot),
    )
    payload = WyckoffV2Analysis("000001.SZ", events, (), {}).latest_payload("2026-02-04")

    assert [event["event_id"] for event in payload["events"]] == ["old"]


def _range_frame() -> pd.DataFrame:
    periods = 120
    close = 11.0 + 0.8 * np.sin(np.linspace(0, 10 * np.pi, periods))
    return pd.DataFrame(
        {
            "date": pd.bdate_range("2025-01-01", periods=periods),
            "open": close - 0.05,
            "high": close + 0.25,
            "low": close - 0.25,
            "close": close,
            "volume": np.full(periods, 1_000.0),
        }
    )


def _append(frame: pd.DataFrame, *, open_: float, high: float, low: float, close: float, volume: float) -> pd.DataFrame:
    date = pd.Timestamp(frame["date"].iloc[-1]) + pd.offsets.BusinessDay()
    return pd.concat(
        [
            frame,
            pd.DataFrame({"date": [date], "open": [open_], "high": [high], "low": [low], "close": [close], "volume": [volume]}),
        ],
        ignore_index=True,
    )


def _config() -> WyckoffV2Config:
    return WyckoffV2Config(range_width_atr_min=3.0, range_width_atr_max=14.0, sos_volume_lookback=20)


def _freeze_test_range(monkeypatch) -> None:
    snapshot = TradingRangeSnapshot(
        range_id="", support=10.0, resistance=11.0, creek=11.0,
        window_start="2025-01-01", window_end="2025-06-17", established_at="2025-06-17",
        atr=1.0, width_atr=1.0, width_pct=10.0, tolerance=0.1,
        support_tests=3, resistance_tests=3, quality=0.8,
    )
    monkeypatch.setattr(v2_engine, "identify_range_before", lambda *_args: snapshot)
    monkeypatch.setattr(v2_engine, "evr_candidate", lambda *_args: None)


def test_sos_is_not_redetected_while_same_range_observation_is_open(monkeypatch) -> None:
    _freeze_test_range(monkeypatch)
    monkeypatch.setattr(v2_engine, "spring_candidate", lambda *_args: None)
    frame = _range_frame()
    first_index = len(frame)
    for close in (12.0, 12.1, 11.8, 11.8, 12.2):
        frame = _append(frame, open_=close - 0.3, high=close + 0.1, low=close - 0.4, close=close, volume=4_000.0)
    monkeypatch.setattr(v2_engine, "sos_candidate", lambda _frame, index, *_args: {"test": 1.0}
                        if index in {first_index, first_index + 1, first_index + 4} else None)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, replace(_config(), lps_max_bars_after_sos=2), full_replay=True)

    events = [event for event in analysis.events if event.event_type == "SOS"]
    assert [event.detected_at for event in events] == [str(frame.date.iloc[index].date()) for index in (first_index, first_index + 4)]
    assert events[0].confirmed_at == str(frame.date.iloc[first_index + 1].date())
    assert [event["event_id"] for event in analysis.latest_payload(events[0].confirmed_at)["events"]] == [events[0].event_id]


def test_spring_confirmation_does_not_create_another_spring_in_same_range_on_same_day(monkeypatch) -> None:
    _freeze_test_range(monkeypatch)
    monkeypatch.setattr(v2_engine, "sos_candidate", lambda *_args: None)
    frame = _range_frame()
    first_index = len(frame)
    frame = _append(frame, open_=10.1, high=10.7, low=9.6, close=10.5, volume=600.0)
    frame = _append(frame, open_=10.5, high=12.0, low=10.0, close=11.8, volume=1_200.0)
    monkeypatch.setattr(v2_engine, "spring_candidate", lambda _frame, index, *_args: ("SPRING_LOW_SUPPLY", {})
                        if index in {first_index, first_index + 1} else None)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config(), full_replay=True)

    springs = [event for event in analysis.events if event.event_type.startswith("SPRING_")]
    assert len(springs) == 1
    assert springs[0].confirmed_at == str(frame.date.iloc[first_index + 1].date())


def test_neutral_spring_only_emits_an_entry_after_a_valid_test() -> None:
    frame = _range_frame()
    # Expected frozen support is near 10.0; this is a controlled penetration
    # with a strong recovery.  The following bar is a quiet, narrow Test.
    frame = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)
    frame = _append(frame, open_=10.20, high=10.50, low=9.98, close=10.48, volume=500.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    assert any(event.event_type.startswith("SPRING_") and event.state == "TEST_VALID" for event in analysis.events)
    assert any(entry.entry_type == "spring_standard" for entry in analysis.entries)
    assert not any(entry.entry_type == "spring_aggressive" for entry in analysis.entries)


def test_spring_failure_is_recorded_when_the_spring_low_breaks() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)
    frame = _append(frame, open_=9.70, high=9.90, low=9.10, close=9.45, volume=1_300.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    assert any(event.event_type.startswith("SPRING_") and event.state == "HARD_INVALIDATION" for event in analysis.events)


def test_low_supply_spring_test_uses_normal_volume_not_a_forced_ratio_to_spring_volume() -> None:
    frame = _range_frame()
    # 0.60x normal volume is Low Supply. The Test remains low relative to
    # normal volume (0.75x), but is deliberately higher than the Spring bar.
    frame = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=600.0)
    frame = _append(frame, open_=10.20, high=10.50, low=9.98, close=10.48, volume=750.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    spring = next(event for event in analysis.events if event.event_type == "SPRING_LOW_SUPPLY")
    assert spring.state == "TEST_VALID"
    assert any(entry.entry_type == "spring_standard" for entry in analysis.entries)


def test_middle_volume_spring_is_neutral_not_low_supply() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    assert any(event.event_type == "SPRING_NEUTRAL" for event in analysis.events)
    assert not any(event.event_type == "SPRING_LOW_SUPPLY" for event in analysis.events)


def test_spring_test_must_return_to_the_frozen_support_area() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)
    # A quiet bar far above the frozen support is not a supply Test.
    frame = _append(frame, open_=11.00, high=11.20, low=10.85, close=11.10, volume=500.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    spring = next(event for event in analysis.events if event.event_type == "SPRING_NEUTRAL")
    assert spring.state == "WAIT_TEST"
    assert not any(entry.entry_type == "spring_standard" for entry in analysis.entries)


def test_lps_requires_confirmed_sos_and_frozen_creek() -> None:
    frame = _range_frame()
    # SOS: prior close remains below the creek; the bar closes through it with
    # a wide spread, high CLV and high volume percentile.
    frame = _append(frame, open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    frame = _append(frame, open_=12.05, high=12.25, low=11.90, close=12.05, volume=900.0)
    frame = _append(frame, open_=12.00, high=12.35, low=11.95, close=12.25, volume=850.0)
    frame = _append(frame, open_=12.30, high=12.75, low=12.20, close=12.65, volume=1_300.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    lps = [event for event in analysis.events if event.event_type == "LPS"]

    assert lps
    assert lps[-1].state == "LPS_CONFIRMED"
    assert lps[-1].parent_event_id is not None
    assert any(event.event_type == "SOS" and event.state == "SOS_CONFIRMED" for event in analysis.events)
    assert any(entry.entry_type == "lps_standard" for entry in analysis.entries)


def test_range_bottom_shrinkage_without_sos_never_becomes_lps() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=10.20, high=10.45, low=9.95, close=10.20, volume=400.0)
    frame = _append(frame, open_=10.15, high=10.35, low=10.00, close=10.25, volume=350.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    assert not [event for event in analysis.events if event.event_type == "LPS"]


def test_lps_requires_contraction_against_normal_volume_as_well_as_sos_volume() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=11.55, high=12.85, low=11.45, close=12.65, volume=10_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    # 0.60x SOS volume looks dry in isolation, but is six times normal volume.
    frame = _append(frame, open_=12.05, high=12.25, low=11.90, close=12.05, volume=6_000.0)
    frame = _append(frame, open_=12.00, high=12.35, low=11.95, close=12.25, volume=6_000.0)
    frame = _append(frame, open_=12.30, high=12.75, low=12.20, close=12.65, volume=6_000.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    lps = [event for event in analysis.events if event.event_type == "LPS"]
    assert lps and lps[-1].state == "LPS_CANDIDATE"
    assert not any(entry.entry_type == "lps_standard" for entry in analysis.entries)


def test_replay_does_not_change_an_already_detected_event_when_future_bars_are_added() -> None:
    frame = _range_frame()
    initial = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)
    later = _append(initial, open_=10.20, high=10.70, low=9.98, close=10.48, volume=500.0)

    first = analyze_wyckoff_v2("000001.SZ", initial, _config())
    replayed = analyze_wyckoff_v2("000001.SZ", later, _config())

    detected_ids = {event.event_id for event in first.events if event.event_type.startswith("SPRING_")}
    assert detected_ids <= {event.event_id for event in replayed.events}


def test_spring_freezes_research_features_without_turning_them_into_filters() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    spring = next(event for event in analysis.events if event.event_type.startswith("SPRING_"))
    assert spring.research["spring_penetration_atr"] > 0
    assert spring.research["spring_reclaim_atr"] > 0
    assert spring.research["background"] in {"BACKGROUND_DOWN", "BACKGROUND_SIDEWAYS", "BACKGROUND_UP"}
    payload = analysis.latest_payload(str(frame["date"].iloc[-1].date()))
    assert "selected_window" not in payload["events"][0]["range_snapshot"]


def test_lps_diagnostics_expose_the_classic_funnel() -> None:
    frame = _range_frame()
    frame = _append(frame, open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    frame = _append(frame, open_=12.05, high=12.25, low=11.90, close=12.05, volume=900.0)
    frame = _append(frame, open_=12.00, high=12.35, low=11.95, close=12.25, volume=850.0)
    frame = _append(frame, open_=12.30, high=12.75, low=12.20, close=12.65, volume=1_300.0)

    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())

    assert analysis.diagnostics["funnel"]["SOS_DETECTED"] >= 1
    assert analysis.diagnostics["funnel"]["LPS_CLASSIC_CONFIRMED"] >= 1


def test_high_effort_spring_is_observation_without_aggressive_entry() -> None:
    frame = _append(_range_frame(), open_=10.25, high=10.70, low=9.65, close=10.50, volume=4_000.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    assert any(event.event_type == "SPRING_HIGH_EFFORT" for event in analysis.events)
    assert not any(entry.entry_type == "spring_aggressive" for entry in analysis.entries)


def _spring_with_weak_close_test() -> pd.DataFrame:
    frame = _append(_range_frame(), open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)
    return _append(frame, open_=10.45, high=10.50, low=9.98, close=10.02, volume=500.0)


def test_weak_close_supply_test_is_valid_then_confirms_on_later_breakout() -> None:
    frame = _spring_with_weak_close_test()
    observed = analyze_wyckoff_v2("000001.SZ", frame, _config())
    spring = next(event for event in observed.events if event.event_type.startswith("SPRING_"))
    candidate_date = str(frame.date.iloc[-1].date())
    assert spring.state == "TEST_VALID"
    assert spring.tested_at == candidate_date
    assert spring.confirmed_at is None
    assert observed.latest_payload(candidate_date)["events"]
    assert [entry["entry_type"] for entry in observed.latest_payload(candidate_date)["entries"]] == ["spring_standard"]
    frame = _append(frame, open_=10.10, high=10.45, low=10.02, close=10.30, volume=650.0)
    frame = _append(frame, open_=10.40, high=11.10, low=10.20, close=11.00, volume=1_200.0)
    confirmed = analyze_wyckoff_v2("000001.SZ", frame, _config())
    spring = next(event for event in confirmed.events if event.event_id == spring.event_id)
    assert spring.state == "SPRING_CONFIRMED"
    assert spring.confirmed_at == str(frame.date.iloc[-1].date())
    assert spring.tested_at == candidate_date
    assert spring.test_candidate_at is None
    assert any(entry.entry_type == "spring_conservative" for entry in confirmed.entries)
    assert not any(entry.entry_type == "spring_conservative" for entry in observed.entries)


def test_spring_structural_invalidation_prevents_confirmation_after_test() -> None:
    frame = _spring_with_weak_close_test()
    frame = _append(frame, open_=10.10, high=11.10, low=9.00, close=11.00, volume=1_200.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    assert not any(entry.entry_type == "spring_conservative" for entry in analysis.entries)
    assert any(event.state == "HARD_INVALIDATION" for event in analysis.events if event.event_type.startswith("SPRING_"))


def test_low_supply_spring_can_confirm_directly_without_a_test() -> None:
    frame = _append(_range_frame(), open_=10.25, high=10.70, low=9.65, close=10.50, volume=600.0)
    frame = _append(frame, open_=10.55, high=11.45, low=10.45, close=11.35, volume=1_200.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    spring = next(event for event in analysis.events if event.event_type == "SPRING_LOW_SUPPLY")
    assert spring.state == "SPRING_CONFIRMED"
    assert spring.research["confirmation_path"] == "direct"
    assert spring.test_candidate_at is None
    assert any(entry.entry_type == "spring_direct_confirmed" for entry in analysis.entries)
    assert not any(entry.entry_type == "spring_standard" for entry in analysis.entries)


def test_neutral_spring_does_not_use_the_low_supply_direct_confirmation() -> None:
    frame = _append(_range_frame(), open_=10.25, high=10.70, low=9.65, close=10.50, volume=1_000.0)
    frame = _append(frame, open_=10.55, high=11.45, low=10.45, close=11.35, volume=1_200.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    assert not any(entry.entry_type == "spring_direct_confirmed" for entry in analysis.entries)


def test_spring_test_and_demand_confirmation_keep_separate_dates() -> None:
    frame = _append(_range_frame(), open_=10.25, high=10.70, low=9.65, close=10.50, volume=600.0)
    frame = _append(frame, open_=10.20, high=10.50, low=9.98, close=10.48, volume=500.0)
    tested = analyze_wyckoff_v2("000001.SZ", frame, _config())
    test_day = str(frame.date.iloc[-1].date())
    spring = next(event for event in tested.events if event.event_type.startswith("SPRING_"))
    assert spring.tested_at == test_day
    assert spring.confirmed_at is None
    assert tested.latest_payload(test_day)["signals"] == ["spring_standard"]
    frame = _append(frame, open_=10.50, high=11.20, low=10.40, close=11.05, volume=1_200.0)
    later = analyze_wyckoff_v2("000001.SZ", frame, _config())
    spring = next(event for event in later.events if event.event_id == spring.event_id)
    assert spring.tested_at == test_day
    assert spring.confirmed_at == str(frame.date.iloc[-1].date())
    assert [(item.state, item.at) for item in later.state_transitions if item.event_id == spring.event_id] == [
        ("SPRING_DETECTED", spring.detected_at),
        ("TEST_VALID", test_day),
        ("SPRING_CONFIRMED", spring.confirmed_at),
    ]


def test_creek_breakdown_cannot_create_an_lps_candidate_on_its_first_bar() -> None:
    frame = _append(_range_frame(), open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    frame = _append(frame, open_=12.05, high=12.10, low=9.50, close=9.70, volume=5_000.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    assert not any(event.event_type == "LPS" for event in analysis.events)
    assert analysis.diagnostics["rejection_reasons"]["CREEK_INVALIDATED"] >= 1
    frame = _append(frame, open_=9.80, high=10.30, low=9.60, close=10.10, volume=1_000.0)
    later = analyze_wyckoff_v2("000001.SZ", frame, _config())
    assert not any(event.event_type == "LPS" for event in later.events)


def test_failed_lps_ends_parent_observation_when_both_lps_paths_are_exhausted() -> None:
    frame = _append(_range_frame(), open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    frame = _append(frame, open_=12.05, high=12.25, low=11.90, close=12.05, volume=900.0)
    before = analyze_wyckoff_v2("000001.SZ", frame, _config())
    candidate = next(event for event in before.events if event.event_type == "LPS")
    assert candidate.state == "LPS_CANDIDATE"

    frame = _append(frame, open_=12.05, high=12.10, low=9.50, close=9.70, volume=5_000.0)
    failed_at = str(frame.date.iloc[-1].date())
    frame = _append(frame, open_=9.80, high=10.30, low=9.60, close=10.10, volume=1_000.0)
    after = analyze_wyckoff_v2("000001.SZ", frame, _config())
    failed = next(event for event in after.events if event.event_id == candidate.event_id)
    assert failed.state == "LPS_FAILED"
    assert failed.invalidated_at == failed_at
    assert [(item.state, item.at) for item in after.state_transitions
            if item.event_id == candidate.parent_event_id and item.kind == "observation"] == [
        ("LPS_OBSERVATION", str(frame.date.iloc[-4].date())),
        ("LPS_OBSERVATION_ENDED", failed_at),
    ]
    assert not any(event.event_type.startswith("LPS") and event.detected_at > failed_at for event in after.events)


def test_valid_spring_test_expires_without_confirmation_and_does_not_reemit_daily() -> None:
    frame = _spring_with_weak_close_test()
    candidate_day = str(frame.date.iloc[-1].date())
    frame = _append(frame, open_=10.10, high=10.60, low=10.02, close=10.30, volume=900.0)
    waiting = analyze_wyckoff_v2("000001.SZ", frame, _config())
    assert not waiting.latest_payload(str(frame.date.iloc[-1].date()))["events"]
    for _ in range(10):
        frame = _append(frame, open_=10.10, high=10.60, low=10.02, close=10.30, volume=900.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    spring = next(event for event in analysis.events if event.tested_at == candidate_day)
    assert spring.state == "NO_FOLLOW_THROUGH"
    assert spring.invalidated_at == str(frame.date.iloc[-1].date())
    assert not any(entry.entry_type == "spring_conservative" for entry in analysis.entries)


def test_uncontracted_supply_does_not_become_a_spring_test_candidate() -> None:
    frame = _append(_range_frame(), open_=10.25, high=10.70, low=9.65, close=10.50, volume=4_000.0)
    frame = _append(frame, open_=10.50, high=10.70, low=9.98, close=10.02, volume=2_000.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    spring = next(event for event in analysis.events if event.event_type == "SPRING_HIGH_EFFORT")
    assert spring.state == "WAIT_TEST"
    assert spring.test_candidate_at is None


def test_failed_sos_cannot_recover_as_an_old_lps_parent() -> None:
    frame = _append(_range_frame(), open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    original = analyze_wyckoff_v2("000001.SZ", frame, _config())
    parent = next(event for event in original.events if event.event_type == "SOS")
    frame = _append(frame, open_=12.20, high=12.30, low=10.50, close=10.60, volume=2_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, _config())
    event = next(event for event in analysis.events if event.event_id == parent.event_id)
    assert event.state == "SOS_FAILED"
    assert event.confirmed_at is None
    assert not any(event.parent_event_id == parent.event_id for event in analysis.events)


def test_shallow_lps_candidate_fails_when_it_returns_below_creek() -> None:
    frame = _append(_range_frame(), open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    frame = _append(frame, open_=12.65, high=12.80, low=12.50, close=12.60, volume=900.0)
    before = analyze_wyckoff_v2("000001.SZ", frame, _config())
    candidate = next(event for event in before.events if event.event_type == "LPS_SHALLOW")
    assert candidate.state == "LPS_SHALLOW_CANDIDATE"
    frame = _append(frame, open_=12.50, high=12.60, low=11.90, close=12.10, volume=900.0)
    after = analyze_wyckoff_v2("000001.SZ", frame, _config())
    candidate = next(event for event in after.events if event.event_id == candidate.event_id)
    assert candidate.state == "LPS_FAILED"
    assert candidate.invalidated_at == str(frame.date.iloc[-1].date())


def test_shallow_lps_candidate_expires_without_demand_confirmation() -> None:
    frame = _append(_range_frame(), open_=11.55, high=12.85, low=11.45, close=12.65, volume=4_000.0)
    frame = _append(frame, open_=12.20, high=12.75, low=12.05, close=12.55, volume=1_200.0)
    frame = _append(frame, open_=12.65, high=12.80, low=12.50, close=12.60, volume=900.0)
    frame = _append(frame, open_=12.60, high=12.75, low=12.50, close=12.60, volume=900.0)
    frame = _append(frame, open_=12.60, high=12.75, low=12.50, close=12.60, volume=900.0)
    cfg = WyckoffV2Config(range_width_atr_min=3.0, range_width_atr_max=14.0, sos_volume_lookback=20, lps_max_bars_after_sos=3)
    analysis = analyze_wyckoff_v2("000001.SZ", frame, cfg)
    candidate = next(event for event in analysis.events if event.event_type == "LPS_SHALLOW")
    assert candidate.state == "LPS_FAILED"
    assert candidate.invalidated_at == str(frame.date.iloc[-1].date())
