"""Compare fixed/adaptive V2 diagnostics on local repository daily bars.

Read-only research example; never writes the resulting diagnostics back to the store.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from app.tickflow.repository import DataStore, KlineRepository
from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.backtest import run_event_backtest_frames
from app.wyckoff.v2.range_engine import (
    identify_range_before,
    prepare_range_inputs,
    scan_adaptive_ranges,
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--symbols", nargs="+", default=["000819.SZ", "000001.SZ", "600519.SH"])
    parser.add_argument("--history-calendar-days", type=int, default=600)
    parser.add_argument("--start-date", type=date.fromisoformat, help="Fixed history start for prefix/replay comparisons")
    parser.add_argument("--include-outcomes", action="store_true", help="Compare point-in-time 5/10/20-bar research outcomes")
    args = parser.parse_args()
    if args.history_calendar_days < 120:
        parser.error("--history-calendar-days must be at least 120")
    data_dir = Path(__file__).resolve().parents[2] / "data"
    if not data_dir.is_dir():
        parser.error("local data directory is missing")
    store = DataStore(data_dir)
    repo = KlineRepository(store)
    output: dict[str, object] = {}
    frames: dict[str, pd.DataFrame] = {}
    event_states: dict[str, Counter[str]] = {"fixed": Counter(), "adaptive": Counter()}
    for symbol in args.symbols:
        daily = repo.get_daily(
            symbol, args.start_date or args.as_of - timedelta(days=args.history_calendar_days), args.as_of,
            columns=["date", "open", "high", "low", "close", "volume"],
        )
        if daily.is_empty():
            output[symbol] = {"error": "NO_DAILY_DATA"}
            continue
        frame = daily.to_pandas().sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
        if args.include_outcomes:
            frames[symbol] = frame
        modes: dict[str, object] = {}
        for name, cfg in (("fixed", WyckoffV2Config()), ("adaptive", replace(WyckoffV2Config(), range_detection_mode="adaptive"))):
            inputs = prepare_range_inputs(frame, cfg)
            index = len(frame) - 1
            snapshot = (scan_adaptive_ranges(inputs, index, cfg).selected if name == "adaptive"
                        else identify_range_before(inputs, index, cfg))
            analysis = analyze_wyckoff_v2(symbol, frame, cfg, full_replay=args.include_outcomes)
            if args.include_outcomes:
                event_states[name].update(f"{event.event_type}:{event.state}" for event in analysis.events)
            recent_start = str(frame.date.iloc[max(0, len(frame) - 21)])[:10]
            modes[name] = {
                "selected_window": snapshot.selected_window if snapshot else None,
                "creek": round(snapshot.creek, 4) if snapshot else None,
                "quality": round(snapshot.quality, 4) if snapshot else None,
                "recent_sos": [(event.detected_at, event.state) for event in analysis.events if event.event_type == "SOS" and event.detected_at >= recent_start],
                "recent_lps": [(event.detected_at, event.state) for event in analysis.events if event.event_type == "LPS" and event.detected_at >= recent_start],
            }
        output[symbol] = {"bars": len(frame), "last_date": str(frame.date.iloc[-1])[:10], "modes": modes}
    if args.include_outcomes:
        outcomes = {}
        for mode in ("fixed", "adaptive"):
            report = run_event_backtest_frames(
                frames.items(), WyckoffV2Config(range_detection_mode=mode),
                horizons=(5, 10, 20), entries=("spring_standard", "lps_standard"),
            )
            outcomes[mode] = {
                "event_states": dict(sorted(event_states[mode].items())),
                "event_statistics": report["event_statistics"],
                "spring_outcomes": report["spring_outcomes"],
                "entries": {
                    entry_type: {
                        "events": entry["events"],
                        "horizons": {
                            horizon: {"count": values["count"], "mean_return_pct": values["mean_return_pct"]}
                            for horizon, values in entry["horizons"].items()
                        },
                    }
                    for entry_type, entry in report["entries"].items()
                },
            }
        output["_research_outcomes"] = outcomes
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
