import json
from datetime import date, datetime, time, timedelta

import polars as pl
import pytest

from app.backtest.engine import MatcherConfig
from scripts.run_wyckoff_vp_multiday_validation import raw_day, replay_horizon, summarize


def _inputs():
    calendar = [date(2026, 7, 6)+timedelta(days=i) for i in range(35)
                if (date(2026, 7, 6)+timedelta(days=i)).weekday() < 5]
    base = {"symbol": "000001.SZ", "signal_date": date(2026, 7, 3), "entry_date": calendar[0],
            "exit_date": calendar[1], "arm": "POC", "data_valid": True, "filled": True,
            "entry_price_raw": 10., "cash_mark_return": -.05, "status": "CLOSED"}
    daily = {(base["symbol"], d): {"symbol": base["symbol"], "date": d, "open": 10., "high": 10.2,
                                    "low": 9.8, "close": 10., "raw_close": 10., "volume": 100.}
             for d in calendar}
    matcher = MatcherConfig(commission_pct=.0002, stamp_tax_pct=.0005, slippage_bps=5)
    return base, calendar, daily, matcher


def _change(daily, day, **values):
    daily[("000001.SZ", day)].update(values)


def test_entry_day_counts_as_one_but_cannot_exit_and_deadlines_are_market_sessions():
    b, c, d, m = _inputs()
    _change(d, c[0], high=20., low=1.)
    for n in (10, 20):
        r = replay_horizon(b, c, d, {}, n, m)
        assert r["status"] == "EXPIRY_CLOSE"
        assert r["exit_date"] == c[n-1] and r["holding_days"] == n
        assert r["net_return"] == pytest.approx(10*.9988/(10*1.0002)-1)


def test_first_stop_or_profit_prevents_later_outcomes_and_is_equal_between_horizons():
    b, c, d, m = _inputs()
    _change(d, c[2], low=9.6)
    _change(d, c[3], high=11.)
    for n in (10, 20):
        r = replay_horizon(b, c, d, {}, n, m)
        assert r["status"] == "STOP_LOSS" and r["exit_execution_raw"] == 9.7
        assert r["holding_days"] == 3 and r["exit_date"] == c[2]


def test_daily_ambiguous_range_is_stop_first_but_valid_minutes_can_resolve_profit_first():
    b, c, d, m = _inputs()
    _change(d, c[1], high=11., low=9.5)
    conservative = replay_horizon(b, c, d, {}, 10, m)
    assert conservative["stop_loss_hit"] and conservative["daily_conflicts_stop_first"] == 1
    minute = [{"datetime": datetime.combine(c[1], time(9, 31)), "open": 10., "high": 10.6,
               "low": 9.9, "volume": 100.},
              {"datetime": datetime.combine(c[1], time(9, 32)), "open": 10., "high": 10.1,
               "low": 9.5, "volume": 100.}]
    exact = replay_horizon(b, c, d, {(b["symbol"], c[1]): minute}, 10, m)
    assert exact["take_profit_hit"] and exact["exit_execution_raw"] == 10.5
    assert exact["exit_resolution"] == "MINUTE_1M" and exact["exit_time"].minute == 31


def test_opening_gaps_are_not_filled_at_stop_and_known_profit_open_precedes_later_stop():
    b, c, d, m = _inputs()
    _change(d, c[1], open=9.2, high=9.3, low=9.1, close=9.2, raw_close=9.2)
    r = replay_horizon(b, c, d, {}, 10, m)
    assert r["exit_execution_raw"] == 9.2 and r["gross_return"] == pytest.approx(-.08)
    _change(d, c[1], open=10.8, high=11., low=9.1, close=10., raw_close=10.)
    r = replay_horizon(b, c, d, {}, 10, m)
    assert r["take_profit_hit"] and r["exit_execution_raw"] == 10.8


def test_pending_locked_stop_survives_next_session_rebound():
    b, c, d, m = _inputs()
    _change(d, c[1], open=9., high=9., low=9., close=9., raw_close=9.)
    r = replay_horizon(b, c, d, {}, 10, m)
    assert r["stop_loss_hit"] and not r["take_profit_hit"]
    assert r["exit_date"] == c[2] and r["exit_mode"] == "pending_stop_open"


def test_expiry_at_locked_limit_keeps_unsold_mark_without_sell_cost():
    b, c, d, m = _inputs()
    _change(d, c[1], open=9., high=9., low=9., close=9., raw_close=9.)
    r = replay_horizon(b, c, d, {}, 2, m)
    assert r["status"] == "EXPIRY_BLOCKED" and r["outcome_observed"]
    assert not r["closed"] and r["net_return"] is None
    assert r["mark_only_return"] == pytest.approx(9/(10*1.0002)-1)


def test_data_end_missing_daily_and_action_censor_in_sequence_not_retrospectively():
    b, c, d, m = _inputs()
    end = replay_horizon(b, c[:5], d, {}, 20, m)
    assert end["status"] == "CENSORED_DATA_END" and end["cash_mark_return"] is None
    assert end["censored_mark_return"] is not None
    del d[(b["symbol"], c[2])]
    missing = replay_horizon(b, c, d, {}, 10, m)
    assert missing["status"] == "CENSORED_MISSING_DAILY"
    b, c, d, m = _inputs()
    _change(d, c[2], raw_close=11.)
    action = replay_horizon(b, c, d, {}, 10, m)
    assert action["status"] == "CENSORED_ADJUSTMENT_CHANGE"
    _change(d, c[1], low=9.5)
    exited = replay_horizon(b, c, d, {}, 10, m)
    assert exited["stop_loss_hit"] and exited["outcome_observed"]


def test_unknown_entry_not_cash_but_unfilled_valid_order_is_cash():
    b, c, d, m = _inputs()
    unknown = replay_horizon({**b, "data_valid": False, "filled": False}, c, d, {}, 10, m)
    assert unknown["cash_mark_return"] is None
    cash = replay_horizon({**b, "filled": False, "status": "NO_TOUCH"}, c, d, {}, 10, m)
    assert cash["cash_mark_return"] == 0 and cash["outcome_observed"]


def test_summary_compares_common_known_and_mature_cohorts_and_serializes():
    b, c, d, m = _inputs()
    rows = [replay_horizon({**b, "arm": arm}, c, d, {}, n, m)
            for arm in ("POC", "VAH", "VAL") for n in (10, 20)]
    report = summarize(pl.DataFrame(rows, infer_schema_length=None))
    json.dumps(report, allow_nan=False)
    assert report["groups"]["POC"]["20"]["common_observed"]["known_entered_outcomes"] == 1


def test_invalid_daily_prices_are_not_silently_used():
    b, c, d, _matcher = _inputs()
    row = d[(b["symbol"], c[1])]
    with pytest.raises(ValueError):
        raw_day({**row, "high": float("nan")})
