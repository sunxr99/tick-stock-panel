"""ATR-adaptive trading-range discovery for the independent engine.

Range inputs are converted to NumPy once per symbol. The replay loop can then
evaluate many candidate dates without creating a DataFrame and rolling ATR
series for every bar.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

try:
    from numba import njit
except ImportError:
    def njit(*args, **kwargs):
        def decorator(func):
            return func

        return decorator

from app.wyckoff.v2.config import WyckoffV2Config
from app.wyckoff.v2.models import TradingRangeSnapshot


@dataclass(frozen=True)
class RangeInputs:
    dates: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    atr: np.ndarray
    swing_low_positions: np.ndarray
    swing_high_positions: np.ndarray


@dataclass(frozen=True)
class AdaptiveRangeCandidate:
    window: int
    window_start: str = ""
    window_end: str = ""
    support: float | None = None
    resistance: float | None = None
    creek: float | None = None
    atr: float | None = None
    tolerance: float | None = None
    width_atr: float | None = None
    width_pct: float | None = None
    support_tests: int = 0
    resistance_tests: int = 0
    inside_ratio: float = 0.0
    drift_width_ratio: float | None = None
    slope_width_ratio: float | None = None
    boundary_source: str = "unavailable"
    test_quality: float = 0.0
    width_quality: float = 0.0
    stability_quality: float = 0.0
    quality: float = 0.0
    rejection_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdaptiveRangeScan:
    selected: TradingRangeSnapshot | None
    candidates: tuple[AdaptiveRangeCandidate, ...]


@njit(cache=True, nogil=True)
def _independent_tests_kernel(
    values: np.ndarray, boundary: float, tolerance: float, gap: int, support_side: bool,
) -> int:
    count = 0
    last_touch = -gap
    left_zone = True
    for position in range(len(values)):
        value = values[position]
        if not np.isfinite(value):
            continue
        touching = abs(value - boundary) <= tolerance
        if touching and left_zone:
            if position - last_touch >= gap:
                count += 1
                last_touch = position
            left_zone = False
        elif not touching and (value > boundary + tolerance if support_side else value < boundary - tolerance):
            left_zone = True
    return count


def _independent_tests(values: np.ndarray, boundary: float, tolerance: float, gap: int, *, side: str) -> int:
    """A fresh test requires leaving the boundary zone before returning."""
    return _independent_tests_kernel(values, boundary, tolerance, gap, side == "support")


def select_adaptive_range(candidates: tuple[AdaptiveRangeCandidate, ...], cfg: WyckoffV2Config) -> AdaptiveRangeCandidate | None:
    qualified = [item for item in candidates if not item.rejection_reasons and item.quality >= cfg.adaptive_min_quality]
    if not qualified:
        return None
    best = max(item.quality for item in qualified)
    band = [item for item in qualified if item.quality >= best - cfg.adaptive_quality_margin - 1e-12]
    return min(band, key=lambda item: (item.window, -item.quality, item.window_start))


def scan_adaptive_ranges(inputs: RangeInputs, index: int, cfg: WyckoffV2Config) -> AdaptiveRangeScan:
    """Evaluate only completed bars before index; all candidates share prepared arrays."""
    candidates: list[AdaptiveRangeCandidate] = []
    for window in cfg.adaptive_range_windows:
        if index < window:
            candidates.append(AdaptiveRangeCandidate(window=window, rejection_reasons=("INSUFFICIENT_HISTORY",)))
            continue
        start = index - window
        high, low, close = inputs.high[start:index], inputs.low[start:index], inputs.close[start:index]
        if (not np.isfinite(high).all() or not np.isfinite(low).all() or not np.isfinite(close).all()
                or np.any(high < low) or np.any(close <= 0)):
            candidates.append(AdaptiveRangeCandidate(window=window, rejection_reasons=("INVALID_PRICE",)))
            continue
        atr = float(inputs.atr[index - 1])
        if not np.isfinite(atr) or atr <= 0:
            candidates.append(AdaptiveRangeCandidate(window=window, rejection_reasons=("INVALID_ATR",)))
            continue
        swing_width = max(int(cfg.swing_window), 1)
        low_positions = inputs.swing_low_positions[
            (inputs.swing_low_positions >= start + swing_width) & (inputs.swing_low_positions < index - swing_width)
        ]
        high_positions = inputs.swing_high_positions[
            (inputs.swing_high_positions >= start + swing_width) & (inputs.swing_high_positions < index - swing_width)
        ]
        support = float(np.median(inputs.low[low_positions][-5:])) if len(low_positions) >= 2 else float(np.quantile(low, 0.10))
        resistance = float(np.median(inputs.high[high_positions][-5:])) if len(high_positions) >= 2 else float(np.quantile(high, 0.90))
        boundary_source = "swing" if len(low_positions) >= 2 and len(high_positions) >= 2 else "mixed" if len(low_positions) >= 2 or len(high_positions) >= 2 else "quantile"
        if support <= 0 or resistance <= support:
            candidates.append(AdaptiveRangeCandidate(window=window, boundary_source=boundary_source, rejection_reasons=("INVALID_BOUNDARY",)))
            continue
        width = resistance - support
        width_atr = width / atr
        width_pct = width / support * 100.0
        tolerance = max(cfg.tolerance_atr_factor * atr, float(close[-1]) * cfg.tolerance_pct_floor)
        support_tests = _independent_tests(low, support, tolerance, cfg.adaptive_touch_gap_bars, side="support")
        resistance_tests = _independent_tests(high, resistance, tolerance, cfg.adaptive_touch_gap_bars, side="resistance")
        inside_ratio = float(np.mean((close >= support - tolerance) & (close <= resistance + tolerance)))
        drift_ratio = abs(float(close[-1] - close[0])) / width
        centered = np.arange(window, dtype=float) - (window - 1) / 2
        slope = float(np.dot(centered, close - close.mean()) / np.dot(centered, centered))
        slope_ratio = abs(slope) * (window - 1) / width
        reasons: list[str] = []
        if not cfg.adaptive_range_width_atr_min <= width_atr <= cfg.adaptive_range_width_atr_max:
            reasons.append("WIDTH_ATR")
        if width_pct > cfg.adaptive_range_width_pct_ceiling:
            reasons.append("WIDTH_PCT")
        if support_tests < cfg.adaptive_min_independent_tests or resistance_tests < cfg.adaptive_min_independent_tests:
            reasons.append("INSUFFICIENT_TESTS")
        if inside_ratio < cfg.adaptive_inside_ratio_min:
            reasons.append("INSIDE_RATIO")
        if drift_ratio > cfg.adaptive_drift_width_ratio_max:
            reasons.append("DRIFT")
        if slope_ratio > cfg.adaptive_slope_width_ratio_max:
            reasons.append("SLOPE")
        test_quality = min((support_tests + resistance_tests) / (3 * cfg.adaptive_min_independent_tests), 1.0)
        target_width = (cfg.adaptive_range_width_atr_min + cfg.adaptive_range_width_atr_max) / 2
        width_quality = max(0.0, 1.0 - abs(width_atr - target_width) / (target_width - cfg.adaptive_range_width_atr_min))
        stability_quality = max(0.0, 1.0 - max(
            drift_ratio / cfg.adaptive_drift_width_ratio_max,
            slope_ratio / cfg.adaptive_slope_width_ratio_max,
        ))
        quality = max(0.0, min(1.0, 0.30 * test_quality + 0.30 * inside_ratio + 0.20 * width_quality + 0.20 * stability_quality
                                - (cfg.adaptive_quantile_quality_penalty if boundary_source != "swing" else 0.0)))
        if quality < cfg.adaptive_min_quality:
            reasons.append("LOW_QUALITY")
        candidates.append(AdaptiveRangeCandidate(
            window=window,
            window_start=str(pd.Timestamp(inputs.dates[start]).date()),
            window_end=str(pd.Timestamp(inputs.dates[index - 1]).date()),
            support=support, resistance=resistance, creek=resistance, atr=atr, tolerance=tolerance,
            width_atr=width_atr, width_pct=width_pct,
            support_tests=support_tests, resistance_tests=resistance_tests,
            inside_ratio=inside_ratio, drift_width_ratio=drift_ratio, slope_width_ratio=slope_ratio,
            boundary_source=boundary_source, test_quality=test_quality, width_quality=width_quality,
            stability_quality=stability_quality, quality=quality, rejection_reasons=tuple(reasons),
        ))
    chosen = select_adaptive_range(tuple(candidates), cfg)
    if chosen is None:
        return AdaptiveRangeScan(None, tuple(candidates))
    assert chosen.support is not None and chosen.resistance is not None and chosen.atr is not None
    assert chosen.tolerance is not None and chosen.width_atr is not None and chosen.width_pct is not None
    return AdaptiveRangeScan(TradingRangeSnapshot(
        range_id="", support=chosen.support, resistance=chosen.resistance, creek=chosen.resistance,
        window_start=chosen.window_start, window_end=chosen.window_end, established_at=chosen.window_end,
        atr=chosen.atr, width_atr=chosen.width_atr, width_pct=chosen.width_pct, tolerance=chosen.tolerance,
        support_tests=chosen.support_tests, resistance_tests=chosen.resistance_tests, quality=chosen.quality,
        age_bars=chosen.window,
        drift_pct=abs(float(inputs.close[index - 1] / inputs.close[index - chosen.window]) - 1.0) * 100.0,
        support_stability=min(chosen.support_tests / 6.0, 1.0),
        resistance_stability=min(chosen.resistance_tests / 6.0, 1.0),
        selected_window=chosen.window, boundary_source=chosen.boundary_source,
        inside_ratio=chosen.inside_ratio, drift_width_ratio=chosen.drift_width_ratio,
        slope_width_ratio=chosen.slope_width_ratio,
    ), tuple(candidates))


def _swing_positions(values: np.ndarray, *, kind: str, window: int) -> np.ndarray:
    width = max(int(window), 1)
    positions: list[int] = []
    for position in range(width, len(values) - width):
        value = values[position]
        around = values[position - width : position + width + 1]
        if np.isnan(value) or np.isnan(around).all():
            continue
        boundary = np.nanmin(around) if kind == "low" else np.nanmax(around)
        if value == boundary:
            positions.append(position)
    return np.asarray(positions, dtype=int)


def prepare_range_inputs(frame: pd.DataFrame, cfg: WyckoffV2Config) -> RangeInputs:
    high = frame["high"].to_numpy(dtype=float, copy=False)
    low = frame["low"].to_numpy(dtype=float, copy=False)
    close = frame["close"].to_numpy(dtype=float, copy=False)
    previous_close = np.concatenate(([np.nan], close[:-1]))
    true_range = np.maximum.reduce((high - low, np.abs(high - previous_close), np.abs(low - previous_close)))
    atr = pd.Series(true_range).rolling(max(int(cfg.atr_window), 1), min_periods=1).mean().to_numpy(dtype=float)
    return RangeInputs(
        dates=frame["date"].to_numpy(copy=False),
        high=high,
        low=low,
        close=close,
        atr=atr,
        swing_low_positions=_swing_positions(low, kind="low", window=cfg.swing_window),
        swing_high_positions=_swing_positions(high, kind="high", window=cfg.swing_window),
    )


def identify_range_before(inputs: RangeInputs, index: int, cfg: WyckoffV2Config) -> TradingRangeSnapshot | None:
    """Build a range from bars strictly before *index*; the event bar is excluded."""
    start = max(0, index - cfg.range_lookback)
    if index - start < cfg.range_min_bars:
        return None
    high = inputs.high[start:index]
    low = inputs.low[start:index]
    close = inputs.close[start:index]
    width = max(int(cfg.swing_window), 1)
    low_positions = inputs.swing_low_positions[
        (inputs.swing_low_positions >= start + width) & (inputs.swing_low_positions < index - width)
    ]
    high_positions = inputs.swing_high_positions[
        (inputs.swing_high_positions >= start + width) & (inputs.swing_high_positions < index - width)
    ]
    lows = inputs.low[low_positions]
    highs = inputs.high[high_positions]
    support = float(np.median(lows[-5:])) if len(lows) >= 2 else float(np.nanquantile(low, 0.10))
    resistance = float(np.median(highs[-5:])) if len(highs) >= 2 else float(np.nanquantile(high, 0.90))
    if support <= 0 or resistance <= support:
        return None
    atr = float(inputs.atr[index - 1])
    if not np.isfinite(atr) or atr <= 0:
        return None
    range_width = resistance - support
    width_atr = range_width / atr
    width_pct = range_width / support * 100.0
    drift = abs(float(close[-1]) / float(close[0]) - 1.0) * 100.0 if float(close[0]) > 0 else float("inf")
    tolerance = max(cfg.tolerance_atr_factor * atr, float(close[-1]) * cfg.tolerance_pct_floor)
    support_tests = int(np.sum(np.abs(low - support) <= tolerance))
    resistance_tests = int(np.sum(np.abs(high - resistance) <= tolerance))
    if not (
        cfg.range_width_atr_min <= width_atr <= cfg.range_width_atr_max
        and width_pct <= cfg.range_width_pct_ceiling
        and drift <= cfg.range_max_drift_pct
        and support_tests >= cfg.range_min_tests
        and resistance_tests >= cfg.range_min_tests
    ):
        return None
    test_quality = min((support_tests + resistance_tests) / 6.0, 1.0)
    width_quality = 1.0 - abs(width_atr - 8.0) / 8.0
    drift_quality = 1.0 - drift / cfg.range_max_drift_pct
    return TradingRangeSnapshot(
        range_id="",
        support=support,
        resistance=resistance,
        creek=resistance,
        window_start=str(pd.Timestamp(inputs.dates[start]).date()),
        window_end=str(pd.Timestamp(inputs.dates[index - 1]).date()),
        established_at=str(pd.Timestamp(inputs.dates[index - 1]).date()),
        atr=atr,
        width_atr=width_atr,
        width_pct=width_pct,
        tolerance=tolerance,
        support_tests=support_tests,
        resistance_tests=resistance_tests,
        quality=max(0.0, min(1.0, 0.45 * test_quality + 0.35 * width_quality + 0.20 * drift_quality)),
        age_bars=len(close),
        drift_pct=drift,
        # A stable boundary has more tests and a smaller dispersion around it.
        # This is a descriptive feature only, never a range admission gate.
        support_stability=max(0.0, min(1.0, support_tests / 6.0)),
        resistance_stability=max(0.0, min(1.0, resistance_tests / 6.0)),
    )
