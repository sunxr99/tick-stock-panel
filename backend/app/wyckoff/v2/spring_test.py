"""Supply evidence for a Test before Spring confirmation; no state transitions."""

from __future__ import annotations

import math

import pandas as pd

from app.wyckoff.v2.config import WyckoffV2Config
from app.wyckoff.v2.features import clv
from app.wyckoff.v2.lps_rejection import evaluate_negative_evidence
from app.wyckoff.v2.models import TradingRangeSnapshot


def evaluate_spring_test(
    frame: pd.DataFrame, index: int, *, spring_index: int,
    trading_range: TradingRangeSnapshot, previous_atr: float,
    cfg: WyckoffV2Config,
) -> dict[str, object]:
    """All references are frozen at Spring detection or known by this bar."""
    today, spring = frame.iloc[index], frame.iloc[spring_index]
    low, high, close, volume = (float(today[name]) for name in ("low", "high", "close", "volume"))
    spring_low, spring_high, spring_volume = (float(spring[name]) for name in ("low", "high", "volume"))
    evidence = evaluate_negative_evidence(frame, index, previous_atr, cfg, context="spring_test")
    rvol20 = evidence["relative_volume"]
    rvol_spring = volume / spring_volume if spring_volume > 0 else None
    previous_close = float(frame["close"].iloc[index - 1])
    tr = max(high - low, abs(high - previous_close), abs(low - previous_close))
    spring_previous_close = float(frame["close"].iloc[spring_index - 1])
    spring_tr = max(spring_high - spring_low, abs(spring_high - spring_previous_close), abs(spring_low - spring_previous_close))
    range_atr = tr / previous_atr if math.isfinite(previous_atr) and previous_atr > 0 else None
    reference_atr = trading_range.atr
    distance = abs(low - trading_range.support) / reference_atr
    negative_reasons = evidence["reasons"] if cfg.spring_test_negative_filter_enabled else []
    checks = {
        "spring_low_valid": low > spring_low,
        "support_valid": close >= trading_range.support - cfg.spring_test_close_below_support_atr * reference_atr,
        "volume_contraction": rvol20 is not None and (
            rvol20 <= cfg.spring_test_normal_volume_ratio
            or (rvol_spring is not None and rvol_spring <= cfg.spring_test_volume_to_spring_max
                and rvol20 <= cfg.spring_test_high_effort_volume_to_normal_max)
        ),
        # Keep the existing relative Spring spread gate, and account for gaps.
        "spring_spread_valid": high - low <= (spring_high - spring_low) * cfg.spring_test_spread_ratio_max,
        "spread_valid": range_atr is not None and range_atr <= cfg.spring_test_range_atr_max,
        "support_distance_valid": distance <= cfg.spring_test_max_distance_atr,
        "negative_valid": not negative_reasons,
    }
    return {
        "valid": all(checks.values()), "checks": checks,
        "rejection_reasons": [key for key, valid in checks.items() if not valid],
        "negative_reasons": negative_reasons, "negative_evidence": evidence,
        "rvol20": rvol20, "rvol_spring": rvol_spring,
        "reference_atr": reference_atr, "range_support": trading_range.support,
        "support_floor": trading_range.support - cfg.spring_test_close_below_support_atr * reference_atr,
        "clv": clv(float(today["open"]), high, low, close),
        "tr": tr, "range_atr": range_atr,
        "tr_to_spring": tr / spring_tr if spring_tr > 0 else None,
        "spread_to_spring": (high - low) / (spring_high - spring_low) if spring_high > spring_low else None,
        "distance_to_support_atr": distance,
    }
