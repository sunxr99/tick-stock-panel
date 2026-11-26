"""Frozen VP entries, 3% stop / 5% target, 10/20 market-session deadlines.

Daily OHLC screens for events. Valid full-session minutes resolve execution on
event days; unavailable minutes use disclosed conservative daily OHLC proxies.
No market requests/writes, new screening, or portfolio-capital simulation.
"""
from __future__ import annotations

import argparse
import math
from collections import Counter
from datetime import datetime, time
from pathlib import Path

import polars as pl

from app.backtest.engine import MatcherConfig
from app.market_time import cn_today
from app.tickflow.repository import DataStore, KlineRepository
from scripts.run_wyckoff_vp_pullback_validation import (
    cost_return,
    price_limit,
    reference_frame,
    tick_floor,
    validated_symbols,
)
from scripts.run_wyckoff_vp_random_validation import _sha, _write, metric
from scripts.run_wyckoff_vp_stop_loss_validation import risk_exit
from scripts.run_wyckoff_vp_take_profit_validation import tick_ceil

ARMS = ("POC", "VAH", "VAL")
HORIZONS = (10, 20)


def raw_day(row: dict) -> tuple[dict, float]:
    ratio = float(row["close"]) / float(row["raw_close"])
    if not math.isfinite(ratio) or ratio <= 0:
        raise ValueError("Invalid adjustment ratio")
    bar = {**row, **{c: round(float(row[c]) / ratio, 8) for c in ("open", "high", "low", "close")},
           "datetime": datetime.combine(row["date"], time(9, 30))}
    if any(not math.isfinite(bar[c]) or bar[c] <= 0 for c in ("open", "high", "low", "close")) or not math.isfinite(bar["volume"]) or bar["volume"] < 0:
        raise ValueError("Invalid daily prices/volume")
    if bar["high"] < max(bar[c] for c in ("open", "low", "close")) or bar["low"] > min(bar[c] for c in ("open", "high", "close")):
        raise ValueError("Invalid daily OHLC")
    return bar, ratio


def pending_fill(bars: list[dict], down: float) -> tuple[dict, float, str] | None:
    for bar in bars:
        if bar["volume"] <= 0:
            continue
        if bar["open"] > down + .005:
            return bar, float(bar["open"]), "pending_stop_open"
        if bar["high"] >= down + .01 - 1e-8:
            return bar, tick_ceil(down + .01), "pending_stop_unlock"
    return None


def replay_horizon(base: dict, calendar: list, daily: dict, minutes: dict, horizon: int,
                   matcher: MatcherConfig) -> dict:
    """Missing/action boundaries censor in sequence, never retrospectively delete a loser."""
    entry_day, symbol = base["entry_date"], base["symbol"]
    start = calendar.index(entry_day)
    window = calendar[start:start+horizon]
    mature = len(window) == horizon
    row = {**base, "max_hold_days": horizon, "planned_mature": mature,
           "planned_exit_date": window[-1] if mature else None, "t2_reference_return": base.get("cash_mark_return"),
           "t2_reference_exit_date": base.get("exit_date"), "exit_date": None, "exit_time": None,
           "exit_execution_raw": None, "exit_mode": None, "closed": False, "outcome_observed": False,
           "status": "OPEN", "net_return": None, "gross_return": None, "cash_mark_return": None,
           "mark_only_return": None, "censored_mark_return": None, "mae": None,
           "stop_loss_hit": False, "take_profit_hit": False, "stop_loss_triggered": False,
           "stop_raw": None, "target_raw": None, "holding_days": 0,
           "minute_event_days": 0, "daily_proxy_event_days": 0, "daily_conflicts_stop_first": 0,
           "minute_conflicts_stop_first": 0, "observation_end": None}
    if not base["data_valid"]:
        return {**row, "status": "DATA_UNKNOWN_ENTRY"}
    if not base["filled"]:
        return {**row, "status": base["status"], "outcome_observed": True, "cash_mark_return": 0.}
    entry = float(base["entry_price_raw"])
    stop, target = tick_floor(entry*.97), tick_ceil(entry*1.05)
    row.update(stop_raw=stop, target_raw=target)
    entry_data = daily.get((symbol, entry_day))
    if entry_data is None:
        return {**row, "status": "CENSORED_MISSING_ENTRY_DAILY"}
    previous, entry_ratio = raw_day(entry_data)
    last_day, last_close = entry_day, previous["close"]
    pending = False

    def censored(status, boundary):
        return {**row, "status": status, "observation_end": last_day, "censor_boundary": boundary,
                "holding_days": calendar.index(last_day)-start+1,
                "censored_mark_return": cost_return(entry, last_close, matcher=matcher, closed=False)}

    for age, day in enumerate(window[1:], start=2):
        record = daily.get((symbol, day))
        if record is None:
            return censored("CENSORED_MISSING_DAILY", day)
        bar, ratio = raw_day(record)
        if abs(ratio-entry_ratio) > 1e-6:
            return censored("CENSORED_ADJUSTMENT_CHANGE", day)
        down = price_limit(previous["close"], symbol, day, up=False)
        triggers = bar["volume"] > 0 and (pending or bar["low"] <= stop+1e-8 or bar["high"] >= target+.01-1e-8)
        if triggers:
            exact = minutes.get((symbol, day))
            bars = exact if exact is not None else [bar]
            resolution = "MINUTE_1M" if exact is not None else "DAILY_OHLC_PROXY"
            row["minute_event_days" if exact is not None else "daily_proxy_event_days"] += 1
            local = {**base, "exit_date": day, "closed": False, "status": "OPEN", "net_return": None,
                     "cash_mark_return": None, "mark_only_return": None}
            if pending:
                fill = pending_fill(bars, down)
                result = None
                if fill:
                    hit_bar, price, mode = fill
                    result = {"closed": True, "stop_loss_hit": True, "take_profit_hit": False,
                              "exit_execution_raw": price, "exit_time": hit_bar["datetime"], "exit_mode": mode,
                              "net_return": cost_return(entry, price, matcher=matcher, closed=True),
                              "gross_return": price/entry-1, "same_minute_conflict": False}
            else:
                result = risk_exit(local, bars, down, "TP_5", matcher)
                row["stop_loss_triggered"] = row["stop_loss_triggered"] or result["stop_loss_triggered"]
                pending = result["stop_loss_triggered"] and not result["closed"]
            if result and result["closed"]:
                conflict = bool(result.get("same_minute_conflict"))
                row["minute_conflicts_stop_first" if exact is not None else "daily_conflicts_stop_first"] += int(conflict)
                row.update(status="TAKE_PROFIT" if result["take_profit_hit"] else "STOP_LOSS", closed=True,
                           outcome_observed=True, exit_date=day, holding_days=age, observation_end=day,
                           exit_time=result["exit_time"] if exact is not None or result["exit_mode"].endswith("open") else None,
                           exit_execution_raw=result["exit_execution_raw"], exit_mode=result["exit_mode"],
                           exit_resolution=resolution, net_return=result["net_return"],
                           cash_mark_return=result["net_return"], gross_return=result["gross_return"],
                           stop_loss_hit=result["stop_loss_hit"], take_profit_hit=result["take_profit_hit"])
                return row
        last_day, last_close, previous = day, bar["close"], bar
        if age == horizon:
            closed = bar["volume"] > 0 and bar["close"] > down+.005
            net = cost_return(entry, bar["close"], matcher=matcher, closed=closed)
            row.update(status="EXPIRY_CLOSE" if closed else "EXPIRY_BLOCKED", closed=closed,
                       outcome_observed=True, exit_date=day if closed else None, observation_end=day,
                       holding_days=age, exit_execution_raw=bar["close"] if closed else None,
                       exit_resolution="DAILY_CLOSE", gross_return=bar["close"]/entry-1,
                       net_return=net if closed else None, cash_mark_return=net,
                       mark_only_return=None if closed else net)
            return row
    return censored("CENSORED_DATA_END", None)


def statistics(rows: pl.DataFrame) -> dict:
    valid = rows.filter(pl.col("data_valid") & pl.col("outcome_observed"))
    filled = valid.filter(pl.col("filled"))
    closed = filled.filter(pl.col("closed"))
    return {"candidate_rows": rows.height, "entry_valid": rows.filter(pl.col("data_valid")).height,
            "entered": rows.filter(pl.col("data_valid") & pl.col("filled")).height,
            "known_entered_outcomes": filled.height, "closed": closed.height,
            "blocked_at_expiry": filled.height-closed.height,
            "censored_entered": rows.filter(pl.col("filled") & ~pl.col("outcome_observed") & pl.col("data_valid")).height,
            "status_counts": dict(Counter(rows["status"].to_list())),
            "take_profit_hits": int(filled["take_profit_hit"].sum()), "stop_loss_hits": int(filled["stop_loss_hit"].sum()),
            "mean_holding_days": filled["holding_days"].mean(),
            "minute_event_days": int(rows["minute_event_days"].sum()),
            "daily_proxy_event_days": int(rows["daily_proxy_event_days"].sum()),
            "daily_conflicts_stop_first": int(rows["daily_conflicts_stop_first"].sum()),
            "cash_inclusive_mark_to_market": metric(valid, "cash_mark_return"),
            "filled_net_or_mark_return": metric(filled, "cash_mark_return"),
            "closed_net_return": metric(closed, "net_return")}


def summarize(frame: pl.DataFrame) -> dict:
    groups = {}
    common_keys = frame.filter(pl.col("outcome_observed") & pl.col("data_valid")).group_by(
        "signal_date", "symbol", "arm").len().filter(pl.col("len") == len(HORIZONS)).drop("len")
    common = frame.join(common_keys, on=["signal_date", "symbol", "arm"], how="inner")
    mature_keys = frame.filter((pl.col("max_hold_days") == 20) & pl.col("planned_mature")).select("signal_date", "symbol", "arm")
    mature = common.join(mature_keys, on=["signal_date", "symbol", "arm"], how="inner")
    for arm in ARMS:
        groups[arm] = {}
        for horizon in HORIZONS:
            filt = (pl.col("arm") == arm) & (pl.col("max_hold_days") == horizon)
            groups[arm][str(horizon)] = {"all": statistics(frame.filter(filt)),
                                       "common_observed": statistics(common.filter(filt)),
                                       "common_mature_20day_cohort": statistics(mature.filter(filt))}
    return {"groups": groups}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    source, output = args.source.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError("Use a new output directory")
    frame = pl.read_parquet(source).filter((pl.col("exit_rule") == "CLOSE") & pl.col("arm").is_in(ARMS)
                                         & pl.col("vp_risk_bucket").is_in(["LOW", "MEDIUM", "HIGH"]))
    if frame.select(pl.struct("signal_date", "symbol", "arm").n_unique()).item() != frame.height:
        raise ValueError("Duplicate frozen entries")
    matcher = MatcherConfig(commission_pct=.0002, stamp_tax_pct=.0005, slippage_bps=5)
    repo = KlineRepository(DataStore(args.data_dir.resolve()))
    cal = repo.get_index_daily("000001.SH", min(frame["signal_date"]), cn_today(), columns=["date", "open", "close"]).sort("date")
    calendar = cal["date"].to_list()
    if len(set(calendar)) != len(calendar):
        raise ValueError("Duplicate market calendar sessions")
    active = frame.filter(pl.col("data_valid") & pl.col("filled"))
    symbols = sorted(active["symbol"].unique().to_list())
    daily_frame = repo.get_daily_batch(symbols, min(frame["entry_date"]), calendar[-1])
    if daily_frame.select(pl.struct("symbol", "date").n_unique()).item() != daily_frame.height:
        raise ValueError("Duplicate daily inputs")
    daily = {(r["symbol"], r["date"]): r for r in daily_frame.iter_rows(named=True)}
    manifest = {"source": str(source), "source_sha256": _sha(source), "stop_loss_pct": .03, "take_profit_pct": .05,
                "horizons": list(HORIZONS), "calendar_source": "Local 000001.SH index sessions",
                "data_end": str(calendar[-1]), "holding_count": "Entry session=1; earliest sell session=2; expiry at session N close",
                "risk_labels": ["LOW", "MEDIUM", "HIGH"], "entry": "Frozen original T+1 entries; no reselection or VP recomputation",
                "execution": "Daily OHLC trigger screen; full validated event-day minute replay when available, else daily OHLC proxy with stop-first range ambiguity. Opening gaps retain actual opening price. Locked stops stay pending across sessions.",
                "censoring": "Stop at first missing daily/action-basis boundary or immature data end; unknown is not cash or realized profit",
                "cost_assumptions": {"commission_each_side": .0002, "sell_tax": .0005, "slippage_bps": 5},
                "minute_files": {}, "code_sha256": {name: _sha(Path(__file__).resolve().parents[1] / name) for name in (
                    "scripts/run_wyckoff_vp_multiday_validation.py", "scripts/run_wyckoff_vp_stop_loss_validation.py",
                    "scripts/run_wyckoff_vp_pullback_validation.py", "app/price_limits.py", "app/backtest/engine.py")}}
    _write(output / "selection.json", manifest)
    daily_frame.write_parquet(output / "daily_inputs.parquet")
    cal.write_parquet(output / "calendar_inputs.parquet")
    results, checks = [], []
    days = sorted(frame["signal_date"].unique().to_list())
    for index, day in enumerate(days):
        subset = frame.filter(pl.col("signal_date") == day)
        needed = {}
        for base in subset.filter(pl.col("filled") & pl.col("data_valid")).iter_rows(named=True):
            symbol = base["symbol"]
            start = calendar.index(base["entry_date"])
            initial = daily.get((symbol, base["entry_date"]))
            if initial is None:
                continue
            _, ratio = raw_day(initial)
            stop, target = tick_floor(base["entry_price_raw"]*.97), tick_ceil(base["entry_price_raw"]*1.05)
            for session in calendar[start+1:start+20]:
                record = daily.get((symbol, session))
                if record is None:
                    break
                bar, current_ratio = raw_day(record)
                if abs(current_ratio-ratio) > 1e-6:
                    break
                if bar["volume"] > 0 and (bar["low"] <= stop+1e-8 or bar["high"] >= target+.01-1e-8):
                    needed.setdefault(session, set()).add(symbol)
        minute_lookup = {}
        for session, wanted in sorted(needed.items()):
            path = args.data_dir.resolve()/"kline_minute"/f"date={session}"/"part.parquet"
            digest = _sha(path) if path.exists() else None
            if str(path) in manifest["minute_files"] and manifest["minute_files"][str(path)] != digest:
                raise ValueError("Minute inputs changed during replay")
            manifest["minute_files"][str(path)] = digest
            minute = repo.get_minute_by_dates_and_symbols([session], sorted(wanted))
            ref = reference_frame(daily_frame.filter((pl.col("date") == session) & pl.col("symbol").is_in(sorted(wanted))))
            valid = validated_symbols(minute, ref, session)
            checks.extend({"signal_date": day, "date": session, "symbol": s, "full_minutes_valid": s in valid} for s in sorted(wanted))
            if minute.height and valid:
                for (symbol,), bars in minute.filter(pl.col("symbol").is_in(sorted(valid))).partition_by("symbol", as_dict=True).items():
                    ratio = daily[(symbol, session)]["close"]/daily[(symbol, session)]["raw_close"]
                    minute_lookup[(symbol, session)] = [{**b, **{c: float(b[c])/ratio for c in ("open", "high", "low", "close")}}
                                                        for b in bars.sort("datetime").iter_rows(named=True)]
        rows = [replay_horizon(base, calendar, daily, minute_lookup, horizon, matcher)
                for base in subset.iter_rows(named=True) for horizon in HORIZONS]
        result = pl.DataFrame(rows, infer_schema_length=None)
        result.write_parquet(output/f"signal_date={day}.parquet")
        results.append(result)
        _write(output/"progress.json", {"status": "running", "completed_dates": index+1, "total_dates": len(days)})
        print(f"[{index+1}/{len(days)}] {day}: {result.group_by('status').len().to_dicts()}", flush=True)
    if _sha(source) != manifest["source_sha256"]:
        raise ValueError("Frozen source changed")
    for path, digest in manifest["minute_files"].items():
        current = _sha(Path(path)) if Path(path).exists() else None
        if current != digest:
            raise ValueError("Minute snapshot changed")
    _write(output/"selection.json", manifest)
    result = pl.concat(results, how="diagonal_relaxed")
    result.write_parquet(output/"observations.parquet")
    pl.DataFrame(checks).write_parquet(output/"minute_quality_checks.parquet")
    _write(output/"report.json", {"status": "complete", "research_only": True, "selection": manifest, **summarize(result),
                                  "limitations": [
                                      "Repeated ten-date exploratory sample, not new holdout evidence; original candidate and entry-data selection limitations remain.",
                                      "Hybrid OHLC execution, not tick/order-book proof. Daily fallback can differ from prior minute-only T+2 results; fallback and ambiguity counts disclosed.",
                                      "Unknown/corporate-action/data-end outcomes are censored, not zeroed. Compare common known outcomes and separately the fully mature 20-day cohort.",
                                      "No actual capital, position cap, overlapping-position netting, lots/minimum commission or capacity model. Not a portfolio equity curve.",
                                      "Expiry blocked positions remain marked unsold. A stop is not a guaranteed loss cap. No invented sale beyond deadline."]})
    _write(output/"progress.json", {"status": "complete", "completed_dates": len(days), "total_dates": len(days)})


if __name__ == "__main__":
    main()
