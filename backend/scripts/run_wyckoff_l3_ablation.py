"""Research-only A/B/C ablation for Wyckoff Layer 3 resonance.

All variants share the same as-of L1/L2 funnel, basic filter, TDX snapshot,
research ranking and next-session-open execution model. This script never
changes saved strategy configuration or production selection code.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import statistics
import time
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

try:
    from scripts import run_wyckoff_top20_backtest as backtest
except ModuleNotFoundError:  # Direct ``python scripts/...`` execution.
    import run_wyckoff_top20_backtest as backtest  # type: ignore[no-redef]

from app.services.screener import ScreenerService
from app.services.wyckoff_candidate_ranking import rank_tdx_wyckoff_candidates
from app.strategy import config as strategy_config
from app.strategy.engine import StrategyEngine
from app.tickflow.repository import DataStore, KlineRepository
from app.wyckoff.funnel import run_funnel
from app.wyckoff.layer3_resonance import (
    _symbol_strength,
    evaluate_layer3_sector_resonance,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
DEFAULT_DATES = (
    "2025-08-25",
    "2025-10-10",
    "2025-11-24",
    "2025-12-30",
    "2026-03-31",
    "2026-04-03",
    "2026-05-26",
    "2026-07-02",
    "2026-09-21",
    "2026-10-14",
)
HORIZONS = (1, 2, 3, 5, 10, 20)
TOP_NS = (20, 50, 150)
_CHANNELS = ("momentum", "ambush", "accum", "dry_vol", "rs_div", "trend_cont", "breakout_accel", "sos")


def select_variants(
    *,
    l2_symbols: list[str],
    basic_symbols: set[str],
    l3_result,
    strength: dict[str, float],
    channels: dict[str, str],
    independent_min: float,
    independent_channel_count: int = 2,
) -> dict[str, list[str]]:
    """Return A=current, B=no hard L3 gate, C=resonance + stricter rescue."""
    l2_set = set(l2_symbols)
    a = [symbol for symbol in l3_result.survivors if symbol in basic_symbols]
    b = [symbol for symbol in l2_symbols if symbol in basic_symbols]
    resonance_paths = {
        "strict_top_sector",
        "strict_kept_sector_strength",
        "strict_hot_sector_strength",
    }
    c = []
    for symbol in l2_symbols:
        if symbol not in basic_symbols:
            continue
        resonance_pass = l3_result.paths.get(symbol) in resonance_paths
        passed_channels = sum(
            label in _CHANNELS
            for label in str(channels.get(symbol, "")).split("+")
        )
        independent_pass = (
            strength.get(symbol, 0.0) >= independent_min
            and passed_channels >= independent_channel_count
        )
        if resonance_pass or independent_pass:
            c.append(symbol)
    # Keep these invariants explicit: no arm can introduce a non-L2 stock.
    assert set(a) <= l2_set and set(c) <= l2_set
    return {"A_CURRENT": a, "B_NO_L3_HARD_GATE": b, "C_RESONANCE_PLUS_STRICT_RESCUE": c}


def _float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _metric(values: list[Any]) -> dict[str, float | int | None]:
    clean = [value for raw in values if (value := _float(raw)) is not None]
    return {
        "count": len(clean),
        "mean": statistics.mean(clean) if clean else None,
        "median": statistics.median(clean) if clean else None,
        "positive_rate": sum(value > 0 for value in clean) / len(clean) if clean else None,
        "worst": min(clean) if clean else None,
    }


def _date_equal_mean(frame: pl.DataFrame, column: str) -> float | None:
    if frame.is_empty() or column not in frame.columns:
        return None
    means = []
    for group in frame.partition_by("signal_date", maintain_order=True):
        values = [value for raw in group.get_column(column).to_list() if (value := _float(raw)) is not None]
        if values:
            means.append(statistics.mean(values))
    return statistics.mean(means) if means else None


def _cohort_summary(frame: pl.DataFrame) -> dict[str, Any]:
    output: dict[str, Any] = {"rows": frame.height, "signal_days": frame.get_column("signal_date").n_unique() if frame.height else 0}
    for horizon in HORIZONS:
        ret, excess, mae = f"return_{horizon}d", f"excess_return_{horizon}d", f"mae_{horizon}d"
        output[f"T+{horizon}"] = {
            "return": _metric(frame.get_column(ret).to_list()) if ret in frame.columns else _metric([]),
            "return_day_equal_mean": _date_equal_mean(frame, ret),
            "excess_return": _metric(frame.get_column(excess).to_list()) if excess in frame.columns else _metric([]),
            "excess_day_equal_mean": _date_equal_mean(frame, excess),
            "mae": _metric(frame.get_column(mae).to_list()) if mae in frame.columns else _metric([]),
        }
    return output


def _rank(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        rows,
        key=lambda row: (
            -(_float(row.get("l3_strength")) if _float(row.get("l3_strength")) is not None else float("-inf")),
            str(row.get("symbol") or ""),
        ),
    )
    for index, row in enumerate(ordered, start=1):
        row["research_candidate_rank"] = index
    return ordered


def _ranking_repo_for_history(repo, history: pl.DataFrame):
    """Give research ranking the same point-in-time history used by the funnel.

    The screener can scan old enriched partitions for a historical signal date,
    while KlineRepository's in-memory history cache is intentionally recent-only.
    Sector/RS ranking reads through that cache, so use a shallow repository view
    for this read-only calculation instead of mutating the shared live cache.
    """
    if history is None or history.is_empty() or "date" not in history.columns:
        raise ValueError("historical ranking requires a non-empty enriched history")
    ranking_repo = copy.copy(repo)
    ranking_repo._enriched_history_cache = history
    ranking_repo._enriched_history_start = history.get_column("date").min()
    # Preserve the generation guard: this is a temporary view of the same
    # persisted enriched generation, not newly written or transformed data.
    ranking_repo._enriched_history_generation = repo._enriched_history_generation
    return ranking_repo


def _json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _outcome_window(
    dates: list[date], trading_dates: list[date], *, allow_partial: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Keep recent sampled dates without inventing their unobserved outcomes."""
    index = {value: position for position, value in enumerate(trading_dates)}
    missing = [str(day) for day in dates if day not in index]
    if missing:
        raise ValueError(f"Signal dates absent from local trading calendar: {missing}")
    immature = {
        f"T+{horizon}": [str(day) for day in dates if index[day] + horizon >= len(trading_dates)]
        for horizon in HORIZONS
    }
    if immature[f"T+{max(HORIZONS)}"] and not allow_partial:
        raise ValueError("At least one date lacks complete T+20 outcomes")
    last = min(max(index[day] for day in dates) + max(HORIZONS), len(trading_dates) - 1)
    return last, {
        "latest_observed_trading_date": str(trading_dates[-1]),
        "allow_partial_outcomes": allow_partial,
        "mature_signal_days": {key: len(dates) - len(value) for key, value in immature.items()},
        "immature_signal_dates": immature,
        "unobserved_outcomes": "null, never zero-filled or replaced by a shorter holding period",
    }


def _summarize(signals: pl.DataFrame, candidate_counts: dict[str, Any]) -> dict[str, Any]:
    report: dict[str, Any] = {
        "status": "complete",
        "research_only": True,
        "experiment": "wyckoff_l3_ablation_same_dates_same_l1_l2",
        "variant_definitions": {
            "A_CURRENT": "Current L3 incl. current >=0.80 short-momentum independent release; same basic filter.",
            "B_NO_L3_HARD_GATE": "Every same-date L2 pass, then the same basic filter; sector data retained only in common research ranking.",
            "C_RESONANCE_PLUS_STRICT_RESCUE": "Current resonance paths, or existing >=0.80 L3 momentum strength AND >=2 existing L2 channels; same basic filter.",
        },
        "ranking": "Same existing L3 stock momentum strength (0.4*20d + 0.3*5d + 0.3*3d cross-sectional percentile) for all arms; TDX Sector/RS scores are separately reported for availability and are not substituted when unknown.",
        "execution": {
            "signal_time": "signal-day close",
            "entry": "next trading-day open",
            "exit": "T+N close",
            "costs_slippage_price_limits_suspensions_modelled": False,
            "mae": "worst intrahorizon low relative to next-session-open entry; descriptive, not a portfolio drawdown simulator",
        },
        "candidate_counts_by_date": candidate_counts,
        "arms": {},
        "artifacts": {},
    }
    for arm in ("A_CURRENT", "B_NO_L3_HARD_GATE", "C_RESONANCE_PLUS_STRICT_RESCUE"):
        arm_frame = signals.filter(pl.col("arm") == arm) if not signals.is_empty() else signals
        by_date = {
            str(group.get_column("signal_date")[0]): group.height
            for group in arm_frame.partition_by("signal_date", maintain_order=True)
        } if arm_frame.height else {}
        cohorts: dict[str, Any] = {"ALL": _cohort_summary(arm_frame)}
        for top_n in TOP_NS:
            cohort = arm_frame.filter(pl.col("research_candidate_rank") <= top_n) if arm_frame.height else arm_frame
            cohorts[f"TOP{top_n}"] = _cohort_summary(cohort)
        report["arms"][arm] = {"candidate_count_by_date": by_date, "cohorts": cohorts}
    if not signals.is_empty():
        for diagnostic_arm in (
            "A_REJECTED_HIGH_STRENGTH",
            "A_INDEPENDENT_ONLY",
            "A_RESONANCE_ONLY",
            "A_ONLY_REMOVED_BY_C",
        ):
            report[diagnostic_arm.lower()] = _cohort_summary(
                signals.filter(pl.col("arm") == diagnostic_arm)
            )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Research-only Wyckoff L3 A/B/C ablation")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--output-dir", type=Path, default=DATA_DIR / "research" / "wyckoff_l3_ablation_random10_20261119")
    parser.add_argument("--dates", default=",".join(DEFAULT_DATES), help="Comma-separated fixed signal dates")
    parser.add_argument("--allow-partial-outcomes", action="store_true",
                        help="Keep recent signal dates; unobserved forward horizons remain null")
    args = parser.parse_args()

    data_dir, output_dir = args.data_dir.resolve(), args.output_dir.resolve()
    dates = sorted({date.fromisoformat(value.strip()) for value in args.dates.split(",") if value.strip()})
    if not dates:
        raise SystemExit("No signal dates supplied")
    trading_dates = backtest._load_trading_dates(data_dir)
    try:
        last_index, outcome_maturity = _outcome_window(
            dates, trading_dates, allow_partial=args.allow_partial_outcomes,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    prices = backtest._load_prices(data_dir, dates[0], trading_dates[last_index])
    repo = KlineRepository(DataStore(data_dir))
    benchmark_prices = repo.get_index_daily(
        "000001.SH", dates[0], trading_dates[last_index], columns=["date", "open", "close"]
    )
    engine = StrategyEngine(strategy_dirs=backtest._strategy_dirs(data_dir))
    strategy = engine.get("wyckoff_funnel")
    strategy.wyckoff_config.sector_source = "tdx"
    overrides = strategy_config.load_override(data_dir, "wyckoff_funnel")
    run_config = {"wyckoff_config": vars(strategy.wyckoff_config).copy(),
                  "basic_filter": dict(strategy.basic_filter or {}), "overrides": overrides}
    screener = ScreenerService(repo)
    candidate_counts: dict[str, Any] = {}
    signal_rows: list[dict[str, Any]] = []
    started = time.perf_counter()

    for ordinal, as_of in enumerate(dates, start=1):
        context = screener.build_strategy_context(
            engine,
            as_of,
            ["wyckoff_funnel"],
            overrides_map={"wyckoff_funnel": overrides},
        )
        market = context.market if isinstance(context.market, dict) else {}
        current = context.current if context.current is not None else pl.DataFrame()
        partitions = context.history.partition_by("symbol", as_dict=True, maintain_order=True)
        df_map = {
            str(key[0] if isinstance(key, tuple) else key): frame.drop("symbol").to_pandas()
            for key, frame in partitions.items()
        }
        symbols = list(df_map)
        basic_filter = dict(getattr(strategy, "basic_filter", {}) or {})
        if overrides.get("basic_filter"):
            basic_filter.update(overrides["basic_filter"])
        filter_applied = bool(basic_filter and basic_filter.get("enabled", True) and not current.is_empty())
        basic_symbols = (
            set(engine._apply_basic_filter(current, basic_filter).get_column("symbol").drop_nulls().cast(pl.Utf8).to_list())
            if filter_applied
            else set(symbols)
        )
        funnel = run_funnel(
            symbols,
            df_map,
            benchmark=market["wyckoff_benchmark"].to_pandas(),
            name_map=engine._wyckoff_string_map(current, "name"),
            market_cap_map=engine._wyckoff_float_map(current, "total_market_cap", divisor=1e8),
            sector_map=market.get("wyckoff_sector_map") or {},
            concept_map=market.get("wyckoff_concept_map") or {},
            hot_concepts=market.get("wyckoff_hot_concepts") or [],
            cfg=strategy.wyckoff_config,
        )
        l3 = evaluate_layer3_sector_resonance(
            funnel.layer2_symbols,
            market.get("wyckoff_sector_map") or {},
            strategy.wyckoff_config,
            base_symbols=funnel.layer1_symbols,
            df_map=df_map,
            concept_map=market.get("wyckoff_concept_map") or {},
            hot_concepts=market.get("wyckoff_hot_concepts") or [],
        )
        strengths = _symbol_strength(funnel.layer2_symbols, df_map)
        variants = select_variants(
            l2_symbols=funnel.layer2_symbols,
            basic_symbols=basic_symbols,
            l3_result=l3,
            strength=strengths,
            channels=funnel.channel_map,
            independent_min=strategy.wyckoff_config.l3_leader_strength_min,
        )
        union = sorted(set().union(*(set(value) for value in variants.values())))
        ranking_repo = _ranking_repo_for_history(repo, context.history)
        context_rows = rank_tdx_wyckoff_candidates(
            ranking_repo,
            as_of=as_of,
            candidates=[{"symbol": symbol, "wyckoff_channel": funnel.channel_map.get(symbol, "")} for symbol in union],
        )
        rank_by_symbol = {str(row.get("symbol")): row for row in context_rows}
        rank_status_counts: dict[str, int] = {}
        rank_reason_counts: dict[str, int] = {}
        for row in context_rows:
            status = str(row.get("ranking_status") or "unknown")
            rank_status_counts[status] = rank_status_counts.get(status, 0) + 1
            reason = str(row.get("ranking_unavailable_reason") or "available")
            rank_reason_counts[reason] = rank_reason_counts.get(reason, 0) + 1
        day_counts = {
            "universe": len(symbols),
            "L1": len(funnel.layer1_symbols),
            "L2": len(funnel.layer2_symbols),
            "A_before_basic": len(l3.survivors),
            "A_after_basic": len(variants["A_CURRENT"]),
            "B_after_basic": len(variants["B_NO_L3_HARD_GATE"]),
            "C_after_basic": len(variants["C_RESONANCE_PLUS_STRICT_RESCUE"]),
            "L3_rejected_high_strength": sum(
                strength >= strategy.wyckoff_config.l3_leader_strength_min
                for symbol, strength in strengths.items()
                if symbol in basic_symbols and l3.paths.get(symbol) == "rejected"
            ),
            "A_removed_by_C_stricter_rescue": len(set(variants["A_CURRENT"]) - set(variants["C_RESONANCE_PLUS_STRICT_RESCUE"])),
            "ranking_status": rank_status_counts,
            "sector_rs_score_status": rank_reason_counts,
        }
        candidate_counts[as_of.isoformat()] = day_counts
        for arm, arm_symbols in variants.items():
            ranked = _rank([
                {
                    **dict(rank_by_symbol.get(symbol, {"symbol": symbol})),
                    "symbol": symbol,
                    "l3_strength": strengths.get(symbol),
                }
                for symbol in arm_symbols
            ])
            for row in ranked:
                symbol = str(row["symbol"])
                signal_rows.append({
                    "arm": arm,
                    "signal_date": as_of,
                    "symbol": symbol,
                    "research_candidate_rank": row["research_candidate_rank"],
                    "research_candidate_score": strengths.get(symbol),
                    "sector_rs_research_score": row.get("strength_score"),
                    "sector_rs_research_status": row.get("ranking_status", "unknown"),
                    "l3_strength": strengths.get(symbol),
                    "wyckoff_channel": funnel.channel_map.get(symbol, ""),
                    "l3_path": l3.paths.get(symbol, "unknown"),
                })
        rejected = [
            symbol for symbol in funnel.layer2_symbols
            if symbol in basic_symbols
            and l3.paths.get(symbol) == "rejected"
            and strengths.get(symbol, 0.0) >= strategy.wyckoff_config.l3_leader_strength_min
        ]
        a_set = set(variants["A_CURRENT"])
        c_set = set(variants["C_RESONANCE_PLUS_STRICT_RESCUE"])
        independent_only = sorted(
            symbol for symbol in a_set
            if l3.paths.get(symbol) == "strict_leader_strength"
        )
        resonance_only = sorted(
            symbol for symbol in a_set
            if l3.paths.get(symbol) in {"strict_top_sector", "strict_kept_sector_strength", "strict_hot_sector_strength"}
        )
        for arm, cohort_symbols in (
            ("A_REJECTED_HIGH_STRENGTH", rejected),
            ("A_INDEPENDENT_ONLY", independent_only),
            ("A_RESONANCE_ONLY", resonance_only),
            ("A_ONLY_REMOVED_BY_C", sorted(a_set - c_set)),
        ):
            for index, symbol in enumerate(cohort_symbols, start=1):
                rank_row = rank_by_symbol.get(symbol, {})
                signal_rows.append({
                    "arm": arm,
                    "signal_date": as_of,
                    "symbol": symbol,
                    "research_candidate_rank": index,
                    "research_candidate_score": strengths.get(symbol),
                    "sector_rs_research_score": rank_row.get("strength_score"),
                    "sector_rs_research_status": rank_row.get("ranking_status", "unknown"),
                    "l3_strength": strengths.get(symbol),
                    "wyckoff_channel": funnel.channel_map.get(symbol, ""),
                    "l3_path": l3.paths.get(symbol, "rejected"),
                })
        _json_write(output_dir / "progress.json", {
            "status": "running",
            "signal_dates": [value.isoformat() for value in dates],
            "completed_dates": ordinal,
            "current_date": as_of.isoformat(),
            "elapsed_seconds": round(time.perf_counter() - started, 2),
            "candidate_counts_by_date": candidate_counts,
        })
        print(f"[{ordinal}/{len(dates)}] {as_of}: {day_counts}", flush=True)

    raw = pl.DataFrame(signal_rows, infer_schema_length=None) if signal_rows else pl.DataFrame()
    if not raw.is_empty():
        previous_horizons = backtest.HORIZONS
        backtest.HORIZONS = HORIZONS
        try:
            signals = backtest._attach_forward_returns(raw, prices, trading_dates, benchmark_prices)
        finally:
            backtest.HORIZONS = previous_horizons
    else:
        signals = raw
    signals_path = output_dir / "signals.parquet"
    output_dir.mkdir(parents=True, exist_ok=True)
    signals.write_parquet(signals_path)
    report = _summarize(signals, candidate_counts)
    report["signal_dates"] = [value.isoformat() for value in dates]
    report["outcome_maturity"] = outcome_maturity
    report["run_config"] = run_config
    report["artifacts"] = {"signals_parquet": str(signals_path.resolve())}
    report_path = output_dir / "report.json"
    _json_write(report_path, report)
    _json_write(output_dir / "progress.json", {
        "status": "complete",
        "signal_dates": [value.isoformat() for value in dates],
        "completed_dates": len(dates),
        "elapsed_seconds": round(time.perf_counter() - started, 2),
        "report": str(report_path.resolve()),
    })
    print(json.dumps({"report": str(report_path), "arms": report["arms"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
