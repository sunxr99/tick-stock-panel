"""Read-only A/B replay against a snapshot of the pre-change V2 Python files.

Snapshot the V2 directory before changing it, then pass --baseline-dir. Outputs
are research artifacts only; this script never calls selection/watchlist writes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import types
from collections import Counter
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from statistics import mean, median

import numpy as np
import pandas as pd

from app.tickflow.repository import DataStore, KlineRepository
from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.backtest import _outcome
from app.wyckoff.v2.features import prepare_ohlcv
from app.wyckoff.v2.replay_archive import _algorithm_digest


def load_baseline(root: Path):
    """Load unchanged baseline decisions; add diagnostic counters only."""
    alias = "spring_test_baseline"
    package = types.ModuleType(alias)
    package.__path__ = [str(root)]
    sys.modules[alias] = package
    names = (
        "config", "models", "features", "range_engine", "diagnostics", "entry_policy",
        "event_detector", "research_features", "state_machine", "lps_rejection", "engine",
    )
    digest = hashlib.sha256()
    for name in names:
        path = root / f"{name}.py"
        original = path.read_text(encoding="utf-8")
        digest.update(original.encode())
        source = original.replace("app.wyckoff.v2", alias)
        if name == "engine":
            marker = '            test_ok = test_base and clv(_open, high, low, close) >= cfg.spring_test_min_clv'
            if marker not in source:
                raise ValueError("baseline must contain the original pre-confirmation Test predicate")
            source = source.replace('    last_adaptive_scan = None', '    baseline_checks = []\n    last_adaptive_scan = None')
            source = source.replace(marker, marker + '''
            if event.state in {"SPRING_DETECTED", "WAIT_TEST", "SPRING_TEST_CANDIDATE"}:
                baseline_checks.append({"event_id": event_id, "date": occurred_at, "valid": test_ok,
                    "checks": {"spring_low_valid": low >= tracker["spring_low"],
                    "volume_contraction": normal_volume_ok, "volume_vs_spring": spring_volume_ok,
                    "spring_spread_valid": spread <= tracker["spring_spread"] * cfg.spring_test_spread_ratio_max,
                    "support_valid": close >= frozen.support,
                    "support_distance_valid": distance_to_support_atr <= cfg.spring_test_max_distance_atr,
                    "clv_valid": clv(_open, high, low, close) >= cfg.spring_test_min_clv}})
''')
            source = source.replace('    return WyckoffV2Analysis(', '    diagnostics["spring_test_checks"] = baseline_checks\n    return WyckoffV2Analysis(')
        module = types.ModuleType(f"{alias}.{name}")
        module.__file__ = str(path)
        sys.modules[module.__name__] = module
        exec(compile(source, str(path), "exec"), module.__dict__)
    return sys.modules[f"{alias}.engine"].analyze_wyckoff_v2, sys.modules[f"{alias}.config"].WyckoffV2Config, digest.hexdigest()


def _drawdown(frame: pd.DataFrame, index: int, horizon: int) -> float:
    prices = np.r_[float(frame.open.iloc[index + 1]), frame.close.iloc[index + 1:index + horizon + 1].to_numpy()]
    return float(np.min(prices / np.maximum.accumulate(prices) - 1) * 100)


def summarize(analyses: dict, frames: dict) -> tuple[dict, dict]:
    tests, springs, delays, checks, matured = {}, [], [], [], []
    outcomes = {5: [], 10: []}
    next_day = Counter()
    for symbol, analysis in analyses.items():
        frame = frames[symbol]
        indexes = {str(pd.Timestamp(d).date()): i for i, d in enumerate(frame.date)}
        events = {event.event_id: event for event in analysis.events}
        for event in events.values():
            if event.event_type.startswith("SPRING_"):
                springs.append(event)
                if indexes[event.detected_at] + 2 * WyckoffV2Config().spring_test_max_bars < len(frame):
                    matured.append(event)
                if event.confirmed_at:
                    delays.append(indexes[event.confirmed_at] - indexes[event.detected_at])
        checks.extend(analysis.diagnostics.get("spring_test_checks", []))
        for entry in analysis.entries:
            if entry.entry_type != "spring_standard":
                continue
            key = f"{entry.event_id}|{entry.occurred_at}"
            i = indexes[entry.occurred_at]
            tests[key] = {"symbol": symbol, "event_id": entry.event_id, "date": entry.occurred_at,
                          "confirmed_at": events[entry.event_id].confirmed_at, "research": entry.research}
            for horizon in outcomes:
                outcome = _outcome(frame, i, horizon)
                if outcome is not None:
                    outcomes[horizon].append({**outcome, "close_max_drawdown_pct": _drawdown(frame, i, horizon)})
            if i + 1 == len(frame):
                next_day["no_next_session"] += 1
                continue
            bar = frame.iloc[i + 1]
            next_day["next_session_available"] += 1
            if float(bar.volume) <= 0:
                next_day["zero_volume"] += 1
            if float(bar.open) <= float(frame.high.iloc[i]):
                next_day["open_at_or_below_test_high"] += 1
            if float(bar.high) > float(frame.high.iloc[i]):
                next_day["intraday_exceeds_test_high"] += 1
            limit = bar.get("limit_up")
            if limit is not None and pd.notna(limit) and float(bar.close) > 0 and float(bar.get("raw_close", 0)) > 0:
                raw_open = float(bar.open) * float(bar.raw_close) / float(bar.close)
                next_day["open_at_limit_up" if raw_open >= float(limit) - 0.005 else "open_below_limit_up"] += 1
            else:
                next_day["limit_status_unknown"] += 1
    summary = {
        "test_signals": len(tests), "spring_events": len(springs),
        "confirmed_springs": len(delays), "spring_confirmation_ratio": len(delays) / len(springs) if springs else None,
        "confirmation_delay_mean": mean(delays) if delays else None,
        "confirmation_delay_median": median(delays) if delays else None,
        "matured_spring_events": len(matured),
        "matured_confirmation_ratio": sum(bool(e.confirmed_at) for e in matured) / len(matured) if matured else None,
        "tested_spring_confirmation_ratio": sum(bool(row["confirmed_at"]) for row in tests.values()) / len(tests) if tests else None,
        "condition_failures": dict(Counter(key for check in checks for key, valid in check["checks"].items() if not valid)),
        "test_checks": len(checks), "negative_reasons": dict(Counter(reason for check in checks for reason in check.get("negative_reasons", []))),
        "forward": {}, "next_day": dict(next_day),
    }
    for horizon, rows in outcomes.items():
        summary["forward"][horizon] = {
            "count": len(rows),
            **{name: mean(float(row[name]) for row in rows) if rows else None for name in (
                "return_pct", "mae_pct", "close_max_drawdown_pct",
            )},
        }
    return summary, tests


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("--baseline-dir", type=Path, required=True)
    parser.add_argument("--as-of", type=date.fromisoformat, required=True)
    parser.add_argument("--symbols", type=int, default=200)
    parser.add_argument("--bars", type=int, default=320)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.symbols < 1 or args.bars < 90:
        parser.error("symbols must be positive and bars >= 90")
    baseline, config_class, digest = load_baseline(args.baseline_dir)
    repo = KlineRepository(DataStore())
    instruments = repo.get_instruments()
    universe = sorted(instruments["symbol"].to_list())
    # Spread deterministically across stock codes; always include the supplied case.
    symbols = sorted({universe[i] for i in np.linspace(0, len(universe) - 1, min(args.symbols, len(universe)), dtype=int)} | {"603386.SH"})
    columns = ["symbol", "date", "open", "high", "low", "close", "volume", "raw_close", "raw_high", "raw_low",
               "signal_limit_down", "has_price_limit", "limit_down", "limit_up"]
    history = repo.get_daily_batch(symbols, args.as_of - timedelta(days=args.bars * 2), args.as_of, columns=columns)
    if history.is_empty():
        parser.error("no local daily history")
    frames = {}
    for key, partition in history.partition_by("symbol", as_dict=True).items():
        symbol = str(key[0] if isinstance(key, tuple) else key)
        frame = prepare_ohlcv(partition.to_pandas(), include_limit_data=True)
        for column in ("raw_high", "raw_low", "limit_up"):
            if column in partition.columns:
                lookup = partition.to_pandas().set_index("date")[column]
                frame[column] = frame.date.map(lookup)
        if len(frame) >= 90:
            frames[symbol] = frame.tail(args.bars).reset_index(drop=True)
    before, after = {}, {}
    for i, (symbol, frame) in enumerate(frames.items(), 1):
        before[symbol] = baseline(symbol, frame, config_class(range_detection_mode="adaptive"), full_replay=True)
        after[symbol] = analyze_wyckoff_v2(symbol, frame, WyckoffV2Config(range_detection_mode="adaptive"), full_replay=True)
        if i % 20 == 0:
            print(f"replayed {i}/{len(frames)}", flush=True)
    old, old_tests = summarize(before, frames)
    new, new_tests = summarize(after, frames)
    unchanged_non_spring = all(
        [asdict(e) for e in before[s].events if not e.event_type.startswith("SPRING_")]
        == [asdict(e) for e in after[s].events if not e.event_type.startswith("SPRING_")] for s in frames
    )
    case_frame = frames["603386.SH"]
    prefix = case_frame[case_frame.date <= pd.Timestamp("2026-11-25")]
    case_before = baseline("603386.SH", prefix, config_class(range_detection_mode="adaptive"), full_replay=True)
    case_after = analyze_wyckoff_v2("603386.SH", prefix, WyckoffV2Config(range_detection_mode="adaptive"), full_replay=True)
    case_event = next(e for e in case_after.events if e.detected_at == "2026-11-20" and e.event_type.startswith("SPRING_"))
    case_checks = [c for c in case_after.diagnostics["spring_test_checks"] if c["event_id"] == case_event.event_id and c["date"] == "2026-11-25"]
    assert case_event.state == "WAIT_TEST" and case_event.invalidated_at is None
    assert len(case_checks) == 1 and case_checks[0]["rvol20"] > 1.2 and not case_checks[0]["valid"]
    old_dates = {row["event_id"]: row["date"] for row in old_tests.values()}
    new_dates = {row["event_id"]: row["date"] for row in new_tests.values()}
    payload = {
        "mode": "read_only_research", "as_of": str(args.as_of), "baseline_digest": digest,
        "current_algorithm_digest": _algorithm_digest(),
        "symbols_requested": args.symbols, "symbols_replayed": len(frames), "bars_per_symbol": args.bars,
        "data_start": str(min(frame.date.min() for frame in frames.values()).date()),
        "data_end": str(max(frame.date.max() for frame in frames.values()).date()),
        "current_config": asdict(WyckoffV2Config(range_detection_mode="adaptive")),
        "data_digest": hashlib.sha256(b"".join(pd.util.hash_pandas_object(frame, index=False).to_numpy().tobytes() for frame in frames.values())).hexdigest(),
        "before": old, "after": new,
        "added": [new_tests[k] for k in sorted(new_tests.keys() - old_tests.keys())],
        "removed": [old_tests[k] for k in sorted(old_tests.keys() - new_tests.keys())],
        "retimed_events": [{"event_id": key, "before": old_dates[key], "after": new_dates[key]}
                           for key in sorted(old_dates.keys() & new_dates.keys()) if old_dates[key] != new_dates[key]],
        "non_spring_events_identical": unchanged_non_spring,
        "case_603386": {
            "before": [asdict(e) for e in case_before.events if e.detected_at == "2026-11-20" and e.event_type.startswith("SPRING_")],
            "after": asdict(case_event),
            "checks": case_checks,
        },
        "limitations": ["Deterministic code-stratified sample of the current instrument universe; survivorship bias remains.",
                         "Signals use only contemporaneous prefixes; outcomes use later bars strictly for research.",
                         "Forward returns enter next-session open; no fees/slippage. MAE uses lows; drawdown uses daily closes.",
                         "Next-day OHLCV cannot establish actual fills or intraday execution order. Missing limit data remains unknown.",
                         "Condition-failure counts overlap and count event-days, not independent trades."],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    print(json.dumps({"before": old, "after": new, "added": len(payload["added"]), "removed": len(payload["removed"]),
                      "non_spring_events_identical": unchanged_non_spring, "case_603386": payload["case_603386"]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
