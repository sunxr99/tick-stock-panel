from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.backtest.engine import MatcherConfig
from scripts.run_wyckoff_vp_pullback_validation import (
    cost_return,
    limit_fill,
    replay,
    summarize,
    tick_floor,
    validated_symbols,
)


def _bar(open_price, low, high=11, day=date(2026, 7, 7)):
    return {"open": open_price, "low": low, "high": high, "close": open_price,
            "volume": 100, "datetime": datetime.combine(day, datetime.min.time())}


def _inputs():
    t = date(2026, 7, 6)
    d1, d2 = t + timedelta(days=1), t + timedelta(days=2)
    candidate = {"symbol": "000001.SZ", "signal_date": t, "_entry_date_2d": d1, "_exit_date_2d": d2,
                 "vp20_quality": "FULL", "vp20_data_granularity": "MINUTE_1M", "vp20_fallback_used": False,
                 "vp20_current_price": 10.5, "vp20_poc": 10, "vp20_vah": 11, "vp20_val": 9}
    daily = {d: {"close": c, "raw_close": c, "volume": 100} for d, c in [(t, 10.5), (d1, 10), (d2, 10.2)]}
    sessions = {d1: [_bar(10.5, 9.99, day=d1)], d2: [_bar(10.2, 10, day=d2)]}
    return candidate, daily, sessions, {d1, d2}


def test_trade_through_not_touch_or_upward_high():
    assert limit_fill([_bar(10.5, 10)], 10) is None
    assert limit_fill([_bar(10.5, 10.01, high=12)], 10) is None
    assert limit_fill([_bar(10.5, 9.99)], 10)[:2] == (0, 10)
    assert limit_fill([_bar(9.8, 9.7)], 10)[:2] == (0, 9.8)
    assert tick_floor(10.009) == 10


def test_t_day_line_above_close_is_not_a_pullback_order():
    c, d, s, valid = _inputs()
    result = {r['arm']: r for r in replay(c, d, s, valid_sessions=valid, matcher=MatcherConfig())}
    assert result['VAH']['status'] == 'NO_PULLBACK_LINE'
    assert result['VAH']['cash_mark_return'] == 0
    assert result['POC']['entry_price_raw'] == 10  # Never slip above a buy limit.
    assert result['VAL']['status'] == 'NO_TOUCH'


def test_blocked_exit_is_not_fictional_realized_profit():
    c, d, s, valid = _inputs()
    d[c['_exit_date_2d']] = {'close': 9, 'raw_close': 9, 'volume': 100}
    result = {r['arm']: r for r in replay(c, d, s, valid_sessions=valid, matcher=MatcherConfig())}
    assert result['POC']['status'] == 'EXIT_BLOCKED_DOWN_LIMIT'
    assert result['POC']['filled'] and not result['POC']['closed']
    assert result['POC']['net_return'] is None
    assert result['POC']['cash_mark_return'] < 0


def test_missing_future_minutes_are_unknown_not_zero_cash():
    c, d, s, valid = _inputs()
    rows = replay(c, d, s, valid_sessions={min(valid)}, matcher=MatcherConfig())
    assert all(r['status'] == 'DATA_UNKNOWN' and r['cash_mark_return'] is None for r in rows)


def test_costs_and_open_inventory_do_not_charge_a_fictional_sale():
    matcher = MatcherConfig(commission_pct=.0002, stamp_tax_pct=.0005, slippage_bps=5)
    assert cost_return(10, 11, matcher=matcher, closed=True) == pytest.approx(11 * .9988 / (10 * 1.0002) - 1)
    assert cost_return(10, 11, matcher=matcher, closed=False) == pytest.approx(11 / (10 * 1.0002) - 1)


def test_summary_keeps_unfilled_cash_and_all_arms():
    c, d, s, valid = _inputs()
    frame = pl.DataFrame(replay(c, d, s, valid_sessions=valid, matcher=MatcherConfig()), infer_schema_length=None)
    report = summarize(frame)
    assert set(report['groups']) == {'OPEN', 'POC', 'VAH', 'VAL'}
    assert report['groups']['VAL']['fills'] == 0
    assert report['groups']['VAL']['cash_inclusive_mark_to_market']['day_equal_mean'] == 0


def test_session_validation_tolerates_only_numerical_dust():
    day = date(2026, 7, 7)
    stamps = [datetime(2026, 7, 7, 9, 31) + timedelta(minutes=i) for i in range(120)]
    stamps += [datetime(2026, 7, 7, 13, 1) + timedelta(minutes=i) for i in range(120)]
    minute = pl.DataFrame([{'symbol': '000001.SZ', 'datetime': stamp, 'open': 10., 'high': 10.,
                           'low': 10.000000000000002, 'close': 10., 'volume': 1., 'amount': 10.}
                          for stamp in stamps])
    ref = pl.DataFrame([{'symbol': '000001.SZ', 'open': 10., 'high': 10., 'low': 10., 'close': 10.,
                        'volume': 240., 'amount': 2400., 'ratio': 1., 'raw_close': 10.}])
    assert validated_symbols(minute, ref, day) == {'000001.SZ'}
    assert validated_symbols(minute.with_columns(pl.lit(10.005).alias('low')), ref, day) == set()
    assert validated_symbols(minute.head(239), ref, day) == set()
