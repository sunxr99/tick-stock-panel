from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.backtest import run_event_backtest_frames
from app.wyckoff.v2.features import prepare_ohlcv
from app.wyckoff.v2.lps_rejection import evaluate_lps_rejection
from app.wyckoff.v2.replay_archive import AnalysisArchive
from app.wyckoff.v2.research_service import WyckoffV2ResearchService


def _frame(*, close: float, low: float = 10.0, high: float = 12.0, volume: float = 100.0,
           signal_limit_down: bool | None = False) -> pd.DataFrame:
    frame = pd.DataFrame({
        "date": pd.bdate_range("2026-01-01", periods=22),
        "open": [11.0] * 22,
        "high": [12.0] * 21 + [high],
        "low": [10.0] * 21 + [low],
        "close": [11.0] * 21 + [close],
        "volume": [100.0] * 21 + [volume],
        "signal_limit_down": [False] * 21 + [signal_limit_down],
    })
    return frame


@pytest.mark.parametrize(("down_atr", "position", "relative_volume", "expected"), [
    (0.5, 0.2, 0.6, []),
    (0.8, 0.2, 1.8, []),
    (1.2, 0.2, 1.8, ["HIGH_VOLUME_DECLINE"]),
    (1.2, 0.2, 0.6, []),
    (1.8, 0.2, 0.6, ["LARGE_WEAK_DECLINE"]),
    (1.8, 0.8, 2.0, []),
    (2.6, 0.8, 0.6, ["EXTREME_DECLINE"]),
    (1.0, 0.3, 1.5, ["HIGH_VOLUME_DECLINE"]),
    (1.5, 0.3, 0.6, ["LARGE_WEAK_DECLINE"]),
    (2.5, 0.8, 0.6, ["EXTREME_DECLINE"]),
])
def test_negative_evidence_matrix(down_atr: float, position: float, relative_volume: float, expected: list[str]) -> None:
    # Previous close 11; ATR 1.  A 10-unit spread makes the position exact.
    close = 11.0 - down_atr
    low = close - position * 10.0
    frame = _frame(close=close, low=low, high=low + 10.0, volume=100 * relative_volume)
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["reasons"] == expected


def test_limit_down_filters_one_price_bar_even_without_atr() -> None:
    frame = _frame(close=10.0, low=10.0, high=10.0, volume=20, signal_limit_down=True)
    result = evaluate_lps_rejection(frame, 21, 0.0, WyckoffV2Config())
    assert result["reasons"] == ["LIMIT_DOWN"]
    assert {"down_atr", "close_position"} <= set(result["missing_metrics"])


def test_no_limit_and_zero_spread_are_not_weak_close() -> None:
    frame = _frame(close=10.0, low=10.0, high=10.0, signal_limit_down=True)
    frame["has_price_limit"] = [True] * 21 + [False]
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["reasons"] == []
    assert result["close_position"] is None


def test_volume_uses_20_valid_prior_days_and_never_today() -> None:
    frame = _frame(close=9.8, volume=150)
    frame.loc[18:20, "volume"] = 0.0
    frame.loc[0:2, "volume"] = 200.0
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["relative_volume"] is None  # Only 18 valid prior bars.
    assert result["reasons"] == []
    frame.loc[18:20, "volume"] = 100.0
    assert evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())["relative_volume"] == 1.5
    with_suspension = pd.concat([frame.iloc[:10], frame.iloc[[10]], frame.iloc[10:]], ignore_index=True)
    with_suspension.loc[10, "volume"] = 0.0
    assert evaluate_lps_rejection(with_suspension, 22, 1.0, WyckoffV2Config())["relative_volume"] == 1.5


def test_missing_limit_and_atr_only_disable_dependent_rules() -> None:
    frame = _frame(close=8.4, low=8.0, high=10.0, signal_limit_down=None)
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["reasons"] == ["LARGE_WEAK_DECLINE", "EXTREME_DECLINE"]
    assert "is_limit_down" in result["missing_metrics"]
    result = evaluate_lps_rejection(frame, 21, float("nan"), WyckoffV2Config())
    assert result["reasons"] == []
    assert "down_atr" in result["missing_metrics"]


def test_missing_optional_limit_data_does_not_remove_a_trading_bar() -> None:
    frame = _frame(close=10.0, signal_limit_down=None)
    assert len(prepare_ohlcv(frame, include_limit_data=True)) == len(frame)


def test_adjusted_prices_use_prior_adjusted_close_with_prior_atr() -> None:
    frame = _frame(close=10.0)
    frame.loc[20, "close"] = 20.0
    frame.loc[21, "close"] = 19.0
    frame.loc[21, "low"] = 18.0
    frame.loc[21, "high"] = 20.0
    frame["raw_close"] = [10.0] * 22
    result = evaluate_lps_rejection(frame, 21, 2.0, WyckoffV2Config())
    assert result["down_atr"] == 0.5


def test_all_reasons_and_configured_threshold() -> None:
    frame = _frame(close=8.4, low=8.4, high=10.4, volume=200, signal_limit_down=True)
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["reasons"] == ["LIMIT_DOWN", "HIGH_VOLUME_DECLINE", "LARGE_WEAK_DECLINE", "EXTREME_DECLINE"]
    relaxed = replace(WyckoffV2Config(), lps_negative_extreme_decline_atr_min=3.0)
    assert "EXTREME_DECLINE" not in evaluate_lps_rejection(frame, 21, 1.0, relaxed)["reasons"]


def test_limit_price_uses_raw_price_when_available() -> None:
    frame = _frame(close=10.0, signal_limit_down=None)
    frame["raw_close"] = [11.0] * 21 + [9.9]
    frame["limit_down"] = [9.0] * 21 + [9.9]
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["reasons"] == ["LIMIT_DOWN"]


def test_unrestricted_sentinel_overrides_derived_limit_signal() -> None:
    frame = _frame(close=10.0, signal_limit_down=True)
    frame["limit_down"] = [9.0] * 21 + [10000.0]
    result = evaluate_lps_rejection(frame, 21, 1.0, WyckoffV2Config())
    assert result["is_limit_down"] is False
    assert result["reasons"] == []


def test_archive_digest_tracks_limit_inputs_only_when_filter_enabled() -> None:
    frame = _frame(close=10.0, signal_limit_down=False)
    changed = frame.copy()
    changed.loc[21, "signal_limit_down"] = True
    cfg = WyckoffV2Config()
    root = Path("unused")
    assert AnalysisArchive(root, "000001.SZ", cfg, frame).input_digest != AnalysisArchive(root, "000001.SZ", cfg, changed).input_digest
    disabled = replace(cfg, lps_negative_filter_enabled=False, spring_test_negative_filter_enabled=False)
    assert AnalysisArchive(root, "000001.SZ", disabled, frame).input_digest == AnalysisArchive(root, "000001.SZ", disabled, changed).input_digest


def test_filtered_lps_retries_next_day_without_changing_sos() -> None:
    periods = 120
    close = 11.0 + 0.8 * np.sin(np.linspace(0, 10 * np.pi, periods))
    frame = pd.DataFrame({
        "date": pd.bdate_range("2025-01-01", periods=periods),
        "open": close - 0.05, "high": close + 0.25, "low": close - 0.25,
        "close": close, "volume": np.full(periods, 1000.0),
    })

    def append(open_: float, high: float, low: float, close_: float, volume: float) -> None:
        nonlocal frame
        frame = pd.concat([frame, pd.DataFrame({
            "date": [pd.Timestamp(frame.date.iloc[-1]) + pd.offsets.BusinessDay()],
            "open": [open_], "high": [high], "low": [low], "close": [close_], "volume": [volume],
        })], ignore_index=True)

    append(11.55, 12.85, 11.45, 12.65, 4000)
    append(12.20, 12.75, 12.05, 12.55, 1200)
    append(12.20, 12.30, 11.50, 11.52, 2200)
    append(11.80, 12.20, 11.70, 12.05, 600)
    cfg = WyckoffV2Config(
        range_width_atr_min=3, range_width_atr_max=14, sos_volume_lookback=20,
        lps_close_below_creek_atr=10, lps_pullback_depth_atr_max=10,
    )
    before = analyze_wyckoff_v2("000001.SZ", frame, replace(cfg, lps_negative_filter_enabled=False))
    after = analyze_wyckoff_v2("000001.SZ", frame, cfg)
    before_sos = [(event.event_id, event.state) for event in before.events if event.event_type == "SOS"]
    after_sos = [(event.event_id, event.state) for event in after.events if event.event_type == "SOS"]
    assert before_sos == after_sos
    assert [event for event in before.events if event.event_type != "LPS"] == [
        event for event in after.events if event.event_type != "LPS"
    ]
    assert [event.detected_at for event in before.events if event.event_type == "LPS"] == ["2025-06-20"]
    assert [event.detected_at for event in after.events if event.event_type == "LPS"] == ["2025-06-23"]
    assert any(event["event_type"] == "LPS" for event in before.latest_payload("2025-06-20")["events"])
    assert not any(event["event_type"] == "LPS" for event in after.latest_payload("2025-06-20")["events"])
    assert [entry for entry in before.entries if entry.entry_type != "lps_standard"] == [
        entry for entry in after.entries if entry.entry_type != "lps_standard"
    ]
    assert before.diagnostics.get("lps_negative_checks") is None
    assert after.diagnostics["lps_negative_checks"][0]["reasons"] == ["HIGH_VOLUME_DECLINE", "LARGE_WEAK_DECLINE"]
    frame["signal_limit_down"] = [False] * (len(frame) - 2) + [True, False]
    report = run_event_backtest_frames(
        [("000001.SZ", frame)], cfg,
        entry_start=date(2025, 6, 20), entry_end=date(2025, 6, 23),
    )
    assert report["lps_negative_checks"][0]["reasons"] == [
        "LIMIT_DOWN", "HIGH_VOLUME_DECLINE", "LARGE_WEAK_DECLINE",
    ]
    disabled_report = run_event_backtest_frames(
        [("000001.SZ", frame)], replace(cfg, lps_negative_filter_enabled=False),
        entry_start=date(2025, 6, 20), entry_end=date(2025, 6, 23),
    )
    assert "lps_negative_checks" not in disabled_report


def test_research_request_accepts_negative_filter_overrides() -> None:
    request = {"start_date": "2025-01-01", "end_date": "2025-02-01", "v2_config": {
        "lps_negative_filter_enabled": False,
        "lps_negative_extreme_decline_atr_min": 3.0,
    }}
    normalized = WyckoffV2ResearchService._canonical_request(request)
    assert normalized["v2_config"]["lps_negative_filter_enabled"] is False
    assert normalized["v2_config"]["lps_negative_extreme_decline_atr_min"] == 3.0
    with pytest.raises(ValueError):
        WyckoffV2ResearchService._canonical_request({**request, "v2_config": {"lps_negative_close_position_max": float("nan")}})
