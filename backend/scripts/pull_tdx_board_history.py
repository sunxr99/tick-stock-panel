"""Download the latest five TDX 88-board sessions and member snapshots.

Credentials use ``TUSHARE_TOKEN`` or the application's local secure store.  The script writes a
separate point-in-time dataset and never changes the existing 东方财富、同花顺或申万
membership stores.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import polars as pl

_API_URL = "https://tuaremax.top"
_INDEX_FIELDS = "ts_code,trade_date,name,idx_type,idx_count,total_share,float_share,total_mv,float_mv"
_DAILY_FIELDS = "ts_code,trade_date,close,open,high,low,pre_close,change,pct_change,vol,amount,rise,vol_ratio,turnover_rate,swing,up_num,down_num,limit_up_num,limit_down_num,lu_days,3day,5day,10day,20day,60day,mtd,ytd,1year,pe,pb,float_mv,ab_total_mv,float_share,total_share,bm_buy_net,bm_buy_ratio,bm_net,bm_ratio"
_MEMBER_FIELDS = "ts_code,trade_date,con_code,con_name"
_PAGE_SIZE = 10_000
_INDEX_LIST_PAGE_SIZE = 1_000
_RETRIES = 5
_RESONANCE_INDUSTRY_PREFIXES = ("8810", "8811", "8812", "8813", "8814")
RECENT_DAILY_SESSIONS = 5
ProgressCallback = Callable[[str, int, str], None]


def _request(client: httpx.Client, *, token: str, api_name: str, params: dict[str, Any], fields: str) -> dict[str, Any]:
    last_error: Exception | None = None
    for attempt in range(_RETRIES):
        try:
            progress = ", ".join(f"{key}={value}" for key, value in params.items()) or "latest"
            print(f"TDX request {api_name} ({progress}), attempt {attempt + 1}/{_RETRIES}", flush=True)
            response = client.post(_API_URL, json={"api_name": api_name, "token": token, "params": params, "fields": fields})
            response.raise_for_status()
            payload = response.json()
            if int(payload.get("code", -1)) == 0:
                return payload.get("data") or {}
            raise RuntimeError(f"{api_name}: {payload.get('msg') or payload.get('message') or 'unknown Tushare error'}")
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            last_error = exc
            print(f"TDX request {api_name} failed: {exc}; retrying", flush=True)
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"{api_name} failed after {_RETRIES} attempts: {last_error}")


def _frame(data: dict[str, Any], fields: str) -> pl.DataFrame:
    columns = fields.split(",")
    got = list(data.get("fields") or [])
    if got != columns:
        raise RuntimeError(f"unexpected fields: expected {columns}, got {got}")
    items = list(data.get("items") or [])
    return pl.DataFrame(items, schema=columns, orient="row") if items else pl.DataFrame(schema={column: pl.Utf8 for column in columns})


def _write(frame: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    frame.write_parquet(temporary, compression="zstd")
    temporary.replace(path)


def _write_json(payload: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _upsert_day(path: Path, frame: pl.DataFrame, *, trade_date: str) -> pl.DataFrame:
    """Replace one date in a fact file while preserving the existing window."""
    if path.exists():
        existing = pl.read_parquet(path).filter(pl.col("trade_date").cast(pl.Utf8) != trade_date)
        frame = pl.concat([existing, frame], how="diagonal_relaxed")
    return frame.unique().sort(["trade_date", "ts_code"])


def _read_existing_fact(path: Path) -> pl.DataFrame:
    """Read an existing fact file, leaving a missing file as an empty frame."""
    return pl.read_parquet(path) if path.exists() else pl.DataFrame()


def _snapshot_issues(index: pl.DataFrame, daily: pl.DataFrame, members: pl.DataFrame, *, trade_date: str) -> list[str]:
    """Validate exact-date relationships, not merely file/date existence."""
    required = (
        (index, {"trade_date", "ts_code", "idx_type", "name", "idx_count"}),
        (daily, {"trade_date", "ts_code", "close"}),
        (members, set(_MEMBER_FIELDS.split(","))),
    )
    if any(frame.is_empty() or not columns.issubset(frame.columns) for frame, columns in required):
        return ["missing_rows_or_schema"]
    if any(frame.get_column("trade_date").cast(pl.Utf8).null_count() or
           set(frame.get_column("trade_date").cast(pl.Utf8)) != {trade_date}
           for frame, _ in required):
        return ["wrong_trade_date"]
    issues: list[str] = []
    for label, frame, keys in (("index", index, ["ts_code"]), ("daily", daily, ["ts_code"]),
                               ("member", members, ["ts_code", "con_code"])):
        if frame.select(keys).n_unique() != frame.height or any(
            frame.get_column(key).is_null().any() or frame.get_column(key).cast(pl.Utf8).str.strip_chars().eq("").any()
            for key in keys
        ):
            issues.append(f"invalid_{label}_keys")
    codes = set(index.get_column("ts_code"))
    if not _resonance_industry_codes(index, trade_date=trade_date):
        issues.append("missing_fine_industry_directory")
    if codes - set(daily.get_column("ts_code")):
        issues.append("missing_board_daily")
    # Date-only member dumps also include uncatalogued style indices (880xxx)
    # and non-88 indices. They are not evidence of a missing directory board.
    # Fine industries consumed by L3 must never be orphaned, however.
    member_boards = {str(code) for code in members.get_column("ts_code")
                     if str(code).startswith(_RESONANCE_INDUSTRY_PREFIXES)}
    if member_boards - codes:
        issues.append("member_board_missing_from_directory")
    expected = index.get_column("idx_count").cast(pl.Float64, strict=False)
    if expected.is_null().any() or (~expected.is_finite()).any() or (expected < 0).any() or (expected != expected.floor()).any():
        issues.append("invalid_declared_member_count")
    else:
        actual = dict(members.group_by("ts_code").agg(pl.col("con_code").n_unique()).iter_rows())
        if any(actual.get(str(code), 0) != count for code, count in zip(index.get_column("ts_code"), expected, strict=True)):
            issues.append("member_count_mismatch")
    close = daily.get_column("close").cast(pl.Float64, strict=False)
    if close.is_null().any() or (~close.is_finite()).any() or (close <= 0).any():
        issues.append("invalid_daily_close")
    return issues


def _require_complete_snapshot(index: pl.DataFrame, daily: pl.DataFrame, members: pl.DataFrame, *, trade_date: str) -> None:
    issues = _snapshot_issues(index, daily, members, trade_date=trade_date)
    if issues:
        raise RuntimeError(f"TDX {trade_date} 快照完整性校验失败: {', '.join(issues)}; 未发布该日数据")


def _complete_snapshot_dates(output_dir: Path) -> set[str]:
    """Only verified directory/daily/member snapshots qualify for resume skips."""
    index_path = output_dir / "tdx_index.parquet"
    daily_path = output_dir / "tdx_daily.parquet"
    if not index_path.exists() or not daily_path.exists():
        return set()
    try:
        index = pl.read_parquet(index_path)
        daily = pl.read_parquet(daily_path)
        index_dates = set(index.get_column("trade_date").cast(pl.Utf8))
        daily_dates = set(daily.get_column("trade_date").cast(pl.Utf8))
    except Exception as exc:
        raise RuntimeError(f"cannot safely inspect existing TDX facts: {exc}") from exc

    complete: set[str] = set()
    for trade_date in index_dates & daily_dates:
        current_index = index.filter(pl.col("trade_date").cast(pl.Utf8) == trade_date)
        if "snapshot_scope" in current_index.columns and current_index.filter(
            pl.col("snapshot_scope").is_not_null() & (pl.col("snapshot_scope") != "full")
        ).height:
            # Industry publication must never suppress a later full-snapshot retry.
            continue
        member_path = output_dir / "tdx_members" / f"trade_date={trade_date}" / "part.parquet"
        if not member_path.exists():
            continue
        try:
            members = pl.read_parquet(member_path)
            issues = _snapshot_issues(
                current_index,
                daily.filter(pl.col("trade_date").cast(pl.Utf8) == trade_date),
                members, trade_date=trade_date,
            )
            if not issues:
                complete.add(trade_date)
            else:
                print(f"TDX {trade_date}: 本地快照不完整, 将重新补齐 ({', '.join(issues)})", flush=True)
        except Exception as exc:
            raise RuntimeError(f"cannot safely inspect existing TDX member snapshot {trade_date}: {exc}") from exc
    return complete


def _merge_downloaded_days(existing: pl.DataFrame, downloaded: pl.DataFrame, *, trade_dates: list[str]) -> pl.DataFrame:
    """Replace only dates downloaded in this run while retaining every other local date."""
    if existing.is_empty() and downloaded.is_empty():
        return existing if existing.columns else downloaded
    if existing.is_empty():
        return downloaded.unique().sort(["trade_date", "ts_code"])
    if downloaded.is_empty():
        return existing.unique().sort(["trade_date", "ts_code"])
    retained = existing.filter(~pl.col("trade_date").cast(pl.Utf8).is_in(trade_dates))
    return pl.concat([retained, downloaded], how="diagonal_relaxed").unique().sort(["trade_date", "ts_code"])


def _resonance_industry_codes(index: pl.DataFrame, *, trade_date: str) -> list[str]:
    """Return the fine TDX industry boards used by the Wyckoff resonance stage."""
    return (
        index.filter(
            (pl.col("trade_date").cast(pl.Utf8) == trade_date)
            & (pl.col("idx_type") == "行业板块")
            & pl.col("ts_code").str.slice(0, 4).is_in(_RESONANCE_INDUSTRY_PREFIXES)
        )
        .select("ts_code")
        .unique()
        .sort("ts_code")
        .get_column("ts_code")
        .to_list()
    )


def publish_industry_snapshot(
    *, output_dir: Path, trade_date: str, index: pl.DataFrame,
    daily: pl.DataFrame, members: pl.DataFrame,
) -> dict[str, Any]:
    """Publish only validated fine industries; keep other categories unavailable.

    The scope travels with the directory rows, so a successful full download
    replaces it together with that date's facts. Existing full snapshots cannot
    be downgraded by an industry-only publication.
    """
    fine_index = index.filter(
        (pl.col("idx_type") == "行业板块")
        & pl.col("ts_code").str.slice(0, 4).is_in(_RESONANCE_INDUSTRY_PREFIXES)
    )
    codes = fine_index.get_column("ts_code").to_list()
    fine_daily = daily.filter(pl.col("ts_code").is_in(codes))
    # Retain orphan fine-industry rows for validation instead of hiding them.
    fine_members = members.filter(pl.col("ts_code").str.slice(0, 4).is_in(_RESONANCE_INDUSTRY_PREFIXES))
    _require_complete_snapshot(fine_index, fine_daily, fine_members, trade_date=trade_date)
    if trade_date in _complete_snapshot_dates(output_dir):
        return {"tdx_trade_dates": [trade_date], "tdx_latest_trade_date": trade_date,
                "tdx_snapshot_scope": "full", "kept_existing_full_snapshot": True}

    fine_index = fine_index.with_columns(pl.lit("fine_industry").alias("snapshot_scope"))
    combined_index = _upsert_day(output_dir / "tdx_index.parquet", fine_index, trade_date=trade_date)
    combined_daily = _upsert_day(output_dir / "tdx_daily.parquet", fine_daily, trade_date=trade_date)
    # Publish the directory last: readers cannot discover the new date until
    # both its daily data and its exact-date membership file are in place.
    _write(fine_members, output_dir / "tdx_members" / f"trade_date={trade_date}" / "part.parquet")
    _write(combined_daily, output_dir / "tdx_daily.parquet")
    _write(combined_index, output_dir / "tdx_index.parquet")
    return {
        "tdx_trade_dates": [trade_date], "tdx_latest_trade_date": trade_date,
        "tdx_snapshot_scope": "fine_industry", "tdx_member_rows": fine_members.height,
        "tdx_board_rows": fine_index.height,
        "tdx_unavailable_categories": ["concept", "style", "region"],
    }


def pull_industry_snapshot(
    *, token: str, output_dir: Path, trade_date: str,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Fetch every exact-date fine industry serially and publish after validation."""
    with httpx.Client(timeout=90.0) as client:
        index = _frame(_request(client, token=token, api_name="tdx_index", params={"trade_date": trade_date}, fields=_INDEX_FIELDS), _INDEX_FIELDS)
        daily = _frame(_request(client, token=token, api_name="tdx_daily", params={"trade_date": trade_date}, fields=_DAILY_FIELDS), _DAILY_FIELDS)
        codes = _resonance_industry_codes(index, trade_date=trade_date)
        pages: list[pl.DataFrame] = []
        for number, code in enumerate(codes, 1):
            data = _request(client, token=token, api_name="tdx_member", params={"trade_date": trade_date, "ts_code": code}, fields=_MEMBER_FIELDS)
            pages.append(_frame(data, _MEMBER_FIELDS))
            if on_progress is not None:
                on_progress("sync_tdx", 10 + int(number / len(codes) * 80), f"核验细分行业 {number}/{len(codes)}: {code}")
            time.sleep(0.1)
    members = pl.concat(pages, how="vertical") if pages else _frame({}, _MEMBER_FIELDS)
    if on_progress is not None:
        on_progress("sync_tdx", 92, "正在独立发布已校验的细分行业…")
    return publish_industry_snapshot(
        output_dir=output_dir, trade_date=trade_date, index=index, daily=daily, members=members,
    )


def _member_snapshot(
    client: httpx.Client,
    *,
    token: str,
    trade_date: str,
    resonance_industry_codes: list[str],
    on_page: Callable[[int], None] | None = None,
) -> pl.DataFrame:
    pages: list[pl.DataFrame] = []
    seen_keys: set[tuple[str, str]] = set()
    offset = 0
    while True:
        data = _request(client, token=token, api_name="tdx_member", params={"trade_date": trade_date, "limit": _PAGE_SIZE, "offset": offset}, fields=_MEMBER_FIELDS)
        page = _frame(data, _MEMBER_FIELDS)
        if page.is_empty():
            break
        page_keys = {
            (str(ts_code), str(con_code))
            for ts_code, con_code in page.select(["ts_code", "con_code"]).iter_rows()
        }
        # The compatible Tushare proxy can cap pages at 3,000 rows while
        # incorrectly returning has_more=false. Continue until an empty page;
        # stop safely if an upstream implementation ignores offset and repeats
        # an already seen page.
        if page_keys.issubset(seen_keys):
            break
        seen_keys.update(page_keys)
        pages.append(page)
        print(f"TDX {trade_date}: member page offset={offset}, rows={page.height}", flush=True)
        if on_page is not None:
            on_page(sum(item.height for item in pages))
        offset += page.height
        time.sleep(0.1)
    # Tushare documents tdx_member as a per-board API (at most 3,000 rows per
    # call).  The date-only response from compatible proxies contains 880xxx
    # boards but can omit the 8810--8814 fine industries needed by Wyckoff L3.
    # Request those codes one by one, serially: the proxy may return an empty
    # success response when these requests are concurrent.
    for board_code in resonance_industry_codes:
        data = _request(
            client,
            token=token,
            api_name="tdx_member",
            params={"trade_date": trade_date, "ts_code": board_code},
            fields=_MEMBER_FIELDS,
        )
        page = _frame(data, _MEMBER_FIELDS)
        print(f"TDX {trade_date}: member board={board_code}, rows={page.height}", flush=True)
        if not page.is_empty():
            pages.append(page)
            if on_page is not None:
                on_page(sum(item.height for item in pages))
        time.sleep(0.1)
    if not pages:
        return pl.DataFrame(schema={column: pl.Utf8 for column in _MEMBER_FIELDS.split(",")})
    return pl.concat(pages, how="vertical").filter(pl.col("trade_date") == trade_date).unique().sort(["ts_code", "con_code"])


def pull(
    *,
    token: str,
    output_dir: Path,
    sessions: int = RECENT_DAILY_SESSIONS,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    output_dir = output_dir.resolve()
    existing_index = _read_existing_fact(output_dir / "tdx_index.parquet")
    existing_daily = _read_existing_fact(output_dir / "tdx_daily.parquet")
    existing_dates = _complete_snapshot_dates(output_dir)
    with httpx.Client(timeout=90.0) as client:
        if on_progress is not None:
            on_progress("sync_tdx", 8, "正在读取 TDX 可用交易日…")
        all_index = _frame(_request(client, token=token, api_name="tdx_index", params={}, fields=_INDEX_FIELDS), _INDEX_FIELDS)
        candidate_dates = all_index.get_column("trade_date").cast(pl.Utf8).unique().sort(descending=True).to_list()
        daily_frames = []
        index_frames = []
        completed: list[str] = []
        downloaded_dates: list[str] = []
        member_rows: dict[str, int] = {}
        skipped_existing: list[str] = []
        skipped_without_members: list[str] = []
        for trade_date in candidate_dates:
            current = len(completed) + 1

            if trade_date in existing_dates:
                completed.append(trade_date)
                skipped_existing.append(trade_date)
                member_path = output_dir / "tdx_members" / f"trade_date={trade_date}" / "part.parquet"
                member_rows[trade_date] = pl.scan_parquet(member_path).select(pl.len()).collect().item()
                print(f"TDX {trade_date}: existing complete snapshot kept; skipping download", flush=True)
                if on_progress is not None:
                    on_progress(
                        "sync_tdx",
                        10 + int((len(completed) / max(sessions, 1)) * 80),
                        f"{trade_date} 本地快照完整性校验通过, 跳过拉取",
                    )
                if len(completed) >= sessions:
                    break
                continue

            def _on_member_page(rows: int, current_date: str = trade_date) -> None:
                if on_progress is not None:
                    on_progress(
                        "sync_tdx",
                        10 + int((len(completed) / max(sessions, 1)) * 80),
                        f"正在拉取 {current_date} 板块成员… {rows:,} 条",
                    )

            if on_progress is not None:
                on_progress("sync_tdx", 10 + int((len(completed) / max(sessions, 1)) * 80), f"正在拉取第 {current}/{sessions} 个完整快照…")
            # The latest multi-date response can end halfway through a date
            # (e.g. 391/609 boards on 2026-11-19). Fetch that date explicitly.
            index = _frame(_request(client, token=token, api_name="tdx_index", params={"trade_date": trade_date}, fields=_INDEX_FIELDS), _INDEX_FIELDS)
            daily = _frame(_request(client, token=token, api_name="tdx_daily", params={"trade_date": trade_date}, fields=_DAILY_FIELDS), _DAILY_FIELDS)
            members = _member_snapshot(
                client,
                token=token,
                trade_date=trade_date,
                resonance_industry_codes=_resonance_industry_codes(index, trade_date=trade_date),
                on_page=_on_member_page,
            )
            if members.is_empty():
                skipped_without_members.append(trade_date)
                print(f"TDX {trade_date}: skipped because its member snapshot is not published", flush=True)
                continue
            _require_complete_snapshot(index, daily, members, trade_date=trade_date)
            index_frames.append(index)
            daily_frames.append(daily)
            _write(members, output_dir / "tdx_members" / f"trade_date={trade_date}" / "part.parquet")
            completed.append(trade_date)
            downloaded_dates.append(trade_date)
            member_rows[trade_date] = members.height
            print(f"TDX {trade_date}: boards={daily.height}, members={members.height}", flush=True)
            if on_progress is not None:
                on_progress("sync_tdx", 10 + int((len(completed) / max(sessions, 1)) * 80), f"已完成 {trade_date}, 成员 {members.height:,} 条")
            if len(completed) >= sessions:
                break
            time.sleep(0.1)
    completed.sort()
    if downloaded_dates and on_progress is not None:
        on_progress("sync_tdx", 92, "正在写入本地 TDX 板块快照…")
    downloaded_index = pl.concat(index_frames, how="vertical") if index_frames else pl.DataFrame()
    downloaded_daily = pl.concat(daily_frames, how="vertical") if daily_frames else pl.DataFrame()
    index = _merge_downloaded_days(existing_index, downloaded_index, trade_dates=downloaded_dates)
    daily = _merge_downloaded_days(existing_daily, downloaded_daily, trade_dates=downloaded_dates)
    if downloaded_dates:
        _write(index, output_dir / "tdx_index.parquet")
        _write(daily, output_dir / "tdx_daily.parquet")
    metadata = {
        "source": "tushare_tdx_index_tdx_daily_tdx_member",
        "requested_sessions": sessions,
        "trade_dates": completed,
        "index_rows": index.height,
        "daily_rows": daily.height,
        "member_rows_by_date": member_rows,
        "skipped_existing_trade_dates": skipped_existing,
        "skipped_without_members": skipped_without_members,
        "member_storage": "tdx_members/trade_date=<YYYYMMDD>/part.parquet",
        "point_in_time_key": "trade_date + ts_code + con_code",
        "note": "TDX categories are flat: concept, industry, style, and region; no level hierarchy is inferred.",
    }
    if downloaded_dates:
        _write_json(metadata, output_dir / "metadata.json")
    if on_progress is not None:
        on_progress("sync_tdx", 98, "TDX 板块快照已写入, 正在刷新数据画像…")
    return metadata


def available_trade_dates(*, token: str, on_progress: ProgressCallback | None = None) -> list[str]:
    """List every source date, following the proxy's paginated index response."""
    dates: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    offset = 0
    with httpx.Client(timeout=90.0) as client:
        while True:
            page = _frame(
                _request(
                    client,
                    token=token,
                    api_name="tdx_index",
                    params={"limit": _INDEX_LIST_PAGE_SIZE, "offset": offset},
                    fields=_INDEX_FIELDS,
                ),
                _INDEX_FIELDS,
            )
            if page.is_empty():
                break
            keys = {
                (str(trade_date), str(ts_code))
                for trade_date, ts_code in page.select(["trade_date", "ts_code"]).iter_rows()
            }
            if keys.issubset(seen_keys):
                break
            seen_keys.update(keys)
            dates.update(str(value) for value in page.get_column("trade_date").cast(pl.Utf8))
            offset += page.height
            if on_progress is not None:
                on_progress("discover_tdx_full", 5, f"正在读取 TDX 可用交易日… 已发现 {len(dates)} 日")
            if page.height < _INDEX_LIST_PAGE_SIZE:
                break
            time.sleep(0.1)
    return sorted(dates)


def pull_all_history(
    *, token: str, output_dir: Path, on_progress: ProgressCallback | None = None
) -> dict[str, Any]:
    """Backfill every available TDX date, resuming from complete local snapshots.

    One date is persisted before the next begins.  An interrupted run therefore
    resumes safely by skipping dates that already have all three local facts.
    """
    output_dir = output_dir.resolve()
    dates = available_trade_dates(token=token, on_progress=on_progress)
    existing = _complete_snapshot_dates(output_dir)
    pending = [trade_date for trade_date in dates if trade_date not in existing]
    completed: list[str] = []
    for position, trade_date in enumerate(pending, start=1):
        if on_progress is not None:
            pct = 5 + int(((position - 1) / max(len(pending), 1)) * 90)
            on_progress("sync_tdx_full", pct, f"正在拉取第 {position}/{len(pending)} 个交易日: {trade_date}")
        backfill_trade_dates(token=token, output_dir=output_dir, trade_dates=[trade_date])
        completed.append(trade_date)
        if on_progress is not None:
            pct = 5 + int((position / max(len(pending), 1)) * 90)
            on_progress("sync_tdx_full", pct, f"已完成 {trade_date} ({position}/{len(pending)})")
    if on_progress is not None:
        on_progress("sync_tdx_full", 98, "TDX 全量历史拉取完成, 正在刷新数据画像…")
    return {
        "available_trade_dates": dates,
        "downloaded_trade_dates": completed,
        "skipped_existing_trade_dates": sorted(set(dates) & existing),
        "total_dates": len(dates),
        "downloaded_dates": len(completed),
    }


def refresh_trade_date(
    *, token: str, output_dir: Path, trade_date: str, sessions: int = RECENT_DAILY_SESSIONS
) -> dict[str, Any]:
    """Fetch a newly published session without redownloading prior snapshots."""
    output_dir = output_dir.resolve()
    with httpx.Client(timeout=90.0) as client:
        index = _frame(_request(client, token=token, api_name="tdx_index", params={"trade_date": trade_date}, fields=_INDEX_FIELDS), _INDEX_FIELDS)
        daily = _frame(_request(client, token=token, api_name="tdx_daily", params={"trade_date": trade_date}, fields=_DAILY_FIELDS), _DAILY_FIELDS)
        members = _member_snapshot(
            client,
            token=token,
            trade_date=trade_date,
            resonance_industry_codes=_resonance_industry_codes(index, trade_date=trade_date),
        )
    if index.is_empty() or daily.is_empty() or members.is_empty():
        raise RuntimeError(f"TDX {trade_date} is not complete: index={index.height}, daily={daily.height}, members={members.height}")
    _require_complete_snapshot(index, daily, members, trade_date=trade_date)
    index = _upsert_day(output_dir / "tdx_index.parquet", index, trade_date=trade_date)
    daily = _upsert_day(output_dir / "tdx_daily.parquet", daily, trade_date=trade_date)
    dates = index.get_column("trade_date").cast(pl.Utf8).unique().sort().tail(sessions).to_list()
    index = index.filter(pl.col("trade_date").is_in(dates))
    daily = daily.filter(pl.col("trade_date").is_in(dates))
    _write(index, output_dir / "tdx_index.parquet")
    _write(daily, output_dir / "tdx_daily.parquet")
    _write(members, output_dir / "tdx_members" / f"trade_date={trade_date}" / "part.parquet")
    metadata_path = output_dir / "metadata.json"
    previous = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
    counts = {key: value for key, value in dict(previous.get("member_rows_by_date") or {}).items() if key in dates}
    counts[trade_date] = members.height
    metadata = {
        **previous,
        "requested_sessions": sessions,
        "trade_dates": dates,
        "index_rows": index.height,
        "daily_rows": daily.height,
        "member_rows_by_date": counts,
        "skipped_without_members": [item for item in previous.get("skipped_without_members", []) if item != trade_date],
        "refreshed_trade_date": trade_date,
    }
    _write_json(metadata, metadata_path)
    return metadata


def backfill_trade_dates(*, token: str, output_dir: Path, trade_dates: list[str]) -> dict[str, Any]:
    """Append exact historical sessions without truncating the current window.

    This is intended for point-in-time research.  It never substitutes a
    newer member snapshot for an older date, and preserves all existing rows.
    """
    selected = sorted(set(trade_dates))
    if not selected or any(len(value) != 8 or not value.isdigit() for value in selected):
        raise ValueError("trade_dates must contain one or more YYYYMMDD values")
    output_dir = output_dir.resolve()
    with httpx.Client(timeout=90.0) as client:
        index_frames: list[pl.DataFrame] = []
        daily_frames: list[pl.DataFrame] = []
        member_rows: dict[str, int] = {}
        for trade_date in selected:
            print(f"TDX {trade_date}: downloading index, daily, and member snapshot", flush=True)
            index = _frame(_request(client, token=token, api_name="tdx_index", params={"trade_date": trade_date}, fields=_INDEX_FIELDS), _INDEX_FIELDS)
            daily = _frame(_request(client, token=token, api_name="tdx_daily", params={"trade_date": trade_date}, fields=_DAILY_FIELDS), _DAILY_FIELDS)
            members = _member_snapshot(
                client,
                token=token,
                trade_date=trade_date,
                resonance_industry_codes=_resonance_industry_codes(index, trade_date=trade_date),
            )
            if index.is_empty() or daily.is_empty() or members.is_empty():
                raise RuntimeError(
                    f"TDX {trade_date} is not complete: index={index.height}, daily={daily.height}, members={members.height}"
                )
            _require_complete_snapshot(index, daily, members, trade_date=trade_date)
            index_frames.append(index)
            daily_frames.append(daily)
            _write(members, output_dir / "tdx_members" / f"trade_date={trade_date}" / "part.parquet")
            member_rows[trade_date] = members.height
            print(f"TDX {trade_date}: boards={daily.height}, members={members.height}", flush=True)
            time.sleep(0.1)
    existing_index = pl.read_parquet(output_dir / "tdx_index.parquet") if (output_dir / "tdx_index.parquet").exists() else pl.DataFrame()
    existing_daily = pl.read_parquet(output_dir / "tdx_daily.parquet") if (output_dir / "tdx_daily.parquet").exists() else pl.DataFrame()
    index = _merge_downloaded_days(existing_index, pl.concat(index_frames, how="diagonal_relaxed"), trade_dates=selected)
    daily = _merge_downloaded_days(existing_daily, pl.concat(daily_frames, how="diagonal_relaxed"), trade_dates=selected)
    _write(index, output_dir / "tdx_index.parquet")
    _write(daily, output_dir / "tdx_daily.parquet")
    metadata_path = output_dir / "metadata.json"
    previous = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
    old_counts = dict(previous.get("member_rows_by_date") or {})
    old_counts.update(member_rows)
    metadata = {
        **previous,
        "index_rows": index.height,
        "daily_rows": daily.height,
        "member_rows_by_date": old_counts,
        "backfilled_trade_dates": selected,
        "backfill_note": "exact-date snapshots appended for research; existing sessions retained",
    }
    _write_json(metadata, metadata_path)
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=int, default=RECENT_DAILY_SESSIONS)
    parser.add_argument("--trade-date", help="Fetch one newly published YYYYMMDD snapshot and advance the local window")
    parser.add_argument("--backfill-trade-date", action="append", default=[], help="Append one exact historical YYYYMMDD snapshot; may be repeated")
    parser.add_argument("--output-dir", type=Path, default=Path("../data/tdx_board_history_recent"))
    args = parser.parse_args()
    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        from app import secrets_store

        token = secrets_store.get_tushare_token()
    if not token:
        raise SystemExit("Configure TUSHARE_TOKEN or the application's local Tushare credential.")
    if args.trade_date and args.backfill_trade_date:
        raise SystemExit("--trade-date and --backfill-trade-date cannot be combined")
    operation = backfill_trade_dates if args.backfill_trade_date else refresh_trade_date if args.trade_date else pull
    kwargs = {"token": token, "output_dir": args.output_dir}
    if args.backfill_trade_date:
        kwargs["trade_dates"] = args.backfill_trade_date
    else:
        kwargs["sessions"] = max(1, args.sessions)
    if args.trade_date:
        kwargs["trade_date"] = args.trade_date
    print(json.dumps(operation(**kwargs), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
