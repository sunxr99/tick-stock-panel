"""Frozen VP20 limit-pullback research: T+1 entry, T+2 closing exit.

Read-only with respect to market data and production strategy archives. All
three levels are reported; there is no post-outcome level selection. Orders
and unfilled cash slots are tracked, and blocked exits remain open positions.
"""
from __future__ import annotations

import argparse
import math
import time
from collections import Counter
from datetime import date
from pathlib import Path

import numpy as np
import polars as pl

from app.backtest.engine import MatcherConfig
from app.price_limits import numpy_limit_price, price_limit_pct
from app.services.minute_history_sync import complete_symbols
from app.tickflow.repository import DataStore, KlineRepository
from scripts.run_wyckoff_vp_random_validation import _sha, _write, metric

ARMS = ("OPEN", "POC", "VAH", "VAL")


def tick_floor(value: float) -> float:
    return math.floor(value * 100 + 1e-8) / 100


def limit_fill(bars: list[dict], limit: float) -> tuple[int, float, str] | None:
    """A resting buy limit must trade through, not merely touch its price.

    Bars are raw-price, chronological, full-session inputs. Opening gaps fill
    no higher than the limit; a flat bar exactly at the limit does not establish
    our queue priority. No bar high is used to trigger a pullback entry.
    """
    for index, bar in enumerate(bars):
        if float(bar["volume"]) <= 0:
            continue
        # A gap is price-improved. Equality alone still needs trade-through.
        if float(bar["open"]) <= limit + 1e-8 and (
            float(bar["open"]) < limit - 1e-8 or float(bar["low"]) <= limit - 0.01 + 1e-8
        ):
            return index, min(limit, float(bar["open"])), "open_at_or_below_limit"
        if float(bar["low"]) <= limit - 0.01 + 1e-8:
            return index, limit, "intraminute_trade_through"
    return None


def cost_return(entry: float, exit_price: float, *, matcher: MatcherConfig, closed: bool) -> float:
    # Buy slippage is applied to the executable entry price separately, capped
    # by a passive limit. Unsold inventory has no fictional sell commission.
    buy_commission = matcher._commission_pct()
    sell_cost = matcher.sell_cost_pct() if closed else 0.0
    return exit_price * (1 - sell_cost) / (entry * (1 + buy_commission)) - 1


def price_limit(reference: float, symbol: str, day: date, *, up: bool) -> float:
    return float(numpy_limit_price(np.array([reference]), np.array([price_limit_pct(symbol, day)]), up=up)[0])


def reference_frame(daily: pl.DataFrame) -> pl.DataFrame:
    return daily.with_columns((pl.col("close") / pl.col("raw_close")).alias("ratio")).select(
        "symbol", *[(pl.col(c) / pl.col("ratio")).alias(c) for c in ("open", "high", "low", "close")],
        "volume", "amount", "ratio", "raw_close",
    )


def validated_symbols(minute: pl.DataFrame, reference: pl.DataFrame, day: date) -> set[str]:
    # Adjusted legacy bars can differ at 1e-14 (close=7.48, low=7.480000000000001).
    # Normalize only numerical dust in the research view, not stored bars or
    # economic tick precision; real OHLC errors and grid/volume gaps still fail.
    if minute.is_empty():
        return set()
    normalized = minute.with_columns(pl.col(c).round(8) for c in ("open", "high", "low", "close"))
    return complete_symbols(normalized, reference, day)


def replay(
    candidate: dict, daily: dict[date, dict], sessions: dict[date, list[dict]],
    *, valid_sessions: set[date], matcher: MatcherConfig,
) -> list[dict]:
    day, entry_day, exit_day = (candidate[key] for key in ("signal_date", "_entry_date_2d", "_exit_date_2d"))
    symbol = candidate["symbol"]
    base = {"signal_date": day, "symbol": symbol, "entry_date": entry_day, "exit_date": exit_day,
            "vp_risk_bucket": candidate.get("vp_risk_bucket"),
            "sector_rs_research_score": candidate.get("sector_rs_research_score")}
    reason = None
    if not (candidate.get("vp20_quality") == "FULL" and candidate.get("vp20_data_granularity") == "MINUTE_1M"
            and candidate.get("vp20_fallback_used") is False):
        reason = "vp20_not_full_minute"
    elif any(value is None or value not in daily for value in (day, entry_day, exit_day)):
        reason = "missing_daily_or_outcome_date"
    elif not {entry_day, exit_day}.issubset(valid_sessions):
        reason = "minute_grid_or_daily_reconciliation_failed"
    ratios = {}
    if reason is None:
        ratios = {d: float(daily[d]["close"]) / float(daily[d]["raw_close"]) for d in (day, entry_day, exit_day)}
        if max(ratios.values()) - min(ratios.values()) > 1e-6:
            reason = "adjustment_change_across_trade_window"
        elif abs(float(candidate["vp20_current_price"]) - float(daily[day]["close"])) > max(0.011, ratios[day] * 0.011):
            reason = "frozen_vp_price_basis_changed"
    if reason:
        return [{**base, "arm": arm, "status": "DATA_UNKNOWN", "reason": reason,
                 "data_valid": False, "filled": False, "closed": False,
                 "gross_return": None, "net_return": None, "cash_mark_return": None,
                 "mae": None} for arm in ARMS]

    raw_sessions = {
        d: [{**bar, **{c: float(bar[c]) / ratios[d] for c in ("open", "high", "low", "close")}}
            for bar in sessions[d]] for d in (entry_day, exit_day)
    }
    entry_bars, exit_bars = raw_sessions[entry_day], raw_sessions[exit_day]
    entry_daily, exit_daily = daily[entry_day], daily[exit_day]
    up = price_limit(float(daily[day]["raw_close"]), symbol, entry_day, up=True)
    down = price_limit(float(entry_daily["raw_close"]), symbol, exit_day, up=False)
    # A closing print at the lower price limit cannot establish sell queue
    # priority. Keep that position open, even if there was trading earlier.
    exit_blocked = float(exit_daily["raw_close"]) <= down + 0.005
    output = []
    for arm in ARMS:
        row = {**base, "arm": arm, "data_valid": True, "filled": False, "closed": False,
               "gross_return": None, "net_return": None, "cash_mark_return": 0.0, "mae": None,
               "limit_price_raw": None, "entry_price_raw": None, "entry_time": None}
        if arm == "OPEN":
            limit = None
        else:
            value = candidate.get(f"vp20_{arm.lower()}")
            if value is None or not math.isfinite(float(value)) or value <= 0:
                output.append({**row, "status": "DATA_UNKNOWN", "reason": "missing_vp_level", "data_valid": False,
                               "cash_mark_return": None})
                continue
            limit = tick_floor(float(value) / ratios[day])
            row["limit_price_raw"] = limit
            if limit >= float(daily[day]["raw_close"]) - 1e-8:
                output.append({**row, "status": "NO_PULLBACK_LINE"})
                continue
        fill = None
        if arm == "OPEN":
            for index, bar in enumerate(entry_bars):
                if float(bar["volume"]) > 0:
                    fill = index, float(bar["open"]), "session_open"
                    break
        else:
            fill = limit_fill(entry_bars, limit)
        if fill is None:
            output.append({**row, "status": "NO_TOUCH"})
            continue
        index, entry, mode = fill
        bar = entry_bars[index]
        if entry >= up - 0.005:
            output.append({**row, "status": "ENTRY_BLOCKED_UP_LIMIT"})
            continue
        slipped = entry * (1 + matcher.slippage_bps / 10000)
        entry = min(limit, slipped) if limit is not None else slipped
        mark = float(exit_daily["raw_close"])
        gross = mark / entry - 1
        net = cost_return(entry, mark, matcher=matcher, closed=not exit_blocked)
        lows = [float(b["low"]) for b in entry_bars[index:]] + [float(b["low"]) for b in exit_bars]
        output.append({**row, "status": "EXIT_BLOCKED_DOWN_LIMIT" if exit_blocked else "CLOSED",
                       "filled": True, "closed": not exit_blocked,
                       "entry_price_raw": entry, "entry_time": bar["datetime"], "fill_mode": mode,
                       "exit_mark_raw": mark, "gross_return": gross,
                       "net_return": net if not exit_blocked else None,
                       "cash_mark_return": net, "mark_only_return": net if exit_blocked else None,
                       "mae": min(lows) / entry - 1})
    return output


def summarize(frame: pl.DataFrame) -> dict:
    frame = frame.with_columns(
        pl.col(column).cast(pl.Float64) for column in ("gross_return", "net_return", "cash_mark_return", "mae")
    )
    groups = {}
    for arm in ARMS:
        all_rows = frame.filter(pl.col("arm") == arm)
        valid = all_rows.filter(pl.col("data_valid"))
        filled = valid.filter(pl.col("filled"))
        closed = valid.filter(pl.col("closed"))
        placed = valid.filter(~pl.col("status").is_in(["NO_PULLBACK_LINE", "DATA_UNKNOWN"]))
        groups[arm] = {
            "candidates": all_rows.height, "data_valid": valid.height, "orders": placed.height,
            "fills": filled.height, "closed": closed.height, "exit_blocked": filled.height - closed.height,
            "fill_rate_per_order": filled.height / placed.height if placed.height else None,
            "fill_rate_per_valid_candidate": filled.height / valid.height if valid.height else None,
            "status_counts": dict(Counter(all_rows["status"].to_list())),
            "cash_inclusive_mark_to_market": metric(valid, "cash_mark_return"),
            "filled_gross_mark_return": metric(filled, "gross_return"),
            "closed_net_return": metric(closed, "net_return"),
            "filled_mae": metric(filled, "mae"),
            "by_date": [{"signal_date": str(d), "candidates": rows.height, "fills": rows["filled"].sum(),
                         "exit_blocked": rows.filter(pl.col("status") == "EXIT_BLOCKED_DOWN_LIMIT").height,
                         "cash_mark_return": rows["cash_mark_return"].mean()}
                        for (d,), rows in valid.partition_by("signal_date", as_dict=True).items()],
        }
    comparisons = {}
    for arm in ARMS[1:]:
        a = frame.filter((pl.col("arm") == arm) & pl.col("data_valid"))
        b = frame.filter(pl.col("arm") == "OPEN").select("signal_date", "symbol", pl.col("cash_mark_return").alias("open_return"))
        joined = a.join(b, on=["signal_date", "symbol"]).with_columns(
            (pl.col("cash_mark_return") - pl.col("open_return")).alias("difference")
        )
        filled_joined = joined.filter(pl.col("filled"))
        comparisons[arm] = {
            "cash_slot_difference_vs_open": metric(joined, "difference"),
            "same_filled_stocks_difference_vs_their_open_entry": metric(filled_joined, "difference"),
        }
    return {"groups": groups, "comparisons": comparisons}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    source_path, output = args.source.resolve(), args.output_dir.resolve()
    source = pl.read_parquet(source_path)
    if source.select(pl.struct("signal_date", "symbol").n_unique()).item() != source.height:
        raise ValueError("Duplicate source stock/date observations")
    dates = sorted(source["signal_date"].unique().to_list())
    matcher = MatcherConfig(commission_pct=0.0002, stamp_tax_pct=0.0005, slippage_bps=5)
    manifest = {
        "source": str(source_path), "source_sha256": _sha(source_path), "dates": [str(d) for d in dates],
        "rows": source.height, "arms": list(ARMS), "entry": "T+1 resting VP20 buy limits / OPEN control",
        "exit": "T+2 close; lower-limit close kept unsold and marked, never forced filled",
        "level_eligibility": "raw-cent floored T-day level strictly below T-day raw close",
        "limit_fill": "first positive-volume open below limit or trade-through by at least one raw cent; equality alone insufficient",
        "quality": "VP20 FULL minute; both future sessions exact minute grid and daily OHLCV reconciliation; OHLC numerical dust rounded at 8 decimals",
        "price_basis": "raw reconstruction using close/raw_close; exclude adjustment changes and frozen VP basis drift",
        "cost_assumptions": {"commission_each_side": 0.0002, "sell_tax": 0.0005, "market_slippage_bps": 5,
                             "passive_buy_slippage_capped_at_limit": True},
        "capital": "equal candidate slots per signal date; unfilled cash=0, missing data unknown; no reinvestment",
        "code_sha256": {name: _sha(Path(__file__).resolve().parents[1] / name) for name in (
            "scripts/run_wyckoff_vp_pullback_validation.py", "app/price_limits.py",
            "app/services/minute_history_sync.py", "app/backtest/engine.py")},
    }
    manifest_path = output / "selection.json"
    if manifest_path.exists():
        import json
        if json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
            raise ValueError("Existing run configuration differs; use a new directory")
    _write(manifest_path, manifest)
    repo = KlineRepository(DataStore(args.data_dir.resolve()))
    results = []
    started = time.perf_counter()
    for index, day in enumerate(dates):
        checkpoint = output / f"signal_date={day}.parquet"
        _write(output / "progress.json", {"status": "running", "completed_dates": index, "total_dates": len(dates),
                                         "signal_date": str(day), "elapsed_seconds": time.perf_counter() - started})
        if checkpoint.exists():
            result = pl.read_parquet(checkpoint)
        else:
            subset = source.filter(pl.col("signal_date") == day)
            entry_day, exit_day = subset["_entry_date_2d"][0], subset["_exit_date_2d"][0]
            if entry_day is None or exit_day is None or not day < entry_day < exit_day:
                raise ValueError(f"Missing or invalid two-session outcome window: {day}")
            symbols = subset["symbol"].to_list()
            daily_frame = repo.get_daily_batch(symbols, day, exit_day)
            daily_lookup = {(r["symbol"], r["date"]): r for r in daily_frame.iter_rows(named=True)}
            minutes, valid = {}, {}
            for session in (entry_day, exit_day):
                minute = repo.get_minute_by_dates_and_symbols([session], symbols)
                reference = reference_frame(daily_frame.filter(pl.col("date") == session))
                valid[session] = validated_symbols(minute, reference, session)
                minutes[session] = {str(k[0]): v.sort("datetime").to_dicts()
                                    for k, v in minute.partition_by("symbol", as_dict=True).items()} if minute.height else {}
            rows = []
            for candidate in subset.iter_rows(named=True):
                symbol = candidate["symbol"]
                rows.extend(replay(candidate,
                    {d: daily_lookup[(symbol, d)] for d in (day, entry_day, exit_day) if (symbol, d) in daily_lookup},
                    {d: minutes[d].get(symbol, []) for d in (entry_day, exit_day)},
                    valid_sessions={d for d in (entry_day, exit_day) if symbol in valid[d]}, matcher=matcher))
            result = pl.DataFrame(rows, infer_schema_length=None)
            result.write_parquet(checkpoint)
        results.append(result)
        print(f"[{index+1}/{len(dates)}] {day}: {result.group_by('arm', 'status').len().to_dicts()}", flush=True)
    frame = pl.concat(results, how="diagonal_relaxed")
    frame.write_parquet(output / "observations.parquet")
    report = {"status": "complete", "research_only": True, "selection": manifest, **summarize(frame),
              "limitations": [
                  "Exploratory reuse of the same 10 dates; three levels are multiple comparisons, not independent holdout evidence.",
                  "OHLCV trade-through is a fill proxy, not queue/order-book proof; no lot sizing, minimum commission, impact or capacity model.",
                  "Fees are fixed research assumptions, not an account-specific fee quote.",
                  "Daily raw price-limit model reused from project; no historical official limit-price / listing exception audit.",
                  "Unknown data never treated as cash; performance denominator explicitly reports observed common samples.",
                  "Blocked exits stay marked open; cash-inclusive marked returns are not all realized profits or a funded portfolio curve.",
              ]}
    _write(output / "report.json", report)
    _write(output / "progress.json", {"status": "complete", "completed_dates": len(dates), "total_dates": len(dates),
                                     "elapsed_seconds": time.perf_counter() - started, "report": str(output / "report.json")})


if __name__ == "__main__":
    main()
