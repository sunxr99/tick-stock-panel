import asyncio
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import pipeline
from app.services import minute_history_sync
from app.services.pipeline_jobs import JobStore


@pytest.fixture
def context(monkeypatch, tmp_path):
    jobs = JobStore(store_dir=tmp_path / "jobs")
    monkeypatch.setattr(pipeline, "job_store", jobs)
    monkeypatch.setattr(pipeline, "try_acquire_run_slot", lambda _id: True)
    monkeypatch.setattr(pipeline, "release_run_slot", lambda _id: None)
    monkeypatch.setattr(pipeline, "invalidate_data_cache", lambda *_: None)
    monkeypatch.setattr(pipeline, "invalidate_storage_cache", lambda: None)
    refreshed = []
    monkeypatch.setattr("app.jobs.daily_pipeline._refresh_single_view", lambda _repo, table: refreshed.append(table))
    monkeypatch.setattr(minute_history_sync, "resolve_provider", lambda: object())
    tasks = []
    create_task = asyncio.create_task

    def spawn(coro):
        task = create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(pipeline.asyncio, "create_task", spawn)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=object())))
    return jobs, tasks, request, refreshed


@pytest.mark.asyncio
async def test_explicit_source_request_keeps_dates_and_refreshes(monkeypatch, context):
    jobs, tasks, request, refreshed = context
    captured = []

    def run(repo, start, end, **kwargs):
        captured.append((start, end, kwargs["force_dates"]))
        kwargs["on_progress"]("sync_tushare_minute", 50, "检查")
        return {"minute_rows": 240, "minute_failed_dates": [], "minute_completed_dates": [str(start)], "minute_skipped_dates": []}

    monkeypatch.setattr(minute_history_sync, "sync_history", run)
    day = date(2026, 7, 15)
    response = await pipeline.sync_tushare_minute(
        pipeline.TushareMinuteRequest(start_date=day, end_date=day, force_dates=[day]), request,
    )
    await asyncio.gather(*tasks)
    assert captured == [(day, day, [day])]
    assert jobs.get(response["job_id"])["status"] == "succeeded"
    assert refreshed == ["kline_minute"]


@pytest.mark.asyncio
async def test_incomplete_response_is_failed_not_success(monkeypatch, context):
    jobs, tasks, request, refreshed = context
    monkeypatch.setattr(minute_history_sync, "sync_history", lambda *_args, **_kwargs: {
        "minute_rows": 240, "minute_failed_dates": ["2026-07-15"],
    })
    response = await pipeline.sync_tushare_minute(
        pipeline.TushareMinuteRequest(start_date="2026-07-15", end_date="2026-07-15"), request,
    )
    await asyncio.gather(*tasks)
    job = jobs.get(response["job_id"])
    assert job["status"] == "failed"
    assert "未拉取完整" in job["error"]
    assert refreshed == ["kline_minute"]


@pytest.mark.asyncio
async def test_invalid_force_range_is_rejected_without_job(context):
    jobs, tasks, request, _ = context
    with pytest.raises(HTTPException) as error:
        await pipeline.sync_tushare_minute(pipeline.TushareMinuteRequest(
            start_date="2026-07-15", end_date="2026-07-15", force_dates=["2026-07-16"],
        ), request)
    assert error.value.status_code == 400
    assert jobs.active_id() is None
    assert tasks == []


@pytest.mark.asyncio
async def test_unavailable_source_does_not_fallback(monkeypatch, context):
    jobs, tasks, request, _ = context

    def unavailable():
        raise ValueError("Tushare 不可用")

    monkeypatch.setattr(minute_history_sync, "resolve_provider", unavailable)
    with pytest.raises(HTTPException) as error:
        await pipeline.sync_tushare_minute(pipeline.TushareMinuteRequest(
            start_date="2026-07-15", end_date="2026-07-15",
        ), request)
    assert error.value.status_code == 400
    assert jobs.active_id() is None
    assert tasks == []


@pytest.mark.asyncio
async def test_existing_data_job_is_reused_without_second_writer(context):
    jobs, tasks, request, _ = context
    active_id, _ = jobs.create()
    response = await pipeline.sync_tushare_minute(pipeline.TushareMinuteRequest(
        start_date="2026-07-15", end_date="2026-07-15",
    ), request)
    assert response == {"job_id": active_id, "reused": True}
    assert tasks == []
