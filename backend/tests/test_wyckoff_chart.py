from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.strategy import router
from app.services import wyckoff_chart as chart
from app.wyckoff.v2.models import (
    TradingRangeSnapshot,
    WyckoffEvent,
    WyckoffStateTransition,
    WyckoffV2Analysis,
)


@pytest.fixture(autouse=True)
def isolated_chart_cache():
    chart._cache.clear()
    yield
    chart._cache.clear()


def _repo(tmp_path, rows=None):
    frame = pl.DataFrame(rows or {
        "date": [date(2026, 11, 23), date(2026, 11, 26), date(2026, 11, 27)],
        "open": [14., 14., 14.], "high": [15., 15., 15.],
        "low": [12.74, 13.16, 13.], "close": [14., 13.2, 15.], "volume": [100., 60., 100.],
    })
    return SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path),
                           get_daily=lambda *_args: frame, resolve_asset_type=lambda _symbol: "stock")


def _event():
    snapshot = TradingRangeSnapshot("range1", 13.78, 17., 17., "2026-10-01", "2026-11-20", "2026-11-20",
                                    1., 3.22, 23., .5, 2, 2, .8)
    return WyckoffEvent("s1", "603598.SH", "SPRING_NEUTRAL", "range1", "SPRING_DETECTED", "2026-11-23", snapshot)


def test_multi_range_diagnostics_are_transported_as_current_and_separate_frozen_snapshots(monkeypatch, tmp_path):
    frozen = {"as_of": "2026-11-23", "reference_atr": 1., "ranges": [{"window": 20, "creek": 17.}]}
    current = {"as_of": "2026-11-27", "reference_atr": 2., "ranges": [{"window": 60, "creek": 20.}]}
    event = replace(_event(), range_diagnostics=frozen)
    monkeypatch.setattr(chart, "analyze_wyckoff_v2", lambda symbol, *_args, **_kwargs:
                        WyckoffV2Analysis(symbol, (event,), (), {"multi_range": current}))
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _repo(tmp_path)
    response = TestClient(app).get("/api/strategies/wyckoff/603598.SH/timeline?as_of=2026-11-27")
    assert response.status_code == 200
    result = response.json()
    assert result["multi_range"] == current
    assert result["v2_events"][0]["range_diagnostics"] == frozen
    assert not list(tmp_path.iterdir())


def test_prefix_replay_has_no_future_confirmation_or_state_and_no_writes(monkeypatch, tmp_path):
    seen = []

    def replay(symbol, frame, cfg, **_kwargs):
        cutoff = str(frame.date.max())[:10]
        seen.append(cutoff)
        event = _event()
        if cutoff == "2026-11-27":
            event = replace(event, state="SPRING_CONFIRMED", tested_at="2026-11-26", confirmed_at=cutoff)
        return WyckoffV2Analysis(symbol, (event,), (), {})

    monkeypatch.setattr(chart, "analyze_wyckoff_v2", replay)
    repo = _repo(tmp_path)
    past = chart.build_wyckoff_timeline(repo, "603598.SH", date(2026, 11, 23))
    latest = chart.build_wyckoff_timeline(repo, "603598.SH", date(2026, 11, 27))
    assert seen == ["2026-11-23", "2026-11-27"]
    assert past["v2_events"][0]["confirmed_at"] is None
    assert past["v2_events"][0]["state"] == "SPRING_DETECTED"
    assert latest["v2_events"][0]["confirmed_at"] == "2026-11-27"
    assert past["state_intervals"] == []
    assert not list(tmp_path.iterdir())
    chart.build_wyckoff_timeline(repo, "603598.SH", date(2026, 11, 27))
    assert len(seen) == 2  # same OHLCV/config reuses the bounded chart cache


def test_chart_replays_before_visible_window_to_keep_early_range_signals(monkeypatch, tmp_path):
    days = [date(2025, 1, 1) + timedelta(days=index) for index in range(400)]
    rows = {
        "date": days,
        "open": [10.] * 400, "high": [11.] * 400,
        "low": [9.] * 400, "close": [10.] * 400, "volume": [100.] * 400,
    }
    detected = days[90].isoformat()  # Within the displayed 320 bars, but close to its left edge.

    def replay(symbol, frame, cfg, **_kwargs):
        assert len(frame) == 400
        assert frame["date"].is_monotonic_increasing
        return WyckoffV2Analysis(symbol, (replace(_event(), detected_at=detected),), (), {})

    monkeypatch.setattr(chart, "analyze_wyckoff_v2", replay)
    result = chart.build_wyckoff_timeline(_repo(tmp_path, rows), "603598.SH", days[-1])
    assert result["history_start"] == days[80].isoformat()
    assert result["history_bars"] == 320
    assert [event["detected_at"] for event in result["v2_events"]] == [detected]


def test_recorded_verdicts_and_actual_config_are_transported_without_rejudging(monkeypatch, tmp_path):
    check = {"date": "2026-11-26", "event_id": "s1", "rvol20": 1.58, "clv": .04,
             "support_floor": 13.28, "negative_reasons": [],
             "checks": {"spring_low_valid": True, "volume_contraction": False, "negative_valid": True}}
    monkeypatch.setattr(chart, "analyze_wyckoff_v2", lambda symbol, *_args, **_kwargs:
                        WyckoffV2Analysis(symbol, (_event(),), (), {"spring_test_checks": [check]}))
    chart._cache.clear()
    result = chart.build_wyckoff_timeline(_repo(tmp_path), "603386.SH", date(2026, 11, 26), date(2026, 11, 23))
    rows = {row["key"]: row for row in result["checks"][0]["conditions"]}
    assert rows["spring_low_valid"]["threshold"] == "> 12.74"
    assert rows["volume_contraction"]["actual"]["RVOL20"] == 1.58
    assert rows["volume_contraction"]["passed"] is False
    assert "1.2" in rows["volume_contraction"]["threshold"]
    assert result["v2_events"][0]["invalidated_at"] is None


def test_missing_current_range_keeps_frozen_sos_and_lps_evidence(monkeypatch, tmp_path):
    sos = replace(_event(), event_id="sos1", event_type="SOS", state="SOS_CONFIRMED",
                  confirmed_at="2026-11-26")
    lps = replace(sos, event_id="lps1", event_type="LPS", state="LPS_CANDIDATE",
                  detected_at="2026-11-27", confirmed_at=None, parent_event_id=sos.event_id)
    diagnostics = {"selected_range": None, "range_candidates": [
        {"window": 30, "quality": .548, "support_tests": 2, "resistance_tests": 2,
         "inside_ratio": .967, "drift_width_ratio": .473, "slope_width_ratio": .421,
         "rejection_reasons": ["LOW_QUALITY"]},
    ]}
    monkeypatch.setattr(chart, "analyze_wyckoff_v2", lambda symbol, *_args, **_kwargs:
                        WyckoffV2Analysis(symbol, (sos, lps), (), diagnostics))
    result = chart.build_wyckoff_timeline(_repo(tmp_path), "603598.SH", date(2026, 11, 27))
    assert result["trading_range"] is None
    assert result["range_candidates"] == diagnostics["range_candidates"]
    assert [event["state"] for event in result["v2_events"]] == ["SOS_CONFIRMED", "LPS_CANDIDATE"]
    assert result["v2_events"][1]["parent_event_id"] == "sos1"
    assert result["v2_events"][1]["range_snapshot"]["creek"] == 17.


def test_api_empty_nonstock_and_invalid_window(monkeypatch, tmp_path):
    app = FastAPI()
    app.include_router(router)
    repo = _repo(tmp_path)
    app.state.repo = repo
    client = TestClient(app)
    monkeypatch.setattr(repo, "get_daily", lambda *_args: pl.DataFrame())
    response = client.get("/api/strategies/wyckoff/603598.SH/timeline?as_of=2026-11-27")
    assert response.status_code == 200
    assert response.json()["status"] == "no_data"
    assert client.get("/api/strategies/wyckoff/603598.SH/timeline?as_of=bad").status_code == 422
    assert client.get("/api/strategies/wyckoff/603598.SH/timeline?as_of=2026-11-27&history_start=2026-11-28").status_code == 422
    repo.resolve_asset_type = lambda _symbol: "index"
    assert client.get("/api/strategies/wyckoff/000001.SH/timeline?as_of=2026-11-27").status_code == 422


def test_replay_failure_does_not_replace_any_persisted_result(monkeypatch, tmp_path):
    monkeypatch.setattr(chart, "analyze_wyckoff_v2", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("bad data")))
    chart._cache.clear()
    with pytest.raises(ValueError, match="bad data"):
        chart.build_wyckoff_timeline(_repo(tmp_path), "603598.SH", date(2026, 11, 27))
    assert not list(tmp_path.iterdir())


def test_recorded_transitions_form_point_in_time_trading_day_spans():
    spring = _event()
    sos = replace(spring, event_id="sos1", event_type="SOS", state="SOS_CONFIRMED")
    evr = replace(spring, event_id="evr1", event_type="EVR", state="EVR_DETECTED")
    changes = (
        WyckoffStateTransition("s1", "range1", "SPRING_DETECTED", "2026-11-23"),
        WyckoffStateTransition("s1", "range1", "WAIT_TEST", "2026-11-24"),
        WyckoffStateTransition("s1", "range1", "TEST_VALID", "2026-11-25"),
        WyckoffStateTransition("s1", "range1", "SPRING_CONFIRMED", "2026-11-27"),
        WyckoffStateTransition("sos1", "range1", "SOS_CONFIRMED", "2026-11-24"),
        WyckoffStateTransition("sos1", "range1", "LPS_OBSERVATION", "2026-11-24", kind="observation"),
        WyckoffStateTransition("sos1", "range1", "LPS_OBSERVATION_ENDED", "2026-11-27", kind="observation"),
        WyckoffStateTransition("evr1", "range1", "EVR_DETECTED", "2026-11-24"),
    )
    analysis = WyckoffV2Analysis("603598.SH", (spring, sos, evr), (), {}, changes)
    dates = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"]
    rows = chart._state_intervals(analysis, dates)
    by_state = {(row["event_id"], row["state"]): row for row in rows}
    assert not any(row["event_id"] == "evr1" for row in rows)
    assert by_state["s1", "WAIT_TEST"]["start_at"] == "2026-11-24"
    assert by_state["s1", "TEST_VALID"]["end_at"] == "2026-11-26"
    assert by_state["s1", "SPRING_CONFIRMED"]["start_at"] == "2026-11-27"
    assert by_state["s1", "SPRING_CONFIRMED"]["end_at"] == "2026-11-27"
    assert by_state["sos1", "LPS_OBSERVATION"]["start_at"] == "2026-11-25"
    assert by_state["sos1", "LPS_OBSERVATION"]["end_at"] == "2026-11-26"
    assert by_state["sos1", "LPS_OBSERVATION_ENDED"]["start_at"] == "2026-11-27"
    past = chart._state_intervals(analysis, dates[:3])
    assert all(row["end_at"] <= "2026-11-25" for row in past)
    assert not any(row["state"] == "SPRING_CONFIRMED" for row in past)
