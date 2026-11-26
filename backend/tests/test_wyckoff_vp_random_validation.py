from datetime import date, timedelta

import polars as pl
import pytest

from scripts.run_wyckoff_vp_random_validation import (
    metric,
    paired_comparison,
    route_frame,
    select_dates,
)


def test_sampling_is_independent_of_outcomes():
    dates = [date(2026, 1, 1) + timedelta(days=i) for i in range(20)]
    frame = pl.DataFrame({"signal_date": dates, "return_5d": list(range(20))})
    chosen = select_dates(frame, count=10, seed=20261122)
    changed = frame.reverse().with_columns(pl.lit(-999).alias("return_5d"))
    assert select_dates(changed, count=10, seed=20261122) == chosen
    with pytest.raises(ValueError):
        select_dates(frame, count=21, seed=1)


def test_routing_requires_two_full_minute_profiles_and_preserves_downside_risk():
    row = {f"{prefix}_{field}": value for prefix in ("vp20", "vp60") for field, value in {
        "quality": "FULL", "data_granularity": "MINUTE_1M", "fallback_used": False,
        "extension": "VP_NORMAL", "position": "WITHIN_VALUE",
    }.items()}
    rows = [row, {**row, "vp60_quality": "PARTIAL"}, {**row, "vp20_position": "BELOW_VAL"}]
    result = route_frame(pl.DataFrame(rows))
    assert result["vp_risk_bucket"].to_list() == ["LOW", "UNKNOWN", "HIGH"]


def test_metrics_do_not_zero_fill_missing_returns_and_equal_weight_dates():
    frame = pl.DataFrame({"signal_date": [date(2026, 1, 1)] * 2 + [date(2026, 1, 2)] * 2,
                          "return_5d": [0.1, 0.1, -0.2, None]})
    result = metric(frame, "return_5d")
    assert result["count"] == 3
    assert result["day_equal_mean"] == pytest.approx(-0.05)
    assert result["mean"] == pytest.approx(0)


def test_missing_selected_outcome_is_not_cash_but_empty_selection_is():
    frame = pl.DataFrame({
        "signal_date": [date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 2)],
        "vp_risk_bucket": ["HIGH", "LOW", "HIGH"],
        "_exit_date_5d": [date(2026, 1, 8)] * 3,
        "return_5d": [0.1, None, 0.2],
    })
    report = paired_comparison(frame, 5)
    assert report["by_date"][0]["retained_return_or_cash"] == 0
    assert report["by_date"][1]["retained_return_or_cash"] is None
    assert report["paired_dates"] == 1
