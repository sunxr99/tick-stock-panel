"""Research defaults for the independent Wyckoff v2 engine.

These values are deliberately separate from ``FunnelConfig``: v2 is a
diagnostic/event engine and must not silently change the legacy funnel's
selection thresholds.  They are starting research parameters, not classic
Wyckoff constants and should be calibrated with the replay report.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Literal


@dataclass(frozen=True)
class WyckoffV2Config:
    range_lookback: int = 90
    range_min_bars: int = 40
    range_detection_mode: Literal["fixed", "adaptive"] = "fixed"
    adaptive_range_windows: tuple[int, ...] = (20, 30, 45, 60, 90)
    adaptive_min_quality: float = 0.60
    adaptive_quality_margin: float = 0.10
    adaptive_min_independent_tests: int = 2
    adaptive_touch_gap_bars: int = 3
    adaptive_inside_ratio_min: float = 0.75
    adaptive_drift_width_ratio_max: float = 0.50
    adaptive_slope_width_ratio_max: float = 0.50
    adaptive_range_width_atr_min: float = 2.0
    adaptive_range_width_atr_max: float = 16.0
    adaptive_range_width_pct_ceiling: float = 45.0
    adaptive_quantile_quality_penalty: float = 0.10
    atr_window: int = 20
    swing_window: int = 3
    range_width_atr_min: float = 4.0
    range_width_atr_max: float = 12.0
    range_width_pct_ceiling: float = 45.0
    range_max_drift_pct: float = 18.0
    range_min_tests: int = 2
    tolerance_atr_factor: float = 0.5
    tolerance_pct_floor: float = 0.015

    spring_penetration_atr_max: float = 1.5
    spring_min_clv: float = 0.60
    spring_high_effort_ratio: float = 1.30
    spring_low_supply_ratio: float = 0.80
    spring_test_max_bars: int = 10
    spring_test_normal_volume_window: int = 20
    spring_test_normal_volume_ratio: float = 0.80
    spring_test_volume_to_spring_max: float = 0.60
    spring_test_high_effort_volume_to_normal_max: float = 1.20
    spring_test_close_below_support_atr: float = 0.50
    spring_test_max_distance_atr: float = 1.0
    spring_test_spread_ratio_max: float = 0.80
    spring_test_range_atr_max: float = 1.0
    # Retained for old serialized research configs; CLV is diagnostic only.
    spring_test_min_clv: float = 0.55
    spring_test_negative_filter_enabled: bool = True
    spring_test_negative_volume_decline_atr_min: float = 1.0
    spring_test_negative_close_position_max: float = 0.30
    spring_test_negative_relative_volume_min: float = 1.50
    spring_test_negative_large_decline_atr_min: float = 1.50
    spring_test_negative_extreme_decline_atr_min: float = 2.50

    sos_breakout_atr_min: float = 0.30
    sos_spread_atr_min: float = 1.20
    sos_min_clv: float = 0.70
    sos_volume_lookback: int = 120
    sos_volume_percentile_min: float = 0.80
    sos_follow_through_max_bars: int = 5

    lps_max_bars_after_sos: int = 20
    lps_pullback_distance_atr: float = 1.0
    lps_close_below_creek_atr: float = 0.5
    lps_pullback_depth_atr_max: float = 2.0
    lps_volume_to_sos_max: float = 0.65
    lps_normal_volume_window: int = 20
    lps_volume_to_normal_max: float = 0.90
    lps_turning_lookback: int = 3
    lps_negative_filter_enabled: bool = True
    lps_negative_volume_decline_atr_min: float = 1.0
    lps_negative_close_position_max: float = 0.30
    lps_negative_relative_volume_min: float = 1.50
    lps_negative_large_decline_atr_min: float = 1.50
    lps_negative_extreme_decline_atr_min: float = 2.50

    # P1 research variants.  These are intentionally not selection rules: the
    # replay emits each eligible variant independently for A/B comparison.
    demand_confirm_atr_buffer: float = 0.20
    demand_confirm_min_clv: float = 0.65
    demand_confirm_volume_window: int = 20
    demand_confirm_swing_window: int = 3

    sos_held_retention_thresholds: tuple[float, ...] = (0.20, 0.30, 0.40, 0.50)
    lps_shallow_retracement_min: float = 0.20
    lps_shallow_retracement_max: float = 0.50
    lps_shallow_min_impulse_atr: float = 1.0
    lps_shallow_volume_to_sos_max: float = 0.65
    lps_shallow_volume_to_normal_max: float = 0.90

    # Point-in-time market-context labels for research stratification only.
    market_regime_return_window: int = 60
    market_regime_bull_return_pct: float = 10.0
    market_regime_bear_return_pct: float = -10.0

    evr_volume_lookback: int = 20
    evr_effort_min: float = 1.8
    evr_result_atr_max: float = 0.5
    evr_near_boundary_atr: float = 1.0
    evr_bullish_min_clv: float = 0.60
    evr_bearish_max_clv: float = 0.40

    def __post_init__(self) -> None:
        if type(self.spring_test_negative_filter_enabled) is not bool:
            raise ValueError("spring_test_negative_filter_enabled must be a boolean")
        if type(self.spring_test_normal_volume_window) is not int or self.spring_test_normal_volume_window < 1:
            raise ValueError("spring_test_normal_volume_window must be a positive integer")
        for name in (
            "spring_test_normal_volume_ratio", "spring_test_volume_to_spring_max",
            "spring_test_high_effort_volume_to_normal_max", "spring_test_range_atr_max",
            "spring_test_negative_volume_decline_atr_min", "spring_test_negative_relative_volume_min",
            "spring_test_negative_large_decline_atr_min", "spring_test_negative_extreme_decline_atr_min",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        value = self.spring_test_close_below_support_atr
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
            raise ValueError("spring_test_close_below_support_atr must be a nonnegative finite number")
        value = self.spring_test_negative_close_position_max
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or not 0 <= value <= 1:
            raise ValueError("spring_test_negative_close_position_max must be in [0, 1]")
        if type(self.lps_negative_filter_enabled) is not bool:
            raise ValueError("lps_negative_filter_enabled must be a boolean")
        if isinstance(self.lps_negative_close_position_max, bool) or not isinstance(self.lps_negative_close_position_max, (int, float)) or not isfinite(self.lps_negative_close_position_max) or not 0 <= self.lps_negative_close_position_max <= 1:
            raise ValueError("lps_negative_close_position_max must be in [0, 1]")
        for name in (
            "lps_negative_volume_decline_atr_min", "lps_negative_relative_volume_min",
            "lps_negative_large_decline_atr_min", "lps_negative_extreme_decline_atr_min",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        if self.range_detection_mode not in {"fixed", "adaptive"}:
            raise ValueError("range_detection_mode must be fixed or adaptive")
        windows = self.adaptive_range_windows
        if not windows or any(type(window) is not int or window < 3 for window in windows) or tuple(sorted(set(windows))) != windows:
            raise ValueError("adaptive_range_windows must contain unique ascending trading-day counts >= 3")
        for name in ("adaptive_min_quality", "adaptive_quality_margin", "adaptive_inside_ratio_min", "adaptive_quantile_quality_penalty"):
            value = getattr(self, name)
            if not 0 <= value <= 1:
                raise ValueError(f"{name} must be in [0, 1]")
        if self.adaptive_min_independent_tests < 1 or self.adaptive_touch_gap_bars < 1:
            raise ValueError("adaptive test counts and touch gap must be positive")
        if self.adaptive_drift_width_ratio_max <= 0 or self.adaptive_slope_width_ratio_max <= 0:
            raise ValueError("adaptive drift and slope limits must be positive")
        if not 0 < self.adaptive_range_width_atr_min < self.adaptive_range_width_atr_max or self.adaptive_range_width_pct_ceiling <= 0:
            raise ValueError("adaptive range width limits are invalid")
