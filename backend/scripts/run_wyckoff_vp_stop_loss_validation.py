"""Add a predeclared 3% T+2 stop to the archived, paired fixed-TP study.

Read-only market data; T+1 entries and all no-stop controls remain frozen.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import polars as pl

from app.backtest.engine import MatcherConfig
from app.tickflow.repository import DataStore, KlineRepository
from scripts.run_wyckoff_vp_pullback_validation import (
    ARMS,
    cost_return,
    price_limit,
    reference_frame,
    tick_floor,
    validated_symbols,
)
from scripts.run_wyckoff_vp_random_validation import _sha, _write, metric
from scripts.run_wyckoff_vp_take_profit_validation import RULES, sell_fill, tick_ceil


def risk_exit(base: dict, bars: list[dict], down: float, rule: str, matcher: MatcherConfig) -> dict:
    """T+2 only. Opening event precedes the range; ambiguous intrabar events stop first."""
    pct = RULES[rule]
    row = {**base, "exit_rule": f"SL3_{rule}", "stop_loss_pct": .03, "take_profit_pct": pct,
           "stop_raw": None, "target_raw": None, "stop_loss_triggered": False, "stop_loss_hit": False,
           "take_profit_hit": False, "same_minute_conflict": False, "exit_time": None,
           "exit_execution_raw": None, "exit_mode": None, "stop_trigger_time": None}
    if not base["data_valid"] or not base["filled"]:
        return row
    if not bars or any(b["datetime"].date() != base["exit_date"] for b in bars):
        raise ValueError("Missing or wrong T+2 session")
    if not base["signal_date"] < base["entry_date"] < base["exit_date"]:
        raise ValueError("Never sell T+1 newly bought stock")
    entry = float(base["entry_price_raw"])
    stop = tick_floor(entry * .97)
    target = tick_ceil(entry * (1 + pct)) if pct is not None else None
    row.update(stop_raw=stop, target_raw=target)
    pending = False
    execution = None
    for bar in bars:
        if float(bar["volume"]) <= 0:
            continue
        opening, high, low = (float(bar[c]) for c in ("open", "high", "low"))
        # A previously triggered stop stays active, even if price rebounds.
        # A locked-down opening cannot prove sell-queue priority. If it trades
        # above the limit later, use only the first cent above it as a proxy.
        if pending or opening <= stop + 1e-8:
            if not pending:
                row.update(stop_loss_triggered=True, stop_trigger_time=bar["datetime"])
            pending = True
            if opening > down + .005:
                execution = opening, "stop_gap_open" if opening <= stop + 1e-8 else "pending_stop_open", False
            elif high >= down + .01 - 1e-8:
                execution = tick_ceil(down + .01), "pending_stop_unlock", False
        elif target is not None and opening > target + 1e-8 and opening > down + .005:
            execution = opening, "open_above_target", True
        else:
            take_profit = sell_fill([bar], target, down) if target is not None else None
            if low <= stop + 1e-8:
                row.update(stop_loss_triggered=True, stop_trigger_time=bar["datetime"],
                           same_minute_conflict=take_profit is not None)
                if stop > down + .005:
                    execution = stop, "stop_intraminute", False
                else:
                    # The high may precede the stop in this bar. Wait for a
                    # later executable bar rather than inventing a recovery.
                    pending = True
            elif take_profit is not None:
                execution = take_profit[1], take_profit[2], True
        if execution is not None:
            price, mode, is_profit = execution
            net = cost_return(entry, price, matcher=matcher, closed=True)
            row.update(status="TAKE_PROFIT" if is_profit else "STOP_LOSS", closed=True,
                       take_profit_hit=is_profit, stop_loss_hit=not is_profit,
                       exit_execution_raw=price, exit_time=bar["datetime"], exit_mode=mode,
                       gross_return=price / entry - 1, net_return=net, cash_mark_return=net,
                       mark_only_return=None, mae=None)
            return row
    # Original close exit or unsold close mark; no synthetic -3% fill, no
    # fictional sell costs for lower-limit inventory.
    return row


def summarize(frame: pl.DataFrame) -> dict:
    groups = {}
    policies = [*RULES, *(f"SL3_{r}" for r in RULES)]
    for arm in ARMS:
        groups[arm] = {}
        for policy in policies:
            all_rows = frame.filter((pl.col("arm") == arm) & (pl.col("exit_rule") == policy))
            valid = all_rows.filter(pl.col("data_valid"))
            filled = valid.filter(pl.col("filled"))
            closed = filled.filter(pl.col("closed"))
            delta = valid.with_columns((pl.col("cash_mark_return") - pl.col("no_stop_cash_mark_return")).alias("difference"))
            by_day = delta.group_by("signal_date").agg(
                pl.len().alias("valid_candidates"), pl.col("filled").sum(),
                pl.col("take_profit_hit").sum(), pl.col("stop_loss_hit").sum(),
                pl.col("cash_mark_return").mean(), pl.col("difference").mean(),
            ).sort("signal_date")
            groups[arm][policy] = {
                "data_valid": valid.height, "fills": filled.height, "closed": closed.height,
                "exit_blocked": filled.height - closed.height,
                "take_profit_hits": int(filled["take_profit_hit"].sum()),
                "stop_loss_hits": int(filled["stop_loss_hit"].sum()),
                "stop_triggers": int(filled["stop_loss_triggered"].sum()),
                "gap_stop_executions": filled.filter(pl.col("exit_mode") == "stop_gap_open").height,
                "same_minute_conflicts": int(filled["same_minute_conflict"].sum()),
                "gross_losses_beyond_3pct": filled.filter(pl.col("gross_return") < -.03000001).height,
                "cash_inclusive_mark_to_market": metric(valid, "cash_mark_return"),
                "filled_net_or_mark_return": metric(filled, "cash_mark_return"),
                "closed_net_return": metric(closed, "net_return"),
                "paired_difference_vs_no_stop": metric(delta, "difference"),
                "improved_signal_dates": by_day.filter(pl.col("difference") > 1e-12).height,
                "worsened_signal_dates": by_day.filter(pl.col("difference") < -1e-12).height,
                "by_date": by_day.with_columns(pl.col("signal_date").cast(pl.String)).to_dicts(),
            }
    return {"groups": groups}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Completed fixed-TP observations")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("Use a new research directory")
    prior = json.loads(source.with_name("selection.json").read_text(encoding="utf-8"))
    costs = prior["cost_assumptions"]
    matcher = MatcherConfig(commission_pct=costs["commission_each_side"], stamp_tax_pct=costs["sell_tax"],
                            slippage_bps=costs["market_slippage_bps"])
    source_frame = pl.read_parquet(source)
    if source_frame.select(pl.struct("signal_date", "symbol", "arm", "exit_rule").n_unique()).item() != source_frame.height:
        raise ValueError("Duplicate source rows")
    if set(source_frame["exit_rule"].unique().to_list()) != set(RULES):
        raise ValueError("All four no-stop controls required")
    manifest = {"source": str(source), "source_sha256": _sha(source), "stop_loss_pct": .03,
                "policies": [*RULES, *(f"SL3_{r}" for r in RULES)], "cost_assumptions": costs,
                "execution": "T+2 only; stop=floor(actual entry*0.97, cents); opening gap executes opening, not stop; else first crossing. Same-minute range conflict: stop first; known opening TP precedes later low.",
                "locked_down": "No sale at lower-limit lock; triggered stop remains pending, later executable opening or first cent above lower limit; otherwise original closing attempt/unsold mark.",
                "scope": "Frozen same 10 dates/entries; all no-stop controls copied unchanged; no parameter search or market writes",
                "minute_files": {}, "code_sha256": {p: _sha(Path(__file__).resolve().parents[1] / p) for p in (
                    "scripts/run_wyckoff_vp_stop_loss_validation.py", "scripts/run_wyckoff_vp_take_profit_validation.py",
                    "scripts/run_wyckoff_vp_pullback_validation.py", "app/price_limits.py", "app/backtest/engine.py")}}
    _write(output / "selection.json", manifest)
    repo = KlineRepository(DataStore(args.data_dir.resolve()))
    days = sorted(source_frame["signal_date"].unique().to_list())
    results = []
    for index, day in enumerate(days):
        subset = source_frame.filter(pl.col("signal_date") == day)
        bases = subset.filter(pl.col("exit_rule") == "CLOSE")
        controls = {(r["symbol"], r["arm"], r["exit_rule"]): r for r in subset.iter_rows(named=True)}
        active = bases.filter(pl.col("data_valid") & pl.col("filled"))
        sessions, downs = {}, {}
        if active.height:
            exit_days = active["exit_date"].unique().to_list()
            if len(exit_days) != 1:
                raise ValueError("Mixed exit dates")
            exit_day = exit_days[0]
            symbols = sorted(active["symbol"].unique().to_list())
            path = args.data_dir.resolve() / "kline_minute" / f"date={exit_day}" / "part.parquet"
            digest = _sha(path)
            if prior["minute_files"].get(str(path)) != digest:
                raise ValueError("Minute snapshot differs from no-stop controls")
            manifest["minute_files"][str(path)] = digest
            daily = repo.get_daily_batch(symbols, day, exit_day)
            lookup = {(r["symbol"], r["date"]): r for r in daily.iter_rows(named=True)}
            minute = repo.get_minute_by_dates_and_symbols([exit_day], symbols)
            reference = reference_frame(daily.filter(pl.col("date") == exit_day))
            if validated_symbols(minute, reference, exit_day) != set(symbols):
                raise ValueError("Minute completeness drift; never silently change paired samples")
            grouped = {k[0]: v.sort("datetime").to_dicts() for k, v in minute.partition_by("symbol", as_dict=True).items()}
            for base in active.iter_rows(named=True):
                symbol = base["symbol"]
                last, prev = lookup[(symbol, exit_day)], lookup[(symbol, base["entry_date"])]
                ratio = float(last["close"]) / float(last["raw_close"])
                if abs(float(prev["close"]) / float(prev["raw_close"]) - ratio) > 1e-6:
                    raise ValueError("Adjustment basis drift")
                if abs(float(last["raw_close"]) - float(base["exit_mark_raw"])) > 1e-8:
                    raise ValueError("Original close mark changed")
                downs[symbol] = price_limit(float(prev["raw_close"]), symbol, exit_day, up=False)
                if symbol not in sessions:
                    sessions[symbol] = [{**bar, **{c: float(bar[c]) / ratio for c in ("open", "high", "low", "close")}}
                                        for bar in grouped[symbol]]
        rows = []
        for base in bases.iter_rows(named=True):
            for rule in RULES:
                control = controls[(base["symbol"], base["arm"], rule)]
                rows.append({**control, "stop_loss_pct": None, "stop_loss_triggered": False,
                             "stop_loss_hit": False, "same_minute_conflict": False,
                             "no_stop_cash_mark_return": control["cash_mark_return"]})
                stop_row = risk_exit(base, sessions.get(base["symbol"], []), downs.get(base["symbol"], 0), rule, matcher)
                rows.append({**stop_row, "no_stop_cash_mark_return": control["cash_mark_return"]})
        result = pl.DataFrame(rows, infer_schema_length=None)
        result.write_parquet(output / f"signal_date={day}.parquet")
        results.append(result)
        _write(output / "progress.json", {"status": "running", "completed_dates": index + 1, "total_dates": len(days)})
        print(f"[{index+1}/{len(days)}] {day}: done", flush=True)
    if _sha(source) != manifest["source_sha256"]:
        raise ValueError("Source archive changed")
    for path, digest in manifest["minute_files"].items():
        if _sha(Path(path)) != digest:
            raise ValueError("Minute files changed during replay")
    _write(output / "selection.json", manifest)
    frame = pl.concat(results, how="diagonal_relaxed")
    frame.write_parquet(output / "observations.parquet")
    report = {"status": "complete", "research_only": True, "selection": manifest, **summarize(frame),
              "limitations": [
                  "Repeated exploratory sample, not independent holdout; do not choose a winning parameter after seeing results.",
                  "T+1 cannot stop newly purchased stock; gaps, locked limits, costs and cent rounding can exceed 3% loss.",
                  "Minute OHLC cannot resolve same-bar path. Stop-first conflicts are conservative, not tick replay.",
                  "Lower-limit unlock is an OHLC execution proxy, not queue proof. No capacity, lots or minimum commission.",
                  "Original sell-side 5bps cost allowance retained. Unsold positions are marked, not realized; no T+3 simulation.",
              ]}
    _write(output / "report.json", report)
    _write(output / "progress.json", {"status": "complete", "completed_dates": len(days), "total_dates": len(days)})


if __name__ == "__main__":
    main()
