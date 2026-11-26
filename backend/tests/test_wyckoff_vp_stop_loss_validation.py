import json
from datetime import date, datetime

import polars as pl
import pytest

from app.backtest.engine import MatcherConfig
from scripts.run_wyckoff_vp_stop_loss_validation import risk_exit, summarize
from scripts.run_wyckoff_vp_take_profit_validation import RULES


def _base(**extra):
    return {"symbol": "000001.SZ", "arm": "POC", "signal_date": date(2026, 7, 6),
            "entry_date": date(2026, 7, 7), "exit_date": date(2026, 7, 8), "data_valid": True,
            "filled": True, "closed": True, "status": "CLOSED", "entry_price_raw": 10.,
            "gross_return": -.05, "net_return": -.051, "cash_mark_return": -.051,
            "mark_only_return": None, **extra}


def _bar(o=10, h=10.1, low=9.6, volume=100, minute=31, day=date(2026, 7, 8)):
    return {"open": o, "high": h, "low": low, "volume": volume,
            "datetime": datetime(day.year, day.month, day.day, 9, minute)}


def _run(bars, rule="CLOSE", down=9, **extra):
    return risk_exit(_base(**extra), bars, down, rule,
                     MatcherConfig(commission_pct=.0002, stamp_tax_pct=.0005, slippage_bps=5))


def test_stop_is_crossing_not_final_daily_low_and_costs_are_retained():
    r = _run([_bar(low=9.7), _bar(low=9.1, minute=32)])
    assert r["stop_loss_hit"] and r["exit_execution_raw"] == 9.7
    assert r["exit_time"].minute == 31
    assert r["net_return"] == pytest.approx(9.7*.9988/(10*1.0002)-1)
    assert r["net_return"] < -.03


def test_gap_below_stop_is_not_filled_at_stop():
    r = _run([_bar(o=9.2, h=9.3, low=9.1)])
    assert r["exit_execution_raw"] == 9.2 and r["gross_return"] == pytest.approx(-.08)
    assert r["exit_mode"] == "stop_gap_open"


def test_t1_is_never_sellable_and_zero_volume_does_not_fill():
    with pytest.raises(ValueError):
        _run([_bar(day=date(2026, 7, 7))])
    r = _run([_bar(o=9.2, low=9.1, volume=0), _bar(low=9.9, minute=32)])
    assert not r["stop_loss_hit"] and r["cash_mark_return"] == -.051


def test_known_opening_profit_precedes_later_low_but_range_conflict_stops_first():
    gap = _run([_bar(o=10.5, h=10.6, low=9.5)], "TP_3")
    assert gap["take_profit_hit"] and gap["exit_execution_raw"] == 10.5
    assert not gap["same_minute_conflict"]
    conflict = _run([_bar(h=10.4, low=9.5)], "TP_3")
    assert conflict["same_minute_conflict"] and conflict["stop_loss_hit"]
    assert conflict["exit_execution_raw"] == 9.7


def test_first_profit_exit_does_not_see_later_stop():
    r = _run([_bar(h=10.4, low=9.9), _bar(o=9.5, h=9.6, low=9.3, minute=32)], "TP_3")
    assert r["take_profit_hit"] and not r["stop_loss_triggered"]


def test_locked_limit_is_unsold_and_pending_stop_survives_rebound():
    locked = _run([_bar(o=9, h=9, low=9)], closed=False, net_return=None,
                  status="EXIT_BLOCKED_DOWN_LIMIT", mark_only_return=-.1)
    assert locked["stop_loss_triggered"] and not locked["stop_loss_hit"]
    assert not locked["closed"] and locked["net_return"] is None
    assert locked["cash_mark_return"] == -.051  # Original mark, no fictitious fee.
    rebound = _run([_bar(o=9, h=9, low=9), _bar(o=10.5, h=10.6, low=10.4, minute=32)], "TP_3")
    assert rebound["stop_loss_hit"] and not rebound["take_profit_hit"]
    assert rebound["exit_mode"] == "pending_stop_open"


def test_unlock_from_known_locked_open_is_not_filled_at_locked_price():
    r = _run([_bar(o=9, h=9.2, low=9)])
    assert r["exit_execution_raw"] == 9.01


def test_unknown_and_unfilled_cash_unchanged_and_no_event_copies_close():
    unknown = risk_exit(_base(data_valid=False, filled=False, cash_mark_return=None), [], 9, "TP_3", MatcherConfig())
    assert unknown["cash_mark_return"] is None
    cash = risk_exit(_base(filled=False, cash_mark_return=0), [], 9, "TP_3", MatcherConfig())
    assert cash["cash_mark_return"] == 0
    fallback = _run([_bar(low=9.8)], "TP_3")
    assert not fallback["stop_loss_hit"] and fallback["cash_mark_return"] == -.051


def test_summary_reports_all_controls_and_stop_policies_and_is_serializable():
    rows = []
    for arm in ("OPEN", "POC", "VAH", "VAL"):
        for rule in RULES:
            r = _run([_bar()], rule, arm=arm)
            rows.append({**r, "no_stop_cash_mark_return": -.051})
            rows.append({**r, "exit_rule": rule, "stop_loss_hit": False,
                         "stop_loss_triggered": False, "no_stop_cash_mark_return": r["cash_mark_return"]})
    report = summarize(pl.DataFrame(rows, infer_schema_length=None))
    json.dumps(report, allow_nan=False)
    assert len(report["groups"]["POC"]) == 8
    assert report["groups"]["POC"]["SL3_TP_3"]["stop_loss_hits"] == 1
