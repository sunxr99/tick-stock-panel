"""Reproducible fixed/adaptive V2 comparison on deterministic OHLCV fixtures.

Run with ``uv run --frozen python scripts/benchmark_wyckoff_adaptive.py --symbols 500``.
The generated prices are research fixtures, not observed market performance.
"""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import replace

import numpy as np
import pandas as pd
import psutil

from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.range_engine import (
    identify_range_before,
    prepare_range_inputs,
    scan_adaptive_ranges,
)


def _frame(recent_platform: bool) -> pd.DataFrame:
    if recent_platform:
        close = np.concatenate((np.linspace(18.0, 11.0, 60), 11.0 + 0.75 * np.sin(np.linspace(0, 6 * np.pi, 30)), [11.0]))
    else:
        close = 11.0 + 0.8 * np.sin(np.linspace(0, 10 * np.pi, 120))
        close = np.concatenate((close, [12.65, 12.55, 12.05, 12.25, 12.65]))
    frame = pd.DataFrame({
        "date": pd.bdate_range("2025-01-01", periods=len(close)),
        "open": close - 0.05,
        "high": close + 0.30,
        "low": close - 0.30,
        "close": close,
        "volume": np.full(len(close), 1_000.0),
    })
    if not recent_platform:
        frame.loc[120, ["open", "high", "low", "close", "volume"]] = [11.55, 12.85, 11.45, 12.65, 4_000.0]
        frame.loc[121, ["open", "high", "low", "close", "volume"]] = [12.20, 12.75, 12.05, 12.55, 1_200.0]
        frame.loc[122, ["open", "high", "low", "close", "volume"]] = [12.05, 12.25, 11.90, 12.05, 900.0]
        frame.loc[123, ["open", "high", "low", "close", "volume"]] = [12.00, 12.35, 11.95, 12.25, 850.0]
        frame.loc[124, ["open", "high", "low", "close", "volume"]] = [12.30, 12.75, 12.20, 12.65, 1_300.0]
    return frame


def _sample(frame: pd.DataFrame, cfg: WyckoffV2Config) -> dict[str, object]:
    index = len(frame) - 1
    inputs = prepare_range_inputs(frame, cfg)
    snapshot = (scan_adaptive_ranges(inputs, index, cfg).selected if cfg.range_detection_mode == "adaptive"
                else identify_range_before(inputs, index, cfg))
    analysis = analyze_wyckoff_v2("000001.SZ", frame, cfg)
    return {
        "date": str(frame.date.iloc[-1].date()),
        "selected_window": snapshot.selected_window if snapshot else None,
        "creek": round(snapshot.creek, 4) if snapshot else None,
        "quality": round(snapshot.quality, 4) if snapshot else None,
        "sos": [(event.detected_at, event.state) for event in analysis.events if event.event_type == "SOS"],
        "lps": [(event.detected_at, event.state) for event in analysis.events if event.event_type == "LPS"],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols", type=int, default=500)
    parser.add_argument("--full-replay", action="store_true", help="Replay every historical bar rather than the live-scan tail")
    args = parser.parse_args()
    if args.symbols < 1:
        parser.error("--symbols must be positive")
    fixed = WyckoffV2Config()
    adaptive = replace(fixed, range_detection_mode="adaptive")
    examples = {
        name: {mode: _sample(frame, cfg) for mode, cfg in (("fixed", fixed), ("adaptive", adaptive))}
        for name, frame in (("recent_platform", _frame(True)), ("sos_chain", _frame(False)))
    }
    frame = _frame(True)
    process = psutil.Process()
    benchmark = {}
    for mode, cfg in (("fixed", fixed), ("adaptive", adaptive)):
        start_rss = process.memory_info().rss
        peak_rss = start_rss
        start = time.perf_counter()
        for index in range(args.symbols):
            analyze_wyckoff_v2(f"{index:06d}.SZ", frame, cfg, full_replay=args.full_replay)
            if index % 100 == 0:
                peak_rss = max(peak_rss, process.memory_info().rss)
        elapsed = time.perf_counter() - start
        benchmark[mode] = {
            "symbols": args.symbols,
            "full_replay_requested": args.full_replay,
            "effective_full_replay": args.full_replay or mode == "adaptive",
            "seconds": round(elapsed, 3),
            "ms_per_symbol": round(elapsed * 1000 / args.symbols, 3),
            "rss_delta_mb": round((process.memory_info().rss - start_rss) / 1048576, 2),
            "sampled_peak_rss_delta_mb": round((peak_rss - start_rss) / 1048576, 2),
        }
    print(json.dumps({"examples": examples, "benchmark": benchmark}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
