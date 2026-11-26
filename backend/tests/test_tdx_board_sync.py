from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import tdx_board_sync


def test_pull_recent_tdx_boards_uses_secure_store_and_reports_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen: dict[str, object] = {}
    progress: list[tuple[str, int, str]] = []

    def on_progress(stage: str, pct: int, message: str) -> None:
        progress.append((stage, pct, message))

    monkeypatch.setattr(tdx_board_sync.secrets_store, "get_tushare_token", lambda: "secure-token")

    def fake_pull(**kwargs):
        seen.update(kwargs)
        kwargs["on_progress"]("sync_tdx", 50, "拉取中")
        return {
            "trade_dates": ["20260923", "20260924"],
            "member_rows_by_date": {"20260923": 10, "20260924": 12},
            "index_rows": 1230,
        }

    monkeypatch.setattr(tdx_board_sync, "pull", fake_pull)

    result = tdx_board_sync.pull_recent_tdx_boards(tmp_path, source="tushare", on_progress=on_progress)

    assert seen["token"] == "secure-token"
    assert seen["output_dir"] == tmp_path / "tdx_board_history_recent"
    assert seen["sessions"] == 5
    assert result == {
        "tdx_trade_dates": ["20260923", "20260924"],
        "tdx_latest_trade_date": "20260924",
        "tdx_member_rows": 22,
        "tdx_board_rows": 1230,
    }
    assert progress == [
        ("sync_tdx", 5, "正在通过 Tushare 中转查询最近完整 TDX 快照…"),
        ("sync_tdx", 50, "拉取中"),
    ]


def test_pull_recent_tdx_boards_requires_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tdx_board_sync.secrets_store, "get_tushare_token", lambda: "")

    with pytest.raises(RuntimeError, match="尚未配置 Tushare Token"):
        tdx_board_sync.pull_recent_tdx_boards(tmp_path, source="tushare")


def test_tdx_endpoint_reuses_an_active_data_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """TDX button shares the data-job single-flight guard with the daily pipeline."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import pipeline
    from app.services import preferences
    from app.services.pipeline_jobs import JobStore

    monkeypatch.setattr(preferences, "load", lambda: {})
    store = JobStore(store_dir=tmp_path / "jobs")
    job_id, is_new = store.create()
    assert is_new
    monkeypatch.setattr(pipeline, "job_store", store)

    app = FastAPI()
    app.include_router(pipeline.router)
    response = TestClient(app).post("/api/pipeline/tdx")

    assert response.status_code == 200
    assert response.json() == {"job_id": job_id, "reused": True}


def test_tdx_endpoint_runs_service_and_invalidates_tdx_caches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from app.api import pipeline
    from app.services import preferences, tdx_board_sync
    from app.services.pipeline_jobs import JobStore

    monkeypatch.setattr(preferences, "load", lambda: {})
    store = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline, "job_store", store)
    monkeypatch.setattr(pipeline, "try_acquire_run_slot", lambda _job_id: True)
    monkeypatch.setattr(pipeline, "release_run_slot", lambda _job_id: None)

    invalidated: list[str] = []
    monkeypatch.setattr(pipeline, "invalidate_data_cache", invalidated.append)
    monkeypatch.setattr(pipeline, "invalidate_storage_cache", lambda: invalidated.append("storage"))

    def fake_pull(data_dir: Path, *, source, on_progress):
        assert data_dir == tmp_path
        assert source == "pytdx"
        on_progress("sync_tdx", 50, "TDX 成员分页拉取中")
        return {"tdx_trade_dates": ["20260924"], "tdx_latest_trade_date": "20260924", "tdx_member_rows": 10, "tdx_board_rows": 600}

    monkeypatch.setattr(tdx_board_sync, "pull_recent_tdx_boards", fake_pull)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))

    async def run() -> tuple[dict, dict]:
        started = await pipeline.refresh_tdx(request)
        for _ in range(100):
            current = store.get(started["job_id"])
            if current and current["status"] in {"succeeded", "failed"}:
                return started, current
            await asyncio.sleep(0.01)
        raise AssertionError("TDX background job did not finish")

    started, job = asyncio.run(run())

    assert started["reused"] is False
    assert job["status"] == "succeeded"
    assert job["result"]["tdx_latest_trade_date"] == "20260924"
    assert invalidated == ["tdx", "storage"]


def test_daily_pipeline_includes_default_direct_tdx_snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from app.api import pipeline
    from app.services import preferences, tdx_board_sync
    from app.services.pipeline_jobs import JobStore

    monkeypatch.setattr(preferences, "load", lambda: {})
    store = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline, "job_store", store)
    monkeypatch.setattr(pipeline, "try_acquire_run_slot", lambda _job_id: True)
    monkeypatch.setattr(pipeline, "release_run_slot", lambda _job_id: None)
    monkeypatch.setattr(pipeline.daily_pipeline, "run_now", lambda *_args, **_kwargs: {"daily_days": 1})

    direct_calls: list[Path] = []

    def fake_direct(data_dir: Path, *, on_progress):
        direct_calls.append(data_dir)
        on_progress("sync_tdx", 50, "TDX snapshot")
        return {"tdx_source": "pytdx_direct", "tdx_latest_trade_date": "20261124"}

    monkeypatch.setattr(tdx_board_sync, "pull_direct_tdx_boards", fake_direct)
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        repo=repo, capabilities=object(), quote_service=None,
    )))

    async def run() -> tuple[dict, dict]:
        started = await pipeline.run_now(request)
        for _ in range(100):
            current = store.get(started["job_id"])
            if current and current["status"] in {"succeeded", "failed"}:
                return started, current
            await asyncio.sleep(0.01)
        raise AssertionError("daily pipeline job did not finish")

    started, job = asyncio.run(run())

    assert started["reused"] is False
    assert job["status"] == "succeeded"
    assert job["result"]["tdx_board_snapshot"]["tdx_source"] == "pytdx_direct"
    assert direct_calls == [tmp_path]


def test_pull_direct_tdx_publishes_normalized_881_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    capture_dir = tmp_path / "capture"
    capture_dir.mkdir()
    trade_date = "20261124"
    pl = pytest.importorskip("polars")
    pl.DataFrame([{"ts_code": "881101.TDX", "name": "测试行业"}]).write_parquet(
        capture_dir / "index_881_directory.parquet",
    )
    pl.DataFrame([{
        "ts_code": "881101.TDX", "trade_date": trade_date, "open": 10.0, "high": 11.0,
        "low": 9.0, "close": 10.5, "pre_close": 10.0, "pct_change": 5.0,
        "vol": 12.0, "amount": 250_000.0, "up_num": 6, "down_num": 2,
    }]).write_parquet(capture_dir / "index_881_daily.parquet")
    pl.DataFrame([{
        "ts_code": "881101.TDX", "con_code": "000001.SZ", "con_name": "平安银行",
        "observed_at": "2026-11-24T15:30:00+08:00",
    }]).write_parquet(capture_dir / "index_881_members_current.parquet")
    (capture_dir / "metadata.json").write_text(
        '{"source":"pytdx","index_881_status":"complete",'
        '"requested_trade_date":"2026-11-24","index_881_count":1,'
        '"index_881_member_rows":1}', encoding="utf-8",
    )
    monkeypatch.setattr(tdx_board_sync, "capture_today_boards", lambda *_args, **_kwargs: {
        "index_881_status": "complete", "requested_trade_date": "2026-11-24",
        "index_881_count": 1, "index_881_member_rows": 1, "output_dir": str(capture_dir),
    })

    result = tdx_board_sync.pull_direct_tdx_boards(tmp_path)

    assert result["tdx_source"] == "pytdx_direct"
    assert result["tdx_snapshot_scope"] == "fine_industry"
    published_index = pl.read_parquet(tmp_path / "tdx_board_history_recent" / "tdx_index.parquet")
    published_daily = pl.read_parquet(tmp_path / "tdx_board_history_recent" / "tdx_daily.parquet")
    assert published_index.select("ts_code", "snapshot_scope").rows() == [("881101.TDX", "fine_industry")]
    assert published_daily["vol"].item() == 1200.0
    assert published_daily["amount"].item() == 25.0
    assert published_daily["pct_change"].item() == 5.0
