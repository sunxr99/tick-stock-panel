"""Application service for refreshing the local TDX 88-board snapshot window."""
from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from app import secrets_store
from app.data_providers.pytdx_boards import PytdxBoardProvider
from app.services.pytdx_board_capture import capture_today_boards
from scripts.pull_tdx_board_history import (
    RECENT_DAILY_SESSIONS,
    publish_industry_snapshot,
    pull,
    pull_all_history,
    pull_industry_snapshot,
)

TdxProgress = Callable[[str, int, str], None]


def pull_direct_tdx_boards(
    data_dir: Path, *, on_progress: TdxProgress | None = None,
) -> dict[str, Any]:
    """Capture and publish today's complete 881 industry snapshot from direct TDX data."""
    if on_progress is not None:
        on_progress("sync_tdx", 5, "正在直连通达信采集 881 行业行情与成分…")
    metadata = capture_today_boards(
        data_dir, provider=PytdxBoardProvider(), full_881_members=True,
    )
    if metadata.get("index_881_status") != "complete":
        raise RuntimeError(
            "直连 TDX 881 快照未通过完整性校验: "
            f"{metadata.get('index_881_status', 'unknown')}"
        )
    return publish_pytdx_board_observation(
        data_dir, Path(str(metadata["output_dir"])), on_progress=on_progress,
    )


def publish_pytdx_board_observation(
    data_dir: Path, capture_dir: Path, *, on_progress: TdxProgress | None = None,
) -> dict[str, Any]:
    """Publish a previously captured, complete same-day 881 observation."""
    marker = capture_dir / "metadata.json"
    try:
        metadata = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"pytdx capture metadata is unavailable: {exc}") from exc
    if metadata.get("source") != "pytdx" or metadata.get("index_881_status") != "complete":
        raise RuntimeError("仅可发布完整校验通过的 pytdx 881 采集结果")

    trade_date = str(metadata["requested_trade_date"]).replace("-", "")
    directory = pl.read_parquet(capture_dir / "index_881_directory.parquet")
    daily = pl.read_parquet(capture_dir / "index_881_daily.parquet")
    members = pl.read_parquet(capture_dir / "index_881_members_current.parquet")
    counts = members.group_by("ts_code").agg(pl.col("con_code").n_unique().alias("idx_count"))
    index = directory.with_columns(
        pl.lit(trade_date).alias("trade_date"),
        pl.lit("行业板块").alias("idx_type"),
    ).join(counts, on="ts_code", how="left").with_columns(
        pl.col("idx_count").cast(pl.Int64),
        pl.lit(None, dtype=pl.Float64).alias("total_share"),
        pl.lit(None, dtype=pl.Float64).alias("float_share"),
        pl.lit(None, dtype=pl.Float64).alias("total_mv"),
        pl.lit(None, dtype=pl.Float64).alias("float_mv"),
    ).select(
        "ts_code", "trade_date", "name", "idx_type", "idx_count",
        "total_share", "float_share", "total_mv", "float_mv",
    )
    # TDX reports volume in lots and amount in CNY; the shared TDX fact schema
    # follows Tushare's shares and 10k-CNY units.
    daily = daily.with_columns(
        pl.col("vol").cast(pl.Float64) * 100.0,
        pl.col("amount").cast(pl.Float64) / 10_000.0,
        pl.lit(None, dtype=pl.Float64).alias("turnover_rate"),
        pl.lit(None, dtype=pl.Float64).alias("change"),
        pl.lit(None, dtype=pl.Float64).alias("rise"),
        pl.lit(None, dtype=pl.Float64).alias("vol_ratio"),
        pl.lit(None, dtype=pl.Float64).alias("swing"),
    )
    members = members.with_columns(pl.lit(trade_date).alias("trade_date")).select(
        "ts_code", "trade_date", "con_code", "con_name",
    )

    if on_progress is not None:
        on_progress("sync_tdx", 92, "正在校验并发布 881 行业快照…")
    result = publish_industry_snapshot(
        output_dir=data_dir / "tdx_board_history_recent", trade_date=trade_date,
        index=index, daily=daily, members=members,
    )
    result.update({
        "tdx_source": "pytdx_direct",
        "tdx_observation_dir": str(capture_dir),
        "tdx_board_rows": int(metadata["index_881_count"]),
        "tdx_member_rows": int(metadata["index_881_member_rows"]),
        "tdx_capture_metadata": str(marker),
    })
    # Keep source provenance with the capture marker; the canonical facts are
    # already published via the same exact-date validation as Tushare snapshots.
    metadata["published_to_history"] = True
    metadata["published_trade_date"] = trade_date
    marker.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def pull_fine_tdx_industries(
    data_dir: Path, *, trade_date: date, on_progress: TdxProgress | None = None,
) -> dict[str, Any]:
    """Publish the verified exact-date industry subset independently of concepts."""
    token = secrets_store.get_tushare_token()
    if not token:
        raise RuntimeError("尚未配置 Tushare Token, 无法拉取 TDX 板块数据")
    return pull_industry_snapshot(
        token=token, output_dir=data_dir / "tdx_board_history_recent",
        trade_date=trade_date.strftime("%Y%m%d"), on_progress=on_progress,
    )


def pull_recent_tdx_boards(
    data_dir: Path,
    *,
    sessions: int = RECENT_DAILY_SESSIONS,
    source: str = "pytdx",
    on_progress: TdxProgress | None = None,
) -> dict[str, Any]:
    """Refresh the recent complete TDX sessions using the app's secure credential.

    The web application deliberately reads only the secure-store token.  An old
    shell ``TUSHARE_TOKEN`` must not override the token configured in Settings.
    """
    if source == "pytdx":
        return pull_direct_tdx_boards(data_dir, on_progress=on_progress)
    if source != "tushare":
        raise ValueError(f"不支持的 TDX 板块数据源: {source}")

    token = secrets_store.get_tushare_token()
    if not token:
        raise RuntimeError("尚未配置 Tushare Token, 无法拉取 TDX 板块数据")

    if on_progress is not None:
        on_progress("sync_tdx", 5, "正在通过 Tushare 中转查询最近完整 TDX 快照…")

    metadata = pull(
        token=token,
        output_dir=data_dir / "tdx_board_history_recent",
        sessions=max(1, sessions),
        on_progress=on_progress,
    )
    dates = list(metadata.get("trade_dates") or [])
    rows_by_date = dict(metadata.get("member_rows_by_date") or {})
    return {
        "tdx_trade_dates": dates,
        "tdx_latest_trade_date": dates[-1] if dates else None,
        "tdx_member_rows": sum(int(value) for value in rows_by_date.values()),
        "tdx_board_rows": int(metadata.get("index_rows") or 0),
    }


def pull_all_tdx_boards(data_dir: Path, *, on_progress: TdxProgress | None = None) -> dict[str, Any]:
    """Backfill all source TDX sessions, safely resuming from local snapshots."""
    token = secrets_store.get_tushare_token()
    if not token:
        raise RuntimeError("尚未配置 Tushare Token, 无法拉取 TDX 板块数据")
    return pull_all_history(
        token=token,
        output_dir=data_dir / "tdx_board_history_recent",
        on_progress=on_progress,
    )
