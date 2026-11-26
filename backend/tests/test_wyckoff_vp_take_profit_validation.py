import json
from datetime import date, datetime

import polars as pl
import pytest

from app.backtest.engine import MatcherConfig
from scripts.run_wyckoff_vp_take_profit_validation import (
    RULES,
    replay_exit,
    sell_fill,
    summarize,
    tick_ceil,
)


def _base(**kwargs):
    return {"symbol": "000001.SZ", "signal_date": date(2026, 7, 6), "entry_date": date(2026, 7, 7),
            "exit_date": date(2026, 7, 8), "arm": "POC", "data_valid": True, "filled": True,
            "closed": True, "status": "CLOSED", "entry_price_raw": 10., "exit_mark_raw": 9.5,
            "cash_mark_return": -.051, "net_return": -.051, "gross_return": -.05, "mae": -.08,
            "mark_only_return": None, **kwargs}


def _bar(opening=10.1, high=10.21, volume=100, minute=31, day=date(2026, 7, 8)):
    return {"open": opening, "high": high, "volume": volume, "datetime": datetime(day.year, day.month, day.day, 9, minute)}


@pytest.mark.parametrize("value,expected", [(10.2, 10.2), (10.20001, 10.21), (10.200000000000001, 10.2)])
def test_cent_rounding_is_upward(value, expected):
    assert tick_ceil(value) == expected


def test_first_trade_through_not_touch_or_zero_volume_or_later_high():
    assert sell_fill([_bar(high=10.2)], 10.2, 9) is None
    assert sell_fill([_bar(high=11, volume=0)], 10.2, 9) is None
    assert sell_fill([_bar(), _bar(opening=11, high=12, minute=32)], 10.2, 9) == (0, 10.2, "intraminute_trade_through")
    assert sell_fill([_bar(opening=10.5, high=10.8)], 10.2, 9) == (0, 10.5, "open_above_target")


def test_no_sale_into_locked_down_limit():
    assert sell_fill([_bar(opening=9, high=9)], 8.9, 9) is None
    assert sell_fill([_bar(opening=9, high=9.01)], 8.9, 9)[1] == 9.01


@pytest.mark.parametrize("rule", ["TP_2", "TP_3", "TP_5"])
def test_target_uses_actual_entry_and_retains_costs(rule):
    matcher = MatcherConfig(commission_pct=.0002, stamp_tax_pct=.0005, slippage_bps=5)
    row = replay_exit(_base(), [_bar(opening=10, high=11)], 9, rule, matcher)
    target = tick_ceil(10 * (1 + RULES[rule]))
    assert row["target_raw"] == row["exit_execution_raw"] == target
    assert row["take_profit_hit"] and row["closed"]
    assert row["net_return"] == pytest.approx(target * .9988 / (10 * 1.0002) - 1)
    assert row["mae"] is None


def test_earlier_tp_can_exit_even_if_original_close_blocked():
    base = _base(status="EXIT_BLOCKED_DOWN_LIMIT", closed=False, net_return=None, mark_only_return=-.1)
    hit = replay_exit(base, [_bar()], 9, "TP_2", MatcherConfig())
    assert hit["status"] == "TAKE_PROFIT" and hit["closed"] and hit["net_return"] > 0
    assert hit["mark_only_return"] is None
    miss = replay_exit(base, [_bar(high=10.19)], 9, "TP_2", MatcherConfig())
    for key in ("cash_mark_return", "closed", "net_return", "mark_only_return", "status"):
        assert miss[key] == base[key]


def test_unknown_and_cash_are_distinct_and_entry_is_frozen():
    for rule in RULES:
        unknown = replay_exit(_base(data_valid=False, filled=False, cash_mark_return=None), [], 9, rule, MatcherConfig())
        assert unknown["cash_mark_return"] is None and not unknown["take_profit_hit"]
        cash = replay_exit(_base(filled=False, cash_mark_return=0), [], 9, rule, MatcherConfig())
        assert cash["cash_mark_return"] == 0 and cash["entry_price_raw"] == 10
    with pytest.raises(ValueError):
        replay_exit(_base(), [], 9, "TP_2", MatcherConfig())
    with pytest.raises(ValueError):
        replay_exit(_base(), [_bar(day=date(2026, 7, 7))], 9, "TP_2", MatcherConfig())


def test_close_control_is_identical_and_summary_pairs_same_slots():
    rows = []
    for arm in ("OPEN", "POC", "VAH", "VAL"):
        base = _base(arm=arm)
        for rule in RULES:
            row = replay_exit(base, [_bar()], 9, rule, MatcherConfig())
            rows.append(row)
            if rule == "CLOSE":
                for key, value in base.items():
                    assert row[key] == value
    report = summarize(pl.DataFrame(rows, infer_schema_length=None))
    json.dumps(report, allow_nan=False)
    group = report["groups"]["POC"]
    assert group["CLOSE"]["paired_difference_vs_close"]["mean"] == 0
    assert group["TP_2"]["take_profit_hits"] == 1
    assert group["TP_3"]["take_profit_hits"] == 0
    assert group["TP_2"]["improved_signal_dates"] == 1
