"""Compare serial and bounded process replay on the same local daily history.

Run: uv run --frozen python scripts/benchmark_wyckoff_v2_batch.py --as-of 2026-11-26 --symbols 100
"""

from __future__ import annotations

import argparse
import tempfile
import time
from datetime import date
from pathlib import Path

import pandas as pd

from app.services.screener import ScreenerService
from app.strategy.engine import _iter_wyckoff_v2
from app.tickflow.repository import DataStore, KlineRepository
from app.wyckoff.v2 import WyckoffV2Config


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbols", type=int, default=100)
    parser.add_argument(
        "--archive", action="store_true", help="Compare a next-day rolling replay with the range archive",
    )
    args = parser.parse_args()
    if args.symbols < 1:
        parser.error("--symbols must be positive")

    service = ScreenerService(KlineRepository(DataStore()))
    history = service._load_enriched_history(args.as_of, 320)
    if history.is_empty():
        parser.error("no enriched history for this date")
    partitions = history.partition_by("symbol", as_dict=True, maintain_order=True)
    frames = {}
    for key, frame in partitions.items():
        if len(frame) < 90:
            continue
        symbol = str(key[0] if isinstance(key, tuple) else key)
        frames[symbol] = frame.select("date", "open", "high", "low", "close", "volume").to_pandas()
        if len(frames) >= args.symbols:
            break

    symbols = list(frames)
    if not symbols:
        parser.error("no symbols with enough daily bars")
    print(
        f"bars_min={min(map(len, frames.values()))} bars_max={max(map(len, frames.values()))}",
        flush=True,
    )
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    results = {}
    for workers in (1, 2):
        started = time.perf_counter()
        rows = list(_iter_wyckoff_v2(symbols, frames, cfg, workers))
        results[workers] = rows
        print(
            f"workers={workers} symbols={len(rows)} seconds={time.perf_counter() - started:.3f}",
            flush=True,
        )
    print(f"identical={results[1] == results[2]}", flush=True)
    if results[1] != results[2]:
        raise SystemExit(1)

    if args.archive:
        with tempfile.TemporaryDirectory(prefix="wyckoff-v2-range-") as temporary:
            root = Path(temporary)
            warm = list(_iter_wyckoff_v2(symbols, frames, cfg, workers=2, archive_root=root))
            print(
                f"archive_warm_misses={sum(row[4] for row in warm)} "
                f"archive_files={len(list(root.glob('*.json.gz')))}",
                flush=True,
            )
            started = time.perf_counter()
            repeated = list(_iter_wyckoff_v2(symbols, frames, cfg, workers=2, archive_root=root))
            same_day_seconds = time.perf_counter() - started
            same_day_equal = [row[:3] for row in repeated] == [row[:3] for row in warm]
            print(
                f"same_day_archive_seconds={same_day_seconds:.3f} "
                f"full_archive_hits={sum(row[5] for row in repeated)} identical={same_day_equal}",
                flush=True,
            )
            if not same_day_equal:
                raise SystemExit(1)
            rolled = {}
            for symbol, frame in frames.items():
                new_bar = frame.iloc[[-1]].copy()
                new_bar["date"] = pd.to_datetime(new_bar["date"]) + pd.offsets.BDay(1)
                rolled[symbol] = pd.concat((frame.iloc[1:], new_bar), ignore_index=True)
            started = time.perf_counter()
            archived = list(_iter_wyckoff_v2(symbols, rolled, cfg, workers=2, archive_root=root))
            archive_seconds = time.perf_counter() - started
            started = time.perf_counter()
            fresh = list(_iter_wyckoff_v2(symbols, rolled, cfg, workers=2))
            fresh_seconds = time.perf_counter() - started
            same = [row[:3] for row in archived] == [row[:3] for row in fresh]
            print(
                f"rolling_archive_seconds={archive_seconds:.3f} fresh_seconds={fresh_seconds:.3f} "
                f"archive_hits={sum(row[3] for row in archived)} identical={same}",
                flush=True,
            )
            if not same:
                raise SystemExit(1)


if __name__ == "__main__":
    main()
