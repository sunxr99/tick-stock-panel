import asyncio
from datetime import date
from types import SimpleNamespace

import polars as pl
import pytest

from app.api.data import _safe_aggregate_tdx
from app.services.screener import _load_tdx_wyckoff_context
from scripts import pull_tdx_board_history as puller


def _snapshot(day="20261123"):
    index = pl.DataFrame({
        "trade_date": [day, day], "ts_code": ["881001.TDX", "880656.TDX"],
        "name": ["行业", "CPO"], "idx_type": ["行业板块", "概念板块"], "idx_count": [1, 2],
    })
    daily = pl.DataFrame({
        "trade_date": [day, day], "ts_code": ["881001.TDX", "880656.TDX"],
        "close": [100.0, 100.0], "pct_change": [1.0, 1.0], "amount": [1000.0, 1000.0],
        "turnover_rate": [2.0, 2.0], "up_num": [1, 1], "down_num": [0, 0],
    })
    members = pl.DataFrame({
        "trade_date": [day, day], "ts_code": ["881001.TDX", "880656.TDX"],
        "con_code": ["000001.SZ", "000002.SZ"], "con_name": ["平安银行", "万科A"],
    })
    return index, daily, members


def test_industry_publication_preserves_history_and_excludes_unverified_categories(tmp_path):
    root = tmp_path / "tdx_board_history_recent"
    root.mkdir()
    old_index, old_daily, old_members = _snapshot("20261120")
    old_index = old_index.with_columns(pl.lit(1).alias("idx_count"))
    old_index.write_parquet(root / "tdx_index.parquet")
    old_daily.write_parquet(root / "tdx_daily.parquet")
    old_path = root / "tdx_members/trade_date=20261120/part.parquet"
    old_path.parent.mkdir(parents=True)
    old_members.write_parquet(old_path)
    old_member_bytes = old_path.read_bytes()
    index, daily, members = _snapshot()

    result = puller.publish_industry_snapshot(
        output_dir=root, trade_date="20261123", index=index, daily=daily, members=members,
    )

    assert result["tdx_snapshot_scope"] == "fine_industry"
    assert old_path.read_bytes() == old_member_bytes
    saved = pl.read_parquet(root / "tdx_index.parquet")
    assert saved.filter(pl.col("trade_date") == "20261120").select(old_index.columns).sort("ts_code").equals(old_index.sort("ts_code"))
    assert saved.filter(pl.col("trade_date") == "20261123")["ts_code"].to_list() == ["881001.TDX"]
    assert puller._complete_snapshot_dates(root) == {"20261120"}
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    industry, concept, hot, _ = _load_tdx_wyckoff_context(repo, date(2026, 11, 23), 10)
    assert industry == {"000001.SZ": ["行业 [881001.TDX]"]}
    assert concept == {}
    assert hot == []
    stats = _safe_aggregate_tdx(repo)
    assert stats["latest_date"] == "20261123"
    assert stats["snapshot_scope"] == "fine_industry"
    assert stats["resonance_industry_board_count"] == 1


@pytest.mark.parametrize("damage", ["member_count", "duplicate", "wrong_date", "missing_daily", "orphan_industry"])
def test_invalid_industry_snapshot_is_rejected_before_any_write(tmp_path, damage):
    index, daily, members = _snapshot()
    if damage == "member_count":
        index = index.with_columns(pl.lit(2).alias("idx_count"))
    elif damage == "duplicate":
        members = pl.concat([members, members])
    elif damage == "wrong_date":
        members = members.with_columns(pl.lit("20261120").alias("trade_date"))
    elif damage == "missing_daily":
        daily = daily.filter(pl.col("ts_code") != "881001.TDX")
    else:
        members = pl.concat([members, members.head(1).with_columns(pl.lit("881002.TDX").alias("ts_code"))])
    with pytest.raises(RuntimeError, match="完整性校验失败"):
        puller.publish_industry_snapshot(
            output_dir=tmp_path, trade_date="20261123", index=index, daily=daily, members=members,
        )
    assert list(tmp_path.iterdir()) == []


def test_full_refresh_upgrades_industry_only_day_and_restores_complete_resume(tmp_path, monkeypatch):
    index, daily, members = _snapshot()
    puller.publish_industry_snapshot(
        output_dir=tmp_path, trade_date="20261123", index=index, daily=daily, members=members,
    )
    index = index.with_columns(pl.lit(1).alias("idx_count"))
    monkeypatch.setattr(puller, "_member_snapshot", lambda *_args, **_kwargs: members)

    def request(_client, *, api_name, fields, **_kwargs):
        frame = index if api_name == "tdx_index" else daily
        columns = fields.split(",")
        return {"fields": columns, "items": [[row.get(key, 1) for key in columns] for row in frame.iter_rows(named=True)]}

    monkeypatch.setattr(puller, "_request", request)
    puller.pull(token="test", output_dir=tmp_path, sessions=1)
    assert puller._complete_snapshot_dates(tmp_path) == {"20261123"}
    saved = pl.read_parquet(tmp_path / "tdx_index.parquet")
    assert set(saved["ts_code"]) == {"881001.TDX", "880656.TDX"}
    assert saved["snapshot_scope"].null_count() == 2


def test_industry_publication_never_downgrades_an_existing_full_snapshot(tmp_path):
    index, daily, members = _snapshot()
    index = index.with_columns(pl.lit(1).alias("idx_count"))
    index.write_parquet(tmp_path / "tdx_index.parquet")
    daily.write_parquet(tmp_path / "tdx_daily.parquet")
    target = tmp_path / "tdx_members/trade_date=20261123/part.parquet"
    target.parent.mkdir(parents=True)
    members.write_parquet(target)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*.parquet")}
    result = puller.publish_industry_snapshot(
        output_dir=tmp_path, trade_date="20261123", index=index, daily=daily, members=members,
    )
    assert result["tdx_snapshot_scope"] == "full"
    assert result["kept_existing_full_snapshot"] is True
    assert before == {path: path.read_bytes() for path in tmp_path.rglob("*.parquet")}


def test_scoped_endpoint_uses_secure_token_publishes_and_invalidates_caches(tmp_path, monkeypatch):
    from app.api import pipeline
    from app.services import preferences, tdx_board_sync
    from app.services.pipeline_jobs import JobStore

    store = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(preferences, "load", lambda: {})
    monkeypatch.setattr(pipeline, "job_store", store)
    monkeypatch.setattr(pipeline, "try_acquire_run_slot", lambda _job_id: True)
    monkeypatch.setattr(pipeline, "release_run_slot", lambda _job_id: None)
    invalidated = []
    monkeypatch.setattr(pipeline, "invalidate_data_cache", invalidated.append)
    monkeypatch.setattr(pipeline, "invalidate_storage_cache", lambda: invalidated.append("storage"))
    monkeypatch.setattr(tdx_board_sync.secrets_store, "get_tushare_token", lambda: "secure-token")
    monkeypatch.setattr(puller.time, "sleep", lambda _seconds: None)
    index, daily, members = _snapshot()
    calls = []

    def request_source(_client, *, api_name, token, fields, params):
        assert token == "secure-token"
        assert params["trade_date"] == "20261123"
        calls.append((api_name, params))
        frame = index if api_name == "tdx_index" else daily
        if api_name == "tdx_member":
            assert params["ts_code"] == "881001.TDX"
            frame = members.filter(pl.col("ts_code") == params["ts_code"])
        columns = fields.split(",")
        return {"fields": columns, "items": [[row.get(key, 1) for key in columns] for row in frame.iter_rows(named=True)]}

    monkeypatch.setattr(puller, "_request", request_source)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))

    async def run():
        started = await pipeline.refresh_tdx(request, scope="fine_industry", trade_date=date(2026, 11, 23))
        for _ in range(100):
            job = store.get(started["job_id"])
            if job and job["status"] in {"succeeded", "failed"}:
                return job
            await asyncio.sleep(.01)
        raise AssertionError("Industry publication did not complete")

    job = asyncio.run(run())
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["tdx_snapshot_scope"] == "fine_industry"
    assert len(calls) == 3
    assert invalidated == ["tdx", "storage"]
    assert _safe_aggregate_tdx(repo)["snapshot_scope"] == "fine_industry"


def test_industry_endpoint_requires_an_explicit_date():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import pipeline

    app = FastAPI()
    app.include_router(pipeline.router)
    response = TestClient(app).post("/api/pipeline/tdx?scope=fine_industry")
    assert response.status_code == 422
