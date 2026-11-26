"""盘后管道 API — 异步触发 + 进度跟踪。"""
from __future__ import annotations

import asyncio
import concurrent.futures as _cf
import logging
from datetime import date
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.data import invalidate_data_cache, invalidate_storage_cache
from app.jobs import daily_pipeline
from app.services.pipeline_jobs import (
    JobCancelledError,
    job_store,
    release_run_slot,
    try_acquire_run_slot,
)

# 长时间任务专用线程池（隔离于 FastAPI 默认线程池，防止阻塞请求处理）
_long_task_executor = _cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="long-task")

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/pipeline", tags=["pipeline"])


@router.post("/run")
async def run_now(request: Request) -> dict:
    """异步触发盘后管道,立即返回 job_id。客户端轮询 /jobs/{id} 拿进度。

    若已有任务在跑,**返回该任务 id 而不是开新任务**(防止并发拉数据撞限流)。
    卡死判定按「进度停滞」而非总时长(慢带宽下长任务不会被误杀), 见 reap_stale。
    """
    repo = request.app.state.repo
    capset = request.app.state.capabilities

    # 检测卡死的 running job (如 reload 后孤儿 task / 网络读无限阻塞)。
    # reap_stale 会在 /run 和 /jobs/{id} 轮询端点都调用,保证卡死后能自愈。
    job_store.reap_stale()

    # 单飞: 复用任何活跃 (pending∨running) 任务, is_new=False 时不再调度新任务
    job_id, is_new = job_store.create()
    if not is_new:
        return {"job_id": job_id, "reused": True}

    # 在 executor 里跑同步任务(pipeline 内部都是阻塞 IO + CPU)
    async def task() -> None:
        # 重任务执行槽: 防僵尸并发(reap 后线程仍活时新任务不得并行写 parquet)
        if not try_acquire_run_slot(job_id):
            job_store.fail(job_id, "已有数据任务在运行(或上一次任务卡死未结束),请稍后再试")
            return
        # 管道运行期间暂停实时行情取数, 防止覆写同一批 parquet 竞态
        qs = getattr(request.app.state, "quote_service", None)
        try:
            job_store.start(job_id)
            loop = asyncio.get_event_loop()

            def progress(stage: str, pct: int, msg: str, stage_pct: int | None = None,
                         skip_log: bool = False) -> None:
                job_store.progress(job_id, stage, pct, msg, stage_pct=stage_pct, skip_log=skip_log)

            def main_progress(stage: str, pct: int, msg: str, stage_pct: int | None = None,
                              skip_log: bool = False) -> None:
                # Reserve the end of the progress bar for the direct TDX snapshot.
                progress(stage, min(pct, 94) if stage == "done" else pct, msg, stage_pct, skip_log)

            def _run() -> dict:
                if qs:
                    with qs.paused():
                        result = daily_pipeline.run_now(repo, capset, on_progress=main_progress)
                else:
                    result = daily_pipeline.run_now(repo, capset, on_progress=main_progress)
                from app.services.tdx_board_sync import pull_direct_tdx_boards

                def tdx_progress(stage: str, pct: int, message: str) -> None:
                    # Board capture follows the main pipeline, so keep its progress monotonic.
                    progress(stage, 95 + int(pct * 0.04), message, stage_pct=pct)

                result["tdx_board_snapshot"] = pull_direct_tdx_boards(
                    repo.store.data_dir, on_progress=tdx_progress,
                )
                invalidate_data_cache("tdx")
                progress("done", 100, "日常同步与 TDX 板块快照完成")
                return result

            result = await loop.run_in_executor(_long_task_executor, _run)
            job_store.succeed(job_id, result)
            invalidate_storage_cache()
            if not result.get("cache_refreshed"):
                repo.refresh_cache()
        except JobCancelledError:
            # 已被 reap/手动取消终止: job 状态已由 terminate() 写为 failed,
            # 拉取线程在分块回调处自行退出, 这里无需(也无法)再写状态。
            logger.warning("pipeline job %s cancelled", job_id)
        except Exception as e:  # noqa: BLE001
            logger.exception("pipeline failed")
            job_store.fail(job_id, str(e))
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        finally:
            release_run_slot(job_id)

    asyncio.create_task(task())
    return {"job_id": job_id, "reused": False}


@router.post("/tdx")
async def refresh_tdx(
    request: Request, scope: Literal["full", "fine_industry"] = "full", trade_date: date | None = None,
    source: Literal["pytdx", "tushare"] = "pytdx",
) -> dict:
    """Asynchronously refresh TDX snapshots, defaulting to direct 881 capture."""
    if scope == "fine_industry" and trade_date is None:
        raise HTTPException(status_code=422, detail="独立发布细分行业必须指定 trade_date")
    job_store.reap_stale()
    job_id, is_new = job_store.create()
    if not is_new:
        return {"job_id": job_id, "reused": True}

    repo = request.app.state.repo

    async def task() -> None:
        if not try_acquire_run_slot(job_id):
            job_store.fail(job_id, "已有数据任务在运行(或上一次任务卡死未结束), 请稍后再试")
            return
        try:
            job_store.start(job_id)
            loop = asyncio.get_event_loop()

            def progress(stage: str, pct: int, msg: str) -> None:
                job_store.progress(job_id, stage, pct, msg, stage_pct=pct)

            def _run() -> dict:
                if scope == "fine_industry":
                    from app.services.tdx_board_sync import pull_fine_tdx_industries

                    return pull_fine_tdx_industries(repo.store.data_dir, trade_date=trade_date, on_progress=progress)
                from app.services.tdx_board_sync import pull_recent_tdx_boards

                return pull_recent_tdx_boards(
                    repo.store.data_dir, source=source, on_progress=progress,
                )

            result = await loop.run_in_executor(_long_task_executor, _run)
            progress("done", 100, "TDX 板块拉取完成")
            job_store.succeed(job_id, result)
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        except JobCancelledError:
            logger.warning("TDX board refresh job %s cancelled", job_id)
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        except Exception as exc:
            logger.exception("TDX board refresh failed")
            job_store.fail(job_id, str(exc))
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        finally:
            release_run_slot(job_id)

    asyncio.create_task(task())  # noqa: RUF006
    return {"job_id": job_id, "reused": False}


@router.post("/tdx/full")
async def refresh_tdx_full(request: Request) -> dict:
    """Backfill all available TDX board snapshots and resume from local facts."""
    job_store.reap_stale()
    job_id, is_new = job_store.create(long_running=True)
    if not is_new:
        return {"job_id": job_id, "reused": True}
    repo = request.app.state.repo

    async def task() -> None:
        if not try_acquire_run_slot(job_id):
            job_store.fail(job_id, "已有数据任务在运行(或上一次任务卡死未结束), 请稍后再试")
            return
        try:
            job_store.start(job_id)
            loop = asyncio.get_event_loop()

            def progress(stage: str, pct: int, msg: str) -> None:
                job_store.progress(job_id, stage, pct, msg, stage_pct=pct)

            def _run() -> dict:
                from app.services.tdx_board_sync import pull_all_tdx_boards

                return pull_all_tdx_boards(repo.store.data_dir, on_progress=progress)

            result = await loop.run_in_executor(_long_task_executor, _run)
            job_store.succeed(job_id, result)
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        except JobCancelledError:
            logger.warning("TDX full history job %s cancelled", job_id)
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        except Exception as exc:
            logger.exception("TDX full history failed")
            job_store.fail(job_id, str(exc))
            invalidate_data_cache("tdx")
            invalidate_storage_cache()
        finally:
            release_run_slot(job_id)

    asyncio.create_task(task())  # noqa: RUF006
    return {"job_id": job_id, "reused": False}


class TushareMinuteRequest(BaseModel):
    start_date: date
    end_date: date
    force_dates: list[date] = Field(default_factory=list, max_length=3661)


@router.post("/tushare-minute")
async def sync_tushare_minute(body: TushareMinuteRequest, request: Request) -> dict:
    """Import closed stock sessions via Tushare without changing the default source."""
    from app.services import minute_history_sync

    try:
        minute_history_sync.validate_range(body.start_date, body.end_date, body.force_dates)
        minute_history_sync.resolve_provider()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    job_store.reap_stale()
    job_id, is_new = job_store.create(long_running=True)
    if not is_new:
        return {"job_id": job_id, "reused": True}
    repo = request.app.state.repo

    async def task() -> None:
        if not try_acquire_run_slot(job_id):
            job_store.fail(job_id, "已有数据任务在运行, 请稍后再试")
            return
        try:
            job_store.start(job_id)

            def progress(stage: str, pct: int, message: str) -> None:
                job_store.progress(job_id, stage, pct, message, stage_pct=pct)

            def run() -> dict:
                return minute_history_sync.sync_history(
                    repo, body.start_date, body.end_date,
                    force_dates=body.force_dates, on_progress=progress,
                )

            result = await asyncio.get_running_loop().run_in_executor(_long_task_executor, run)
            failed = result["minute_failed_dates"]
            if failed:
                job_store.fail(
                    job_id,
                    f"{len(failed)} 个日期未拉取完整 (首个 {failed[0]}), "
                    f"已写入 {result['minute_rows']} 行; 完整股票已保留, "
                    "请检查分钟权限或网络后用普通补齐重试",
                )
            else:
                progress("done", 100,
                         f"Tushare 分钟完成: 跳过 {len(result['minute_skipped_dates'])} 日, "
                         f"补齐 {len(result['minute_completed_dates'])} 日, {result['minute_rows']} 行")
                job_store.succeed(job_id, result)
        except JobCancelledError:
            logger.info("Tushare minute job cancelled: %s", job_id)
        except ValueError as exc:
            job_store.fail(job_id, str(exc))
        except Exception:
            logger.error("Tushare minute job failed: %s", job_id)
            job_store.fail(job_id, "分钟拉取失败, 已写入的数据会保留, 请检查数据源后重试")
        finally:
            from app.jobs.daily_pipeline import _refresh_single_view

            _refresh_single_view(repo, "kline_minute")
            invalidate_data_cache("minute")
            invalidate_storage_cache()
            release_run_slot(job_id)

    asyncio.create_task(task())  # noqa: RUF006
    return {"job_id": job_id, "reused": False}


@router.get("/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    # 每次轮询都检查卡死 job — 前端持续轮询, 进度停滞超阈值后必定自愈,
    # 无需用户再次手动点「同步」。
    job_store.reap_stale()
    j = job_store.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    return j


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    """手动取消一个 running 的 job(协作式: 拉取线程在当前分块完成后自行退出)。"""
    j = job_store.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="job not found")
    if j["status"] not in ("running", "pending"):
        raise HTTPException(status_code=400, detail=f"job status is {j['status']}, cannot cancel")
    job_store.terminate(job_id, "用户手动取消")
    return {"cancelled": job_id}


@router.get("/jobs")
def list_jobs(limit: int = 20) -> dict:
    return {
        "active_id": job_store.active_id(),
        "jobs": job_store.list_recent(limit=limit),
    }
