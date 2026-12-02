"""Descriptive multi-window evidence; never used by range or event admission."""

from __future__ import annotations

from dataclasses import asdict
from math import isfinite

from app.wyckoff.v2.range_engine import AdaptiveRangeScan


def distance_band(distance: float) -> str:
    if distance <= 0.5:
        return "within_0_5_atr"
    if distance <= 1.0:
        return "within_1_atr"
    if distance <= 2.0:
        return "within_2_atr"
    return "above_2_atr"


def multi_range_diagnostics(
    scan: AdaptiveRangeScan, *, as_of: str, close: float, low: float,
) -> dict:
    """Compare existing qualified candidates with their common pre-event ATR.

    Price relationships use the event bar, but boundaries and the ATR are from
    strictly earlier bars. No candidate runs a second event detector.
    """
    primary = scan.selected
    if primary is None or not isfinite(primary.atr) or primary.atr <= 0:
        return {}
    reference_atr = primary.atr
    ranges = []
    for candidate in scan.candidates:
        if candidate.rejection_reasons or candidate.support is None or candidate.creek is None:
            continue
        creek_distance = abs(candidate.creek - primary.creek) / reference_atr
        support_distance = abs(candidate.support - primary.support) / reference_atr
        payload = asdict(candidate)
        del payload["rejection_reasons"]
        ranges.append({
            **payload,
            "is_primary": candidate.window == primary.selected_window,
            "creek_distance_atr": creek_distance,
            "support_distance_atr": support_distance,
            "creek_distance_band": distance_band(creek_distance),
            "support_distance_band": distance_band(support_distance),
        })
    if not ranges:
        return {}
    longer_above = [item for item in ranges
                    if item["window"] > primary.selected_window and item["creek"] > primary.creek]
    overhead = [item for item in longer_above if item["creek"] > close]
    nearest = min(overhead, key=lambda item: (item["creek"], item["window"]), default=None)
    breached = [item for item in ranges if low < item["support"]]
    reclaimed = [item for item in breached if close > item["support"]]
    unreclaimed = [item for item in breached if close <= item["support"]]
    below = [item for item in ranges if item["support"] < close]
    nearest_support = max(below, key=lambda item: (item["support"], -item["window"]), default=None)
    if unreclaimed:
        spring_context = "partially_reclaimed" if reclaimed else "no_reclaimed_support"
    elif len(reclaimed) > 1:
        spring_context = "multiple_reclaimed"
    elif reclaimed and reclaimed[0]["is_primary"]:
        spring_context = "primary_only_reclaimed"
    elif reclaimed:
        spring_context = "other_support_reclaimed"
    else:
        spring_context = "no_reclaimed_support"
    # Lists contain window IDs referring to `ranges`, rather than copied rows.
    return {
        "as_of": as_of, "reference_atr": reference_atr,
        "reference_atr_date": primary.window_end,
        "primary_window": primary.selected_window, "ranges": ranges,
        "close": close, "low": low,
        "sos": {
            "longer_above_primary_windows": [item["window"] for item in longer_above],
            "crossed_windows": [item["window"] for item in ranges if close > item["creek"]],
            "unbroken_windows": [item["window"] for item in ranges if close <= item["creek"]],
            "overhead_windows": [item["window"] for item in overhead],
            "nearest_overhead_window": nearest["window"] if nearest else None,
            "overhead_distance_atr": (nearest["creek"] - close) / reference_atr if nearest else None,
            "overhead_distance_pct": (nearest["creek"] / close - 1) * 100 if nearest and close > 0 else None,
        },
        "spring": {
            "context": spring_context,
            "longer_support_windows": [item["window"] for item in ranges if item["window"] > primary.selected_window],
            "breached_windows": [item["window"] for item in breached],
            "reclaimed_windows": [item["window"] for item in reclaimed],
            "unreclaimed_windows": [item["window"] for item in unreclaimed],
            "nearest_support_window": nearest_support["window"] if nearest_support else None,
            "support_distance_atr": (close - nearest_support["support"]) / reference_atr if nearest_support else None,
            "support_distance_pct": (1 - nearest_support["support"] / close) * 100 if nearest_support and close > 0 else None,
        },
    }


def record_range_scan(statistics: dict, scan: AdaptiveRangeScan) -> None:
    """Bounded counters over evaluated trading days, excluding the primary pair."""
    primary = scan.selected
    if primary is None:
        return
    windows = statistics.setdefault("primary_windows", {})
    key = str(primary.selected_window)
    windows[key] = windows.get(key, 0) + 1
    for candidate in scan.candidates:
        if candidate.rejection_reasons or candidate.window == primary.selected_window:
            continue
        for boundary in ("creek", "support"):
            value = getattr(candidate, boundary)
            if value is None:
                continue
            band = distance_band(abs(value - getattr(primary, boundary)) / primary.atr)
            counts = statistics.setdefault(f"{boundary}_distance_bands", {})
            counts[band] = counts.get(band, 0) + 1
