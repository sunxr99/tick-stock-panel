"""Compare per-day serial and merged/concurrent minute reads without market writes.

Default: exercise the full importer against an in-memory repository and a
fixed-latency provider. --live: small, read-only gateway sample, same stocks/dates
and new pooled transport on both sides (a conservative request-shape baseline).
"""
from __future__ import annotations

import argparse
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from time import perf_counter, sleep
from unittest.mock import patch

import polars as pl

from app.services import minute_history_sync as sync

DAYS = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6)]
SYMBOLS = ["000001.SZ", "600000.SH", "600519.SH", "300750.SZ"]


def _bars(symbol, day):
    return pl.DataFrame({
        "symbol": [symbol] * 240,
        "datetime": [datetime.combine(day, start) + timedelta(minutes=i)
                     for start in (time(9, 31), time(13, 1)) for i in range(120)],
        **{c: [10.0] * 240 for c in ("open", "high", "low", "close")},
        "volume": [100.0] * 240, "amount": [1000.0] * 240,
    })


class _MemoryRepo:
    def __init__(self):
        self.frames = {}

    def execute_all(self, sql, params):
        if "DISTINCT" in sql:
            return [(day,) for day in DAYS]
        return [(s, 10.0, 10.0, 10.0, 10.0, 24000.0, 240000.0, 0.5, 10.0) for s in SYMBOLS]

    def get_tushare_minute_reference(self, _day):
        return pl.DataFrame()

    def get_minute_by_dates(self, _symbols, days):
        return self.frames.get(days[0], pl.DataFrame())

    def replace_minute_day_symbols(self, day, frame, **_kwargs):
        previous = self.frames.get(day)
        if previous is not None:
            frame = pl.concat([previous, frame])
        self.frames[day] = frame


class _MockProvider:
    def get_daily(self, symbols, start_time, **_kwargs):
        return pl.DataFrame({
            "symbol": symbols, "date": [start_time.date()] * len(symbols),
            **{c: [10.0] * len(symbols) for c in ("open", "high", "low", "close")},
            "volume": [24000.0] * len(symbols), "amount": [240000.0] * len(symbols),
        })

    def get_minute(self, symbols, start_time, end_time, **_kwargs):
        sleep(0.05)
        return pl.concat([_bars(symbols[0], d) for d in DAYS if start_time.date() <= d <= end_time.date()])


def simulated(workers, window):
    repo = _MemoryRepo()
    started = perf_counter()
    with patch.object(sync, "resolve_provider", return_value=_MockProvider()), \
            patch.object(sync, "_WORKERS", workers), patch.object(sync, "_WINDOW_DAYS", window):
        result = sync.sync_history(repo, DAYS[0], DAYS[-1])
    frame = pl.concat(list(repo.frames.values())).sort("symbol", "datetime")
    return frame, {"seconds": round(perf_counter() - started, 3),
                   "minute_requests": result["minute_requests"], "rows": frame.height}


def live(merged):
    from app.plugins.tushare_proxy.provider import TushareProxyProvider

    provider = TushareProxyProvider()
    started = perf_counter()

    def fetch(symbol, start, end):
        return provider.get_minute([symbol], datetime.combine(start, time(9, 30)),
                                   datetime.combine(end, time(15)), freq="1m")

    if merged:
        with ThreadPoolExecutor(max_workers=4) as pool:
            frames = list(pool.map(lambda s: fetch(s, DAYS[0], DAYS[-1]), SYMBOLS))
        count = len(SYMBOLS)
    else:
        frames = [fetch(symbol, day, day) for day in DAYS for symbol in SYMBOLS]
        count = len(DAYS) * len(SYMBOLS)
    frame = pl.concat(frames, how="diagonal_relaxed").sort("symbol", "datetime")
    provider.close()
    return frame, {"seconds": round(perf_counter() - started, 3), "minute_requests": count, "rows": frame.height}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="16 read-only gateway requests, no market writes")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        before, baseline = live(False) if args.live else simulated(1, 1)
        after, optimized = live(True) if args.live else simulated(4, 20)
        equal = before.equals(after)
        print(json.dumps({"mode": "live_reads" if args.live else "simulated_full_import",
                          "stocks": len(SYMBOLS), "trading_days": len(DAYS), "baseline": baseline,
                          "optimized": optimized, "identical": equal,
                          "speedup": round(baseline["seconds"] / max(optimized["seconds"], 0.001), 2)},
                         ensure_ascii=False))
        if not equal or not before.height:
            raise SystemExit(1)
    except Exception:
        print("Benchmark failed; gateway details suppressed to protect credentials.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
