"""Shared point-in-time negative evidence for supply tests."""

from __future__ import annotations

import math
from statistics import median
from typing import Literal

import numpy as np
import pandas as pd

from app.wyckoff.v2.config import WyckoffV2Config


def _finite(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def evaluate_lps_rejection(
    frame: pd.DataFrame, index: int, previous_atr: float,
    cfg: WyckoffV2Config,
) -> dict[str, object]:
    """Return point-in-time weak-price evidence for an LPS candidate."""
    return evaluate_negative_evidence(frame, index, previous_atr, cfg, context="lps")


def evaluate_negative_evidence(
    frame: pd.DataFrame, index: int, previous_atr: float,
    cfg: WyckoffV2Config, *, context: Literal["lps", "spring_test"],
) -> dict[str, object]:
    """Use the same evidence formulas with independent per-context thresholds."""
    if context not in {"lps", "spring_test"}:
        raise ValueError("unknown supply-test context")
    prefix = f"{context}_negative_"
    today = frame.iloc[index]
    previous = frame.iloc[index - 1] if index > 0 else None
    previous_close = _finite(previous["close"]) if previous is not None else None
    close = _finite(today["close"])
    atr = _finite(previous_atr)
    down_atr = (
        (previous_close - close) / atr
        if previous_close is not None and close is not None and atr is not None and atr > 0
        else None
    )

    high, low = _finite(today["high"]), _finite(today["low"])
    close_position = (
        max(0.0, min(1.0, (close - low) / (high - low)))
        if close is not None and high is not None and low is not None and high > low
        else None
    )

    volume = _finite(today["volume"])
    volume_window = max(int(getattr(cfg, f"{context}_normal_volume_window")), 1)
    previous_volumes = []
    for raw in frame["volume"].iloc[:index].iloc[::-1]:
        value = _finite(raw)
        if value is not None and value > 0:
            previous_volumes.append(value)
            if len(previous_volumes) == volume_window:
                break
    baseline = median(previous_volumes) if len(previous_volumes) == volume_window else None
    relative_volume = volume / baseline if volume is not None and volume > 0 and baseline is not None and baseline > 0 else None

    # The enriched signal is calculated from raw_close and the date-specific
    # price limit upstream. Never infer limits from a fixed percentage here.
    has_limit = today.get("has_price_limit")
    if isinstance(has_limit, (bool, np.bool_)) and not has_limit:
        is_limit_down = False
    else:
        raw_close = _finite(today.get("raw_close"))
        limit_down = _finite(today.get("limit_down"))
        limit_value = today.get("signal_limit_down")
        if limit_down is not None and limit_down >= 10000:
            is_limit_down = False  # Source sentinel for an unrestricted trading day.
        elif raw_close is not None and limit_down is not None and limit_down > 0:
            is_limit_down = raw_close <= limit_down + 0.005
        elif isinstance(limit_value, (bool, np.bool_)):
            is_limit_down = bool(limit_value)
        else:
            is_limit_down = None

    missing = [name for name, value in (
        ("down_atr", down_atr), ("close_position", close_position),
        ("relative_volume", relative_volume), ("is_limit_down", is_limit_down),
    ) if value is None]
    reasons = []
    if is_limit_down:
        reasons.append("LIMIT_DOWN")
    if down_atr is not None and close_position is not None:
        if down_atr >= getattr(cfg, prefix + "volume_decline_atr_min") and close_position <= getattr(cfg, prefix + "close_position_max") and relative_volume is not None and relative_volume >= getattr(cfg, prefix + "relative_volume_min"):
            reasons.append("HIGH_VOLUME_DECLINE")
        if down_atr >= getattr(cfg, prefix + "large_decline_atr_min") and close_position <= getattr(cfg, prefix + "close_position_max"):
            reasons.append("LARGE_WEAK_DECLINE")
    if down_atr is not None and down_atr >= getattr(cfg, prefix + "extreme_decline_atr_min"):
        reasons.append("EXTREME_DECLINE")
    return {
        "down_atr": down_atr,
        "close_position": close_position,
        "relative_volume": relative_volume,
        "is_limit_down": is_limit_down,
        "missing_metrics": missing,
        "reasons": reasons,
    }
