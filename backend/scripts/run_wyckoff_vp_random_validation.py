"""Frozen random-date VP cohort validation over existing Wyckoff candidates.

Research only: no screening rerun, market-data download, production archive
write, new VP threshold, or Top-N candidate truncation. Daily checkpoints allow
resuming the same source/configuration without recomputing finished dates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import time
from datetime import date
from pathlib import Path

import polars as pl

from app.services.right_side_candidates import risk_route
from app.services.volume_profile import VolumeProfileService
from app.tickflow.repository import DataStore, KlineRepository
from scripts.run_volume_profile_context_validation import _one_date

HORIZONS = (3, 5, 10, 20)
BUCKETS = ("LOW", "MEDIUM", "HIGH", "EXTREME", "UNKNOWN")


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def select_dates(frame: pl.DataFrame, *, count: int, seed: int) -> list[date]:
    """Use presence of candidates only, never VP quality or future returns."""
    eligible = sorted(frame.get_column("signal_date").unique().to_list())
    if count < 1 or count > len(eligible):
        raise ValueError(f"Need {count} nonempty dates; source has {len(eligible)}")
    return sorted(random.Random(seed).sample(eligible, count))


def route_frame(frame: pl.DataFrame) -> pl.DataFrame:
    output = []
    for row in frame.iter_rows(named=True):
        complete = all(
            row.get(f"{prefix}_quality") == "FULL"
            and row.get(f"{prefix}_data_granularity") == "MINUTE_1M"
            and row.get(f"{prefix}_fallback_used") is False
            for prefix in ("vp20", "vp60")
        )
        bucket, score = risk_route(
            row.get("vp20_extension"), row.get("vp60_extension"),
            position20=row.get("vp20_position"), position60=row.get("vp60_position"),
            complete=complete,
        )
        output.append({**row, "vp_full_pair": complete, "vp_risk_bucket": bucket, "vp_risk_score": score})
    return pl.DataFrame(output, infer_schema_length=None)


def metric(frame: pl.DataFrame, column: str) -> dict:
    valid = frame.filter(pl.col(column).is_not_null() & pl.col(column).is_finite())
    values = valid.get_column(column)
    if not len(values):
        return {"count": 0, "signal_days": 0, "day_equal_mean": None, "mean": None,
                "median": None, "positive_rate": None, "p10": None, "worst_decile_mean": None}
    cutoff = float(values.quantile(0.1, interpolation="linear"))
    return {
        "count": len(values), "signal_days": valid["signal_date"].n_unique(),
        "day_equal_mean": valid.group_by("signal_date").agg(pl.col(column).mean())[column].mean(),
        "mean": values.mean(), "median": values.median(),
        "positive_rate": (values > 0).mean(), "p10": cutoff,
        "worst_decile_mean": values.filter(values <= cutoff).mean(),
    }


def cohort_summary(frame: pl.DataFrame) -> dict:
    return {
        "rows": frame.height, "unique_symbols": frame["symbol"].n_unique(),
        "signal_days": frame["signal_date"].n_unique(),
        "horizons": {
            f"T+{h}": {kind: metric(frame, f"{kind}_{h}d") for kind in ("return", "excess_return", "mae", "mfe")}
            for h in HORIZONS
        },
    }


def paired_comparison(frame: pl.DataFrame, horizon: int) -> dict:
    """Compare equal-weight daily signal baskets on their common FULL pool.

    This is not a capital-account simulation. A retained-empty day is cash;
    a selected basket with missing outcome prices is unknown, never cash.
    """
    rows = []
    for (day,), daily in frame.partition_by("signal_date", as_dict=True).items():
        kept = daily.filter(pl.col("vp_risk_bucket").is_in(["LOW", "MEDIUM"]))
        base = metric(daily, f"return_{horizon}d")
        retained = metric(kept, f"return_{horizon}d")
        eligible = daily[f"_exit_date_{horizon}d"].is_not_null().any()
        kept_mean = retained["mean"] if kept.height else (0.0 if eligible else None)
        rows.append({
            "signal_date": str(day), "full_rows": daily.height, "retained_rows": kept.height,
            "baseline_return": base["mean"], "retained_return_or_cash": kept_mean,
            "difference": kept_mean - base["mean"] if kept_mean is not None and base["mean"] is not None else None,
            "baseline_valid_outcomes": base["count"], "retained_valid_outcomes": retained["count"],
        })
    valid = [row for row in rows if row["difference"] is not None]
    big_winners = frame.filter(pl.col(f"return_{horizon}d") >= 0.10)
    kept_winners = big_winners.filter(pl.col("vp_risk_bucket").is_in(["LOW", "MEDIUM"]))
    return {
        "paired_dates": len(valid), "filter_better_dates": sum(row["difference"] > 0 for row in valid),
        "day_equal_difference": sum(row["difference"] for row in valid) / len(valid) if valid else None,
        "winners_at_least_10pct": big_winners.height, "retained_winners_at_least_10pct": kept_winners.height,
        "winner_retention": kept_winners.height / big_winners.height if big_winners.height else None,
        "by_date": sorted(rows, key=lambda row: row["signal_date"]),
    }


def summarize(frame: pl.DataFrame, manifest: dict) -> dict:
    full = frame.filter(pl.col("vp_full_pair"))
    kept = full.filter(pl.col("vp_risk_bucket").is_in(["LOW", "MEDIUM"]))
    groups = {"ALL_CANDIDATES": frame, "FULL_BASELINE": full, "FULL_LOW_MEDIUM": kept,
              "FULL_HIGH_EXTREME": full.filter(pl.col("vp_risk_bucket").is_in(["HIGH", "EXTREME"]))}
    groups.update({bucket: frame.filter(pl.col("vp_risk_bucket") == bucket) for bucket in BUCKETS})
    controls = {}
    # Fixed thirds of the existing same-date Sector/RS research score are
    # descriptive controls, not new candidate selection or optimized cutoffs.
    scored = full.filter(pl.col("sector_rs_research_score").is_not_null())
    if scored.height:
        scored = scored.with_columns(
            pl.col("sector_rs_research_score").rank(method="average").over("signal_date").alias("_rs_rank"),
            pl.len().over("signal_date").alias("_rs_count"),
        ).with_columns(
            (((pl.col("_rs_rank") - 1) / pl.max_horizontal(pl.col("_rs_count") - 1, pl.lit(1)) * 3)
             .floor().clip(0, 2).cast(pl.Int64)).alias("_rs_third")
        )
        for third in range(3):
            subset = scored.filter(pl.col("_rs_third") == third)
            controls[str(third)] = {
                "baseline": cohort_summary(subset),
                "low_medium": cohort_summary(subset.filter(pl.col("vp_risk_bucket").is_in(["LOW", "MEDIUM"]))),
            }
    return {
        "status": "complete", "research_only": True, "primary_horizon": "T+5",
        "selection": manifest, "candidate_count": frame.height,
        "full_pair_count": full.height, "full_pair_coverage": full.height / frame.height,
        "retained_fraction_of_full": kept.height / full.height if full.height else None,
        "cohorts": {name: cohort_summary(group) for name, group in groups.items()},
        "paired_filter_comparison": {f"T+{h}": paired_comparison(full, h) for h in HORIZONS},
        "sector_rs_score_thirds": controls,
        "unknown_sector_rs_rows_in_full": full.height - scored.height,
        "outcome_maturity": {f"T+{h}": {
            "mature_signal_days": frame.filter(pl.col(f"_exit_date_{h}d").is_not_null())["signal_date"].n_unique(),
            "valid_return_rows": frame[f"return_{h}d"].is_not_null().sum(),
        } for h in HORIZONS},
        "limitations": [
            "Exploratory subset of already studied dates; not an independent holdout.",
            "Next-session open to signal T+N close; gross descriptive cohort returns only.",
            "No fees, slippage, price-limit/suspension fill model or capital-account simulation.",
            "Individual MAE is not portfolio maximum drawdown. Overlapping observations are dependent.",
            "VP uses existing production FULL quality threshold, not necessarily 100% minute coverage.",
            "Candidate membership is frozen from prior A_CURRENT; no Top-N gate or production scoring change.",
            "RangeVP omitted because source has no as-of-confirmed range metadata.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--seed", type=int, default=20261122)
    args = parser.parse_args()
    source_path, output = args.source.resolve(), args.output_dir.resolve()
    source = pl.read_parquet(source_path).filter(pl.col("arm") == "A_CURRENT")
    if source.select(pl.struct("signal_date", "symbol").n_unique()).item() != source.height:
        raise ValueError("Duplicate A_CURRENT stock/date observations")
    dates = select_dates(source, count=args.count, seed=args.seed)
    source = source.filter(pl.col("signal_date").is_in(dates))
    implementation = Path(__file__).resolve().parents[1]
    source_report = json.loads((source_path.parent / "report.json").read_text(encoding="utf-8"))
    manifest = {
        "seed": args.seed, "sampling_rule": "sorted(Random(seed).sample(sorted(nonempty A_CURRENT dates), count))",
        "source": str(source_path), "source_sha256": _sha(source_path),
        "source_pool_dates": [str(d) for d in sorted(pl.read_parquet(source_path).filter(pl.col("arm") == "A_CURRENT")["signal_date"].unique().to_list())],
        "selected_dates": [str(day) for day in dates], "candidate_count": source.height,
        "candidates_by_date": {str(day): source.filter(pl.col("signal_date") == day).height for day in dates},
        "source_run_config": source_report.get("run_config"),
        "source_execution": source_report.get("execution"),
        "primary_horizon": "T+5", "vp_rule": "existing production risk_route; LOW/MEDIUM retained; no new thresholds",
        "no_candidate_top_n": True, "code_sha256": {
            name: _sha(implementation / name) for name in (
                "app/services/volume_profile.py", "app/services/right_side_candidates.py",
                "scripts/run_volume_profile_context_validation.py", "scripts/run_wyckoff_vp_random_validation.py",
            )
        },
    }
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / "selection.json"
    if manifest_path.exists() and json.loads(manifest_path.read_text(encoding="utf-8")) != manifest:
        raise ValueError("Existing selection/configuration differs; use a new output directory")
    _write(manifest_path, manifest)
    repo = KlineRepository(DataStore(args.data_dir.resolve()))
    service = VolumeProfileService(repo)
    started = time.perf_counter()
    completed = []
    for index, day in enumerate(dates):
        path = output / f"signal_date={day}.parquet"
        daily = source.filter(pl.col("signal_date") == day).with_columns(
            pl.lit(None, dtype=pl.Date).alias("wyckoff_range_start"),
            pl.lit(None, dtype=pl.Date).alias("wyckoff_range_confirmed_at"),
        ).sort("symbol")
        def progress(stage: str, *, date_index=index, signal_day=day, date_count=daily.height, **extra) -> None:
            _write(output / "progress.json", {
                "status": "running", "completed_dates": date_index, "total_dates": len(dates),
                "signal_date": str(signal_day), "stage": stage, "date_candidates": date_count,
                "elapsed_seconds": round(time.perf_counter() - started, 2), **extra,
            })
        if path.exists():
            enriched = pl.read_parquet(path)
            if set(enriched["symbol"]) != set(daily["symbol"]) or enriched.height != daily.height:
                raise ValueError(f"Checkpoint candidates mismatch: {day}")
        else:
            progress("preloading")
            context = service.prepare_batch_context(
                symbols=daily["symbol"].to_list(), as_of=day,
                on_minute_partition=lambda done, total: progress("preloading", minute_partitions=done, total_minute_partitions=total),
            )
            if any(value > day for value in context.requested_minute_dates):
                raise AssertionError("Future minute date in VP context")
            progress("building_profiles")
            enriched = route_frame(_one_date(
                service, context, daily,
                on_progress=lambda done, total, _day: progress("building_profiles", completed_candidates=done, total_candidates=total),
            ))
            temporary = path.with_suffix(".tmp.parquet")
            enriched.write_parquet(temporary)
            temporary.replace(path)
            del context
        completed.append(enriched)
        print(f"[{index + 1}/{len(dates)}] {day}: candidates={enriched.height} FULL={enriched['vp_full_pair'].sum()}", flush=True)
    frame = pl.concat(completed, how="diagonal_relaxed")
    frame.write_parquet(output / "observations.parquet")
    _write(output / "report.json", summarize(frame, manifest))
    _write(output / "progress.json", {"status": "complete", "completed_dates": len(dates),
        "total_dates": len(dates), "candidate_count": frame.height,
        "elapsed_seconds": round(time.perf_counter() - started, 2), "report": str(output / "report.json")})


if __name__ == "__main__":
    main()
