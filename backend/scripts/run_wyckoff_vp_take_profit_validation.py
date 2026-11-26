"""Frozen T+1 entries, predeclared T+2 +2/+3/+5% exits versus the close.

Research only: no market fetches, production writes, VP recalculation or reselection.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import polars as pl

from app.backtest.engine import MatcherConfig
from app.tickflow.repository import DataStore, KlineRepository
from scripts.run_wyckoff_vp_pullback_validation import (
    ARMS,
    cost_return,
    price_limit,
    reference_frame,
    validated_symbols,
)
from scripts.run_wyckoff_vp_random_validation import _sha, _write, metric

RULES = {"CLOSE": None, "TP_2": 0.02, "TP_3": 0.03, "TP_5": 0.05}


def tick_ceil(value: float) -> float:
    return math.ceil(value * 100 - 1e-8) / 100


def sell_fill(bars: list[dict], target: float, down: float) -> tuple[int, float, str] | None:
    """Resting order proxy, chronological bars; touch/zero volume proves no queue priority."""
    for index, bar in enumerate(bars):
        if float(bar["volume"]) <= 0:
            continue
        opening, high = float(bar["open"]), float(bar["high"])
        if opening > target + 1e-8 and opening > down + 0.005:
            return index, opening, "open_above_target"
        # No hypothetical sale into a locked lower limit. A trade one cent
        # above both constraints is required if opening is not executable.
        executable = max(target, tick_ceil(down + 0.01))
        if high >= target + 0.01 - 1e-8 and high >= executable - 1e-8:
            return index, executable, "intraminute_trade_through"
    return None


def replay_exit(base: dict, bars: list[dict], down: float, rule: str, matcher: MatcherConfig) -> dict:
    pct = RULES[rule]
    row = {**base, "exit_rule": rule, "take_profit_pct": pct, "take_profit_hit": False,
           "target_raw": None, "exit_time": None, "exit_execution_raw": None,
           "baseline_cash_mark_return": base.get("cash_mark_return")}
    if rule == "CLOSE" or not base["data_valid"] or not base["filled"]:
        return row
    if not bars or any(bar["datetime"].date() != base["exit_date"] for bar in bars):
        raise ValueError("Missing/wrong T+2 session; never convert unknown data into cash")
    if not base["signal_date"] < base["entry_date"] < base["exit_date"]:
        raise ValueError("T+1 stock holding constraint violated")
    entry = float(base["entry_price_raw"])
    target = tick_ceil(entry * (1 + pct))
    row["target_raw"] = target
    fill = sell_fill(bars, target, down)
    # Original close fallback is copied bit-for-bit, including blocked exits
    # and their unsold mark. Do not charge a fictional sell commission.
    if fill is None:
        return row
    index, execution, mode = fill
    net = cost_return(entry, execution, matcher=matcher, closed=True)
    return {**row, "status": "TAKE_PROFIT", "closed": True, "take_profit_hit": True,
            "exit_execution_raw": execution, "exit_time": bars[index]["datetime"], "exit_mode": mode,
            "gross_return": execution / entry - 1, "net_return": net, "cash_mark_return": net,
            "mark_only_return": None,
            # Archived MAE covers the whole original holding window, not the
            # shorter TP window; deliberately do not present it as TP MAE.
            "mae": None}


def summarize(frame: pl.DataFrame) -> dict:
    groups = {}
    for arm in ARMS:
        groups[arm] = {}
        for rule in RULES:
            rows = frame.filter((pl.col("arm") == arm) & (pl.col("exit_rule") == rule))
            valid = rows.filter(pl.col("data_valid"))
            filled = valid.filter(pl.col("filled"))
            closed = filled.filter(pl.col("closed"))
            delta = valid.with_columns(
                (pl.col("cash_mark_return") - pl.col("baseline_cash_mark_return")).alias("difference")
            )
            by_date = delta.group_by("signal_date").agg(
                pl.len().alias("valid_candidates"), pl.col("filled").sum(),
                pl.col("take_profit_hit").sum(), pl.col("cash_mark_return").mean(),
                pl.col("difference").mean(),
            ).sort("signal_date")
            hits = int(filled["take_profit_hit"].sum())
            groups[arm][rule] = {
                "candidates": rows.height, "data_valid": valid.height, "fills": filled.height,
                "closed": closed.height, "exit_blocked": filled.height - closed.height,
                "take_profit_hits": hits, "hit_rate_per_fill": hits / filled.height if filled.height else None,
                "cash_inclusive_mark_to_market": metric(valid, "cash_mark_return"),
                "filled_net_or_mark_return": metric(filled, "cash_mark_return"),
                "closed_net_return": metric(closed, "net_return"),
                "paired_difference_vs_close": metric(delta, "difference"),
                "improved_signal_dates": by_date.filter(pl.col("difference") > 1e-12).height,
                "worsened_signal_dates": by_date.filter(pl.col("difference") < -1e-12).height,
                "by_date": by_date.with_columns(pl.col("signal_date").cast(pl.String)).to_dicts(),
            }
    return {"groups": groups}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Archived pullback observations.parquet")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("Use a new output directory; never overwrite prior research")
    selection = source.with_name("selection.json")
    prior = json.loads(selection.read_text(encoding="utf-8"))
    costs = prior["cost_assumptions"]
    matcher = MatcherConfig(commission_pct=costs["commission_each_side"], stamp_tax_pct=costs["sell_tax"],
                            slippage_bps=costs["market_slippage_bps"])
    frame = pl.read_parquet(source)
    if frame.select(pl.struct("signal_date", "symbol", "arm").n_unique()).item() != frame.height:
        raise ValueError("Duplicate source entries")
    if set(frame["arm"].unique().to_list()) != set(ARMS):
        raise ValueError("Missing entry arm")
    days = sorted(frame["signal_date"].unique().to_list())
    manifest = {"source": str(source), "source_sha256": _sha(source), "selection_sha256": _sha(selection),
                "dates": [str(day) for day in days], "rules": RULES, "cost_assumptions": costs,
                "entry": "Archived T+1 entry price/time and candidate universe unchanged",
                "exit": "T+2 resting target ceil(actual entry*(1+pct), raw cents); first positive-volume open strictly above target or high trade-through >=1 cent; else original close fallback",
                "slippage": "Same conservative 5bps sell-side cost allowance as close baseline, in addition to commission/tax; target is gross before costs",
                "capital": "Per-signal-date equal candidate slots, unfilled cash=0, unknown=null; no reinvestment; not an equity curve",
                "code_sha256": {name: _sha(Path(__file__).resolve().parents[1] / name) for name in (
                    "scripts/run_wyckoff_vp_take_profit_validation.py",
                    "scripts/run_wyckoff_vp_pullback_validation.py", "app/backtest/engine.py", "app/price_limits.py")},
                "minute_files": {}}
    _write(output / "selection.json", manifest)
    repo = KlineRepository(DataStore(args.data_dir.resolve()))
    results = []
    for index, day in enumerate(days):
        subset = frame.filter(pl.col("signal_date") == day)
        active = subset.filter(pl.col("data_valid") & pl.col("filled"))
        sessions, down_by_symbol = {}, {}
        if active.height:
            exit_days = active["exit_date"].unique().to_list()
            if len(exit_days) != 1:
                raise ValueError("Mixed T+2 sessions")
            exit_day = exit_days[0]
            symbols = sorted(active["symbol"].unique().to_list())
            daily = repo.get_daily_batch(symbols, day, exit_day)
            lookup = {(r["symbol"], r["date"]): r for r in daily.iter_rows(named=True)}
            path = args.data_dir.resolve() / "kline_minute" / f"date={exit_day}" / "part.parquet"
            digest = _sha(path)
            minute = repo.get_minute_by_dates_and_symbols([exit_day], symbols)
            ref = reference_frame(daily.filter(pl.col("date") == exit_day))
            if validated_symbols(minute, ref, exit_day) != set(symbols):
                raise ValueError(f"T+2 data drift/quality failure on {exit_day}; do not change paired sample")
            manifest["minute_files"][str(path)] = digest
            grouped = {k[0]: v.sort("datetime").to_dicts() for k, v in minute.partition_by("symbol", as_dict=True).items()}
            for base in active.iter_rows(named=True):
                symbol = base["symbol"]
                last = lookup[(symbol, exit_day)]
                ratio = float(last["close"]) / float(last["raw_close"])
                prev = lookup[(symbol, base["entry_date"])]
                if abs(float(prev["close"]) / float(prev["raw_close"]) - ratio) > 1e-6:
                    raise ValueError("Adjustment basis changed since archived entry")
                if abs(float(last["raw_close"]) - float(base["exit_mark_raw"])) > 1e-8:
                    raise ValueError("T+2 mark changed since baseline")
                down_by_symbol[symbol] = price_limit(float(prev["raw_close"]), symbol, exit_day, up=False)
                if symbol not in sessions:
                    sessions[symbol] = [{**bar, **{c: float(bar[c]) / ratio for c in ("open", "high", "low", "close")}}
                                        for bar in grouped[symbol]]
        rows = [replay_exit(base, sessions.get(base["symbol"], []), down_by_symbol.get(base["symbol"], 0), rule, matcher)
                for base in subset.iter_rows(named=True) for rule in RULES]
        result = pl.DataFrame(rows, infer_schema_length=None)
        result.write_parquet(output / f"signal_date={day}.parquet")
        results.append(result)
        _write(output / "progress.json", {"status": "running", "completed_dates": index + 1, "total_dates": len(days)})
        print(f"[{index+1}/{len(days)}] {day}: done", flush=True)
    for path, digest in manifest["minute_files"].items():
        if _sha(Path(path)) != digest:
            raise ValueError("Minute snapshot changed during replay")
    if _sha(source) != manifest["source_sha256"] or _sha(selection) != manifest["selection_sha256"]:
        raise ValueError("Source archive changed during replay")
    _write(output / "selection.json", manifest)
    result = pl.concat(results, how="diagonal_relaxed")
    result.write_parquet(output / "observations.parquet")
    report = {"status": "complete", "research_only": True, "selection": manifest, **summarize(result),
              "limitations": [
                  "Same ten exploratory dates reused; 3 targets x 3 VP levels are multiple comparisons, not independent holdout evidence.",
                  "Minute trade-through is not queue/order-book proof. No capacity, lot sizing or minimum commission model.",
                  "Gross targets are not net profit guarantees. 5bps sell-side cost allowance retained for all exits.",
                  "Blocked close exits remain unsold at the T+2 mark, not realized profit; no invented later sale.",
                  "Minute data/provider provenance limitations of the source study remain. No production strategy or archived VP recomputation.",
              ]}
    _write(output / "report.json", report)
    _write(output / "progress.json", {"status": "complete", "completed_dates": len(days), "total_dates": len(days)})


if __name__ == "__main__":
    main()
