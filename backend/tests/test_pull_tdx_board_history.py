from __future__ import annotations

from pathlib import Path

import polars as pl
import pytest

from scripts import pull_tdx_board_history as puller


def _response(fields: str, rows: list[list[object]]) -> dict:
    return {"fields": fields.split(","), "items": rows}


def _index_row(trade_date: str) -> list[object]:
    return ["881001.TDX", trade_date, "测试行业", "行业板块", 1, 1, 1, 1, 1]


def _daily_row(trade_date: str) -> list[object]:
    return ["881001.TDX", trade_date, *([1] * (len(puller._DAILY_FIELDS.split(",")) - 2))]


def _write_snapshot(root: Path, trade_date: str) -> None:
    index_path = root / "tdx_index.parquet"
    daily_path = root / "tdx_daily.parquet"
    index = pl.DataFrame({"ts_code": ["881001.TDX"], "trade_date": [trade_date],
                          "idx_type": ["行业板块"], "name": ["测试行业"], "idx_count": [1]})
    daily = pl.DataFrame({"ts_code": ["881001.TDX"], "trade_date": [trade_date], "close": [1.0]})
    if index_path.exists():
        index = pl.concat([pl.read_parquet(index_path), index], how="diagonal_relaxed")
        daily = pl.concat([pl.read_parquet(daily_path), daily], how="diagonal_relaxed")
    index.write_parquet(index_path)
    daily.write_parquet(daily_path)
    member_path = root / "tdx_members" / f"trade_date={trade_date}" / "part.parquet"
    member_path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"ts_code": ["881001.TDX"], "trade_date": [trade_date], "con_code": ["000001.SZ"], "con_name": ["平安银行"]}
    ).write_parquet(member_path)


@pytest.mark.parametrize("damage", [
    "missing_index", "missing_daily", "missing_members", "wrong_member_date", "duplicate_index",
    "missing_fine_industry", "invalid_close", "null_count", "duplicate_members", "missing_schema",
])
def test_existing_nonempty_snapshot_is_not_necessarily_complete(tmp_path, damage):
    day = "20261119"
    _write_snapshot(tmp_path, day)
    index_path = tmp_path / "tdx_index.parquet"
    member_path = tmp_path / "tdx_members" / f"trade_date={day}" / "part.parquet"
    if damage == "missing_index":
        # Reproduce November 19: fine-industry members exist but directory does not.
        members = pl.read_parquet(member_path)
        pl.concat([members, members.with_columns(pl.lit("881002.TDX").alias("ts_code"))]).write_parquet(member_path)
    elif damage == "missing_daily":
        index = pl.read_parquet(index_path)
        pl.concat([index, index.with_columns(pl.lit("881002.TDX").alias("ts_code"))]).write_parquet(index_path)
    elif damage == "missing_members":
        pl.read_parquet(index_path).with_columns(pl.lit(2).alias("idx_count")).write_parquet(index_path)
    elif damage == "wrong_member_date":
        pl.read_parquet(member_path).with_columns(pl.lit("20261118").alias("trade_date")).write_parquet(member_path)
    elif damage == "missing_fine_industry":
        for path in (index_path, tmp_path / "tdx_daily.parquet", member_path):
            pl.read_parquet(path).with_columns(pl.lit("880001.TDX").alias("ts_code")).write_parquet(path)
    elif damage == "invalid_close":
        path = tmp_path / "tdx_daily.parquet"
        pl.read_parquet(path).with_columns(pl.lit(float("nan")).alias("close")).write_parquet(path)
    elif damage == "null_count":
        pl.read_parquet(index_path).with_columns(pl.lit(None).alias("idx_count")).write_parquet(index_path)
    elif damage == "duplicate_members":
        members = pl.read_parquet(member_path)
        pl.concat([members, members]).write_parquet(member_path)
    elif damage == "missing_schema":
        pl.read_parquet(index_path).drop("idx_count").write_parquet(index_path)
    else:
        index = pl.read_parquet(index_path)
        pl.concat([index, index]).write_parquet(index_path)
    assert day not in puller._complete_snapshot_dates(tmp_path)


@pytest.mark.parametrize("entry", ["pull", "backfill", "refresh"])
def test_incomplete_download_never_overwrites_existing_data(tmp_path, monkeypatch, entry):
    day = "20261119"
    _write_snapshot(tmp_path, day)
    _write_snapshot(tmp_path, "20261118")
    path = tmp_path / "tdx_index.parquet"
    pl.read_parquet(path).with_columns(
        pl.when(pl.col("trade_date") == day).then(2).otherwise(pl.col("idx_count")).alias("idx_count")
    ).write_parquet(path)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.parquet")}

    def request(_client, *, api_name, fields, params, **_kwargs):
        if api_name == "tdx_index":
            row = _index_row(day)
            row[4] = 2  # Source promises two members but supplies only one.
            return _response(fields, [row])
        if api_name == "tdx_daily":
            return _response(fields, [_daily_row(day)])
        rows = [["881001.TDX", day, "000001.SZ", "平安银行"]] if params.get("ts_code") or params["offset"] == 0 else []
        return _response(fields, rows)

    monkeypatch.setattr(puller, "_request", request)
    monkeypatch.setattr(puller.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="完整性校验失败"):
        if entry == "pull":
            puller.pull(token="token", output_dir=tmp_path, sessions=1)
        elif entry == "backfill":
            puller.backfill_trade_dates(token="token", output_dir=tmp_path, trade_dates=[day])
        else:
            puller.refresh_trade_date(token="token", output_dir=tmp_path, trade_date=day)
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*.parquet")}


def test_recent_pull_uses_full_exact_date_directory_not_truncated_discovery(tmp_path, monkeypatch):
    day = "20261119"
    seen = []

    def request(_client, *, api_name, fields, params, **_kwargs):
        seen.append((api_name, params))
        if api_name == "tdx_index":
            row = _index_row(day)
            if not params:
                row[0], row[3] = "880001.TDX", "概念板块"
            return _response(fields, [row])
        if api_name == "tdx_daily":
            return _response(fields, [_daily_row(day)])
        rows = [["881001.TDX", day, "000001.SZ", "平安银行"]] if params.get("ts_code") or params["offset"] == 0 else []
        return _response(fields, rows)

    monkeypatch.setattr(puller, "_request", request)
    monkeypatch.setattr(puller.time, "sleep", lambda _: None)
    puller.pull(token="token", output_dir=tmp_path, sessions=1)
    assert ("tdx_index", {"trade_date": day}) in seen
    assert pl.read_parquet(tmp_path / "tdx_index.parquet")["ts_code"].to_list() == ["881001.TDX"]
    assert puller._complete_snapshot_dates(tmp_path) == {day}


def test_uncatalogued_style_indices_do_not_invalidate_fine_industry_snapshot(tmp_path):
    day = "20261119"
    _write_snapshot(tmp_path, day)
    path = tmp_path / "tdx_members" / f"trade_date={day}" / "part.parquet"
    members = pl.read_parquet(path)
    pl.concat([members, members.with_columns(pl.lit("880640.TDX").alias("ts_code"))]).write_parquet(path)
    assert puller._complete_snapshot_dates(tmp_path) == {day}


def test_backfill_replaces_only_requested_day_without_duplicate_fact_keys(tmp_path, monkeypatch):
    day = "20261119"
    _write_snapshot(tmp_path, day)
    _write_snapshot(tmp_path, "20261118")
    old = pl.read_parquet(tmp_path / "tdx_index.parquet").filter(pl.col("trade_date") == "20261118")

    def request(_client, *, api_name, fields, params, **_kwargs):
        if api_name == "tdx_index":
            row = _index_row(day)
            row[2] = "修复后的行业名"
            return _response(fields, [row])
        if api_name == "tdx_daily":
            return _response(fields, [_daily_row(day)])
        rows = [["881001.TDX", day, "000001.SZ", "平安银行"]] if params.get("ts_code") or params["offset"] == 0 else []
        return _response(fields, rows)

    monkeypatch.setattr(puller, "_request", request)
    monkeypatch.setattr(puller.time, "sleep", lambda _: None)
    puller.backfill_trade_dates(token="token", output_dir=tmp_path, trade_dates=[day])
    actual = pl.read_parquet(tmp_path / "tdx_index.parquet")
    assert actual.height == 2
    assert actual.filter(pl.col("trade_date") == day)["name"].to_list() == ["修复后的行业名"]
    assert actual.filter(pl.col("trade_date") == "20261118").select(old.columns).equals(old)


def test_pull_skips_complete_local_snapshot_and_only_downloads_missing_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _write_snapshot(tmp_path, "20260924")
    requests: list[tuple[str, dict]] = []

    def fake_request(_client, *, token: str, api_name: str, params: dict, fields: str) -> dict:
        requests.append((api_name, params))
        if api_name == "tdx_index":
            if params.get("trade_date"):
                return _response(puller._INDEX_FIELDS, [_index_row(params["trade_date"])])
            return _response(puller._INDEX_FIELDS, [_index_row("20260925"), _index_row("20260924")])
        if api_name == "tdx_daily":
            assert params == {"trade_date": "20260925"}
            return _response(puller._DAILY_FIELDS, [_daily_row("20260925")])
        if api_name == "tdx_member":
            assert params["trade_date"] == "20260925"
            rows = [["881001.TDX", "20260925", "000002.SZ", "万科A"]] if params.get("ts_code") or params["offset"] == 0 else []
            return _response(puller._MEMBER_FIELDS, rows)
        raise AssertionError(f"unexpected request: {api_name}")

    monkeypatch.setattr(puller, "_request", fake_request)
    monkeypatch.setattr(puller.time, "sleep", lambda _seconds: None)

    result = puller.pull(token="token", output_dir=tmp_path, sessions=2)

    assert result["trade_dates"] == ["20260924", "20260925"]
    assert result["skipped_existing_trade_dates"] == ["20260924"]
    assert ("tdx_daily", {"trade_date": "20260924"}) not in requests
    assert all(params.get("trade_date") != "20260924" for api_name, params in requests if api_name == "tdx_member")
    assert set(pl.read_parquet(tmp_path / "tdx_index.parquet").get_column("trade_date")) == {"20260924", "20260925"}
    assert set(pl.read_parquet(tmp_path / "tdx_daily.parquet").get_column("trade_date")) == {"20260924", "20260925"}


def test_pull_keeps_all_requested_local_snapshots_without_rewriting_facts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _write_snapshot(tmp_path, "20260925")
    _write_snapshot(tmp_path, "20260924")
    writes: list[Path] = []

    def fake_request(_client, *, token: str, api_name: str, params: dict, fields: str) -> dict:
        assert api_name == "tdx_index"
        assert params == {}
        return _response(puller._INDEX_FIELDS, [_index_row("20260925"), _index_row("20260924")])

    original_write = puller._write

    def record_write(frame: pl.DataFrame, path: Path) -> None:
        writes.append(path)
        original_write(frame, path)

    monkeypatch.setattr(puller, "_request", fake_request)
    monkeypatch.setattr(puller, "_write", record_write)

    result = puller.pull(token="token", output_dir=tmp_path, sessions=2)

    assert result["skipped_existing_trade_dates"] == ["20260925", "20260924"]
    assert writes == []


def test_pull_all_history_skips_complete_dates_and_backfills_only_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _write_snapshot(tmp_path, "20260924")
    calls: list[list[str]] = []
    progress: list[tuple[str, int, str]] = []

    monkeypatch.setattr(puller, "available_trade_dates", lambda **_kwargs: ["20260923", "20260924", "20260925"])

    def fake_backfill(*, token: str, output_dir: Path, trade_dates: list[str]) -> dict:
        calls.append(trade_dates)
        return {}

    monkeypatch.setattr(puller, "backfill_trade_dates", fake_backfill)

    result = puller.pull_all_history(
        token="token",
        output_dir=tmp_path,
        on_progress=lambda stage, pct, message: progress.append((stage, pct, message)),
    )

    assert calls == [["20260923"], ["20260925"]]
    assert result == {
        "available_trade_dates": ["20260923", "20260924", "20260925"],
        "downloaded_trade_dates": ["20260923", "20260925"],
        "skipped_existing_trade_dates": ["20260924"],
        "total_dates": 3,
        "downloaded_dates": 2,
    }
    assert progress[-1] == ("sync_tdx_full", 98, "TDX 全量历史拉取完成, 正在刷新数据画像…")
