"""Explicit Tushare history import with source-independent session validation.

Local raw daily bars define the traded stock universe on each date. Tushare
sessions reconcile to Tushare daily bars and contain a full 240-minute grid.
Validated sessions are published in the existing forward-adjusted minute store.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, time
from threading import Event, Lock
from time import monotonic

import polars as pl

from app.data_providers import custom as sources
from app.market_time import cn_now
from app.services.kline_sync import _enforce_minute_beijing_wallclock
from app.tickflow.repository import KlineRepository

PROVIDER = "tushare_proxy"
_COLUMNS = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
_BATCH_SIZE = 50
_WORKERS = 4
_WINDOW_DAYS = 20  # Calendar days; <= 15 A-share sessions, below the API row cap.


class _RequestGate:
    """Run-scoped admission, retry and shared rate-limit cooldown."""

    def __init__(self, workers: int) -> None:
        self.stop = Event()
        self.lock = Lock()
        self.limit = workers
        self.active = 0
        self.until = 0.0
        self.requests = 0
        self.retries = 0
        self.rate_limits = 0

    def fetch(self, provider, symbol: str, days: list[date]) -> pl.DataFrame:
        for attempt in range(3):
            while True:
                if self.stop.is_set():
                    raise RuntimeError("分钟请求已停止")
                with self.lock:
                    if monotonic() >= self.until and self.active < self.limit:
                        self.active += 1
                        self.requests += 1
                        break
                self.stop.wait(0.1)
            try:
                return provider.get_minute(
                    [symbol], start_time=datetime.combine(days[0], time(9, 30)),
                    end_time=datetime.combine(days[-1], time(15)), asset_type="stock", freq="1m",
                )
            except Exception as exc:
                # Inspect only for retry classification, never emit gateway text:
                # gateways sometimes include credentials in their error strings.
                message = str(exc).lower()
                limited = any(hint in message for hint in (
                    "429", "too many", "rate limit", "每分钟", "频率", "限流", "访问太频繁",
                ))
                status = getattr(getattr(exc, "response", None), "status_code", None)
                limited = limited or status == 429
                transient = isinstance(exc, (TimeoutError, ConnectionError)) or any(
                    hint in type(exc).__name__.lower() for hint in ("timeout", "connectionerror")
                ) or (isinstance(status, int) and 500 <= status < 600)
                if limited:
                    with self.lock:
                        self.rate_limits += 1
                        self.limit = 1
                if not (limited or transient) or attempt == 2:
                    raise RuntimeError("Tushare 分钟请求失败") from None
                with self.lock:
                    self.retries += 1
                    self.until = max(self.until, monotonic() + min(30, 2 ** (attempt + 1)))
            finally:
                with self.lock:
                    self.active -= 1
        raise RuntimeError("Tushare 分钟请求失败")


def resolve_provider():
    """Use the registered provider explicitly; never alter preferences or fall back."""
    try:
        if sources.provider_has_dataset(PROVIDER, "minute"):
            return sources.get_provider(PROVIDER)
    except Exception:
        pass
    raise ValueError("Tushare 中转分钟 K 不可用, 请先检查数据源配置")


def validate_range(start: date, end: date, force_dates: list[date]) -> None:
    now = cn_now()
    if start > end or (end - start).days > 3660:
        raise ValueError("日期范围须按先后顺序填写, 最多十年")
    if end > now.date() or (end == now.date() and now.time() < time(15, 10)):
        raise ValueError("只能拉取已经收盘的完整交易日 (当日 15:10 后)")
    if any(day < start or day > end for day in force_dates):
        raise ValueError("重拉日期必须位于所选范围内")


def daily_dates(repo: KlineRepository, start: date, end: date) -> list[date]:
    try:
        rows = repo.execute_all(
            "SELECT DISTINCT date FROM kline_daily WHERE date BETWEEN ? AND ? ORDER BY date",
            [start, end],
        )
    except Exception as exc:
        raise ValueError("无法读取本地日 K, 请先同步日 K") from exc
    days = [row[0] for row in rows]
    if not days:
        raise ValueError("所选范围没有本地日 K, 请先同步对应日期的日 K")
    return days


def daily_reference(repo: KlineRepository, day: date) -> pl.DataFrame:
    """Read raw daily OHLCV and its exact enriched price basis through the repository."""
    try:
        rows = repo.execute_all(
            """SELECT d.symbol, d.open, d.high, d.low, d.close, d.volume, d.amount,
                      e.close / NULLIF(e.raw_close, 0) AS ratio, e.raw_close
               FROM kline_daily d LEFT JOIN kline_enriched e
                 ON d.symbol = e.symbol AND d.date = e.date
               WHERE d.date = ? AND d.volume > 0 AND d.open > 0
                 AND regexp_matches(d.symbol, '^[036][0-9]{5}\\.(SH|SZ)$|^[489][0-9]{5}\\.BJ$')""",
            [day],
        )
    except Exception as exc:
        raise ValueError(f"{day} 日 K / Enriched 不可读, 请先同步并计算日 K") from exc
    reference = pl.DataFrame(
        rows,
        schema=[("symbol", pl.String)] + [
            (c, pl.Float64) for c in ("open", "high", "low", "close", "volume", "amount", "ratio", "raw_close")
        ],
        orient="row",
    )
    if reference.is_empty():
        raise ValueError(f"{day} 日 K 中没有有成交的 A 股")
    if reference["symbol"].n_unique() != reference.height:
        raise ValueError(f"{day} 日 K 存在重复股票, 无法确定完整性")
    bad = reference.filter(
        pl.any_horizontal([
            pl.col(c).is_null() | ~pl.col(c).is_finite() | (pl.col(c) <= 0)
            for c in ("open", "high", "low", "close", "volume", "ratio", "raw_close")
        ])
        | ((pl.col("close") - pl.col("raw_close")).abs() > 0.011)
    )
    if not bad.is_empty():
        raise ValueError(f"{day} 有 {bad.height} 只股票缺少一致的前复权基准, 请先更新 Enriched")
    return reference


def complete_symbols(frame: pl.DataFrame, reference: pl.DataFrame, day: date) -> set[str]:
    """Require the minute grid, valid OHLCV and reconciliation to daily prices/volume."""
    if frame.is_empty() or not set(_COLUMNS).issubset(frame.columns):
        return set()
    frame = frame.filter(pl.col("datetime").dt.date() == day).sort("symbol", "datetime")
    minute = pl.col("datetime").dt.hour().cast(pl.Int32) * 60 + pl.col("datetime").dt.minute()
    # Accept either start-labelled or end-labelled bars, but never a mixed grid.
    end_grid = ((minute >= 571) & (minute <= 690)) | ((minute >= 781) & (minute <= 900))
    start_grid = ((minute >= 570) & (minute <= 689)) | ((minute >= 780) & (minute <= 899))
    valid = pl.all_horizontal([
        pl.col(c).is_not_null() & pl.col(c).is_finite() & (pl.col(c) > 0)
        for c in ("open", "high", "low", "close")
    ]) & pl.all_horizontal([
        pl.col(c).is_not_null() & pl.col(c).is_finite() & (pl.col(c) >= 0)
        for c in ("volume", "amount")
    ]) & (pl.col("high") >= pl.max_horizontal("open", "close", "low")) & (
        pl.col("low") <= pl.min_horizontal("open", "close", "high")
    )
    aggregated = frame.group_by("symbol").agg(
        pl.len().alias("n"),
        minute.n_unique().alias("minutes"),
        ((pl.col("datetime").dt.second() == 0) & (pl.col("datetime").dt.microsecond() == 0)).all().alias("aligned"),
        end_grid.sum().alias("end_minutes"),
        (end_grid | (minute == 570) | (minute == 780)).all().alias("end_grid"),
        start_grid.all().alias("start_grid"),
        valid.all().alias("valid"),
        pl.col("open").filter(pl.col("volume") > 0).first().alias("m_open"),
        pl.col("close").filter(pl.col("volume") > 0).last().alias("m_close"),
        pl.col("high").filter(pl.col("volume") > 0).max().alias("m_high"),
        pl.col("low").filter(pl.col("volume") > 0).min().alias("m_low"),
        pl.col("volume").sum().alias("m_volume"),
        pl.col("amount").sum().alias("m_amount"),
    ).join(reference, on="symbol", how="inner")
    good = aggregated.filter(
        (pl.col("minutes") == pl.col("n")) & pl.col("aligned") & pl.col("valid")
        & (((pl.col("end_minutes") == 240) & pl.col("end_grid"))
           | ((pl.col("n") == 240) & pl.col("start_grid")))
        & ((pl.col("m_volume") - pl.col("volume")).abs() <= pl.max_horizontal(pl.lit(1.0), pl.col("volume") * 0.0001))
        & pl.all_horizontal([
            (pl.col(f"m_{c}") - pl.col(c) * pl.col("ratio")).abs()
            <= pl.max_horizontal(pl.lit(0.011), pl.col("ratio") * 0.011)
            for c in ("open", "high", "low", "close")
        ])
        & (pl.col("amount").is_null() | (
            (pl.col("m_amount") - pl.col("amount")).abs()
            <= pl.max_horizontal(pl.lit(1.0), pl.col("amount") * 0.001)
        ))
    )
    return set(good["symbol"].to_list())


def volume_scales(reference: pl.DataFrame, remote_daily: pl.DataFrame) -> pl.DataFrame:
    """Establish the partition's unit from agreeing bars, not each stock's value.

    Legacy daily/minute storage can use lots instead of canonical shares. A
    single unambiguous unit must be demonstrated by the overlapping daily bars;
    stocks with vendor corrections inherit that unit, not the local daily value.
    """
    required = {"symbol", "volume", "amount", "close"}
    if remote_daily.is_empty() or not required.issubset(remote_daily.columns):
        raise ValueError("Tushare 日 K 校验数据为空, 无法确认成交量单位")
    remote = remote_daily.select(
        "symbol", *[pl.col(c).alias(f"remote_{c}") for c in ("volume", "amount", "close")],
    )
    if remote["symbol"].n_unique() != remote.height:
        raise ValueError("Tushare 日 K 重复, 无法确认成交量单位")
    joined = reference.join(remote, on="symbol", how="left").with_columns(
        pl.when((pl.col("volume") - pl.col("remote_volume")).abs() <= pl.max_horizontal(pl.lit(1.0), pl.col("volume") * 0.0001))
        .then(1.0)
        .when((pl.col("volume") * 100 - pl.col("remote_volume")).abs() <= pl.max_horizontal(pl.lit(100.0), pl.col("remote_volume") * 0.0001))
        .then(0.01).otherwise(None).alias("volume_scale"),
    )
    units = joined["volume_scale"].drop_nulls().unique().to_list()
    if len(units) != 1:
        raise ValueError("无法唯一确定本地成交量单位(股/手), 请核对日 K 单位; 未覆盖分钟数据")
    return reference.select("symbol").with_columns(pl.lit(units[0]).alias("volume_scale"))


def tushare_reference(local: pl.DataFrame, remote: pl.DataFrame, day: date) -> pl.DataFrame:
    """Use same-source raw OHLCV; retain only the local enriched price basis."""
    columns = ["symbol", "open", "high", "low", "close", "volume", "amount"]
    if not {*columns, "date"}.issubset(remote.columns):
        raise ValueError("Tushare 同日日 K 缺少完整校验字段")
    remote = remote.filter(pl.col("date") == day).select(columns)
    if remote.is_empty() or remote["symbol"].n_unique() != remote.height:
        raise ValueError("Tushare 同日日 K 为空或有重复股票")
    reference = local.select("symbol", "ratio").join(remote, on="symbol", how="left")
    bad = reference.filter(
        pl.any_horizontal([
            pl.col(c).is_null() | ~pl.col(c).is_finite() | (pl.col(c) <= 0)
            for c in ("open", "high", "low", "close", "volume")
        ])
        | pl.col("amount").is_null() | ~pl.col("amount").is_finite() | (pl.col("amount") < 0)
        | (pl.col("high") < pl.max_horizontal("open", "low", "close"))
        | (pl.col("low") > pl.min_horizontal("open", "high", "close"))
    )
    if not bad.is_empty():
        raise ValueError(f"{day} 有 {bad.height} 只股票缺少有效 Tushare 同日日 K, 无法校验分钟完整性")
    return reference.join(volume_scales(local, remote), on="symbol").with_columns(
        (pl.col("volume") * pl.col("volume_scale")).alias("volume"),
    )


def sync_history(
    repo: KlineRepository,
    start: date,
    end: date,
    *,
    force_dates: list[date] | None = None,
    on_progress: Callable[[str, int, str], None] | None = None,
) -> dict:
    """Merge contiguous gaps; fetch with bounded concurrency, validate/write serially."""
    forced = force_dates or []
    validate_range(start, end, forced)
    days = daily_dates(repo, start, end)
    if set(forced) - set(days):
        raise ValueError("重拉日期缺少本地日 K 或不是交易日")
    emit = on_progress or (lambda *_args: None)
    provider = None
    result: dict = {
        "minute_provider": PROVIDER, "minute_rows": 0,
        "minute_skipped_dates": [], "minute_completed_dates": [], "minute_failed_dates": [],
        "minute_source_difference_count": 0, "minute_workers": _WORKERS,
    }
    gate = _RequestGate(_WORKERS)
    cursor = 0
    while cursor < len(days):
        window = [day for day in days[cursor:] if (day - days[cursor]).days < _WINDOW_DAYS]
        references: dict[date, pl.DataFrame] = {}
        todos: dict[date, set[str]] = {}
        buffers: dict[date, list[pl.DataFrame]] = {}
        accepted: dict[date, int] = {}
        failed: dict[date, int] = {}

        def progress(message: str, fraction: float = 0, *, _cursor=cursor, _window=window) -> None:
            emit("sync_tushare_minute", int(5 + 90 * (_cursor + len(_window) * fraction) / len(days)), message)

        for day in window:
            progress(f"{day}: 检查本地分钟完整性 ({days.index(day) + 1}/{len(days)} 日)")
            local = daily_reference(repo, day)
            reference = local
            cached = repo.get_tushare_minute_reference(day)
            if not cached.is_empty():
                cached = cached.join(local.select("symbol", "ratio"), on="symbol", how="inner")
                reference = pl.concat([
                    local.filter(~pl.col("symbol").is_in(cached["symbol"].to_list())), cached,
                ], how="diagonal_relaxed")
            symbols = sorted(local["symbol"].to_list())
            existing = repo.get_minute_by_dates(symbols, [day])
            complete = complete_symbols(existing, reference, day)
            del existing  # Do not retain full-market minute frames across the window.
            todo = set(symbols) if day in forced else set(symbols) - complete
            todos[day] = todo
            if not todo:
                result["minute_skipped_dates"].append(str(day))
                progress(f"{day}: {len(symbols)} 只股票分钟完整, 跳过整日")
                continue
            provider = provider or resolve_provider()
            try:
                remote = provider.get_daily(symbols, start_time=datetime.combine(day, time.min),
                                            end_time=datetime.combine(day, time.max), asset_type="stock")
            except Exception:
                raise ValueError("Tushare 日 K 请求失败, 已写入的数据会保留") from None
            reference = tushare_reference(local, remote, day)
            compared = reference.join(local, on="symbol", suffix="_local")
            differences = compared.filter(pl.any_horizontal([
                (pl.col(c) - pl.col(f"{c}_local")).abs()
                > pl.max_horizontal(pl.lit(1.0 if c in ("volume", "amount") else 0.011),
                                    pl.col(f"{c}_local").abs() * (0.001 if c == "amount" else 0.0001))
                for c in ("open", "high", "low", "close", "volume", "amount")
            ])).height
            result["minute_source_difference_count"] += differences
            progress(f"{day}: 使用 Tushare 同日日 K 校验, 与本地差异 {differences} 只(不拦截)")
            references[day] = reference
            buffers[day], accepted[day], failed[day] = [], 0, 0

        # A completed session (including an entire completed date) splits the
        # span. Multi-day fetching must not re-request known-complete gaps.
        requests: list[tuple[str, list[date]]] = []
        for symbol in sorted(set().union(*todos.values())):
            streak: list[date] = []
            for day in window:
                if symbol in todos[day]:
                    streak.append(day)
                elif streak:
                    requests.append((symbol, streak))
                    streak = []
            if streak:
                requests.append((symbol, streak))

        def flush(day: date, *, _buffers=buffers, _references=references) -> None:
            if not _buffers[day]:
                return
            frame = pl.concat(_buffers[day], how="diagonal_relaxed")
            repo.replace_minute_day_symbols(
                day, frame, tushare_reference=_references[day].filter(
                    pl.col("symbol").is_in(frame["symbol"].unique().to_list())
                ).drop("ratio"),
            )
            result["minute_rows"] += frame.height
            _buffers[day].clear()

        executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="tushare-minute")
        pending = {}
        submitted = completed = consecutive_errors = 0

        def submit(done_count: int, *, _requests=requests, _window=window,
                   _pending=pending, _executor=executor, _provider=provider, _progress=progress) -> None:
            nonlocal submitted
            if submitted >= len(_requests):
                return
            symbol, target_days = _requests[submitted]
            _progress(f"{_window[0]}~{_window[-1]}: 补齐 {submitted + 1}/{len(_requests)} 只 "
                      f"({len(target_days)} 日/请求, {gate.limit} 路)", done_count / len(_requests))
            _pending[_executor.submit(gate.fetch, _provider, symbol, target_days)] = (symbol, target_days)
            submitted += 1

        try:
            for _ in range(min(_WORKERS, len(requests))):
                submit(completed)
            heartbeat = monotonic()
            while pending:
                done, _ = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                # Checks cooperative cancellation even during a slow request or
                # shared cooldown; all progress callbacks stay on this thread.
                if monotonic() - heartbeat >= 2:
                    progress(f"{window[0]}~{window[-1]}: 已完成请求 {completed}/{len(requests)}, "
                             f"重试 {gate.retries}, 限流 {gate.rate_limits}", completed / len(requests))
                    heartbeat = monotonic()
                for future in done:
                    symbol, target_days = pending.pop(future)
                    try:
                        raw = _enforce_minute_beijing_wallclock(future.result(), source=PROVIDER)
                        consecutive_errors = 0
                    except Exception:
                        raw = pl.DataFrame()
                        consecutive_errors += 1
                    for day in target_days:
                        reference = references[day].filter(pl.col("symbol") == symbol)
                        good = pl.DataFrame()
                        if not raw.is_empty() and set(_COLUMNS).issubset(raw.columns):
                            good = raw.select(_COLUMNS).filter(
                                (pl.col("symbol") == symbol) & (pl.col("datetime").dt.date() == day)
                            ).join(reference.select("symbol", "ratio", "volume_scale"), on="symbol").with_columns(
                                *[(pl.col(c) * pl.col("ratio")).alias(c) for c in ("open", "high", "low", "close")],
                                (pl.col("volume") * pl.col("volume_scale")).alias("volume"),
                            ).drop("ratio", "volume_scale")
                        if symbol in complete_symbols(good, reference, day):
                            buffers[day].append(good)
                            accepted[day] += 1
                            if len(buffers[day]) >= _BATCH_SIZE:
                                flush(day)
                        else:
                            failed[day] += 1
                    completed += 1
                    if consecutive_errors >= 3:
                        raise ValueError("Tushare 分钟连续请求失败, 请检查分钟权限或网络; 已写入的数据会保留")
                    submit(completed)
        finally:
            # Only this coordinator writes. On cancel/error, publish already
            # validated sessions, cancel queued work, and drain bounded calls
            # before releasing the pipeline's global write slot.
            gate.stop.set()
            for future in pending:
                future.cancel()
            try:
                for day in buffers:
                    flush(day)
            finally:
                executor.shutdown(wait=True, cancel_futures=True)
        for day in references:
            result["minute_failed_dates" if failed[day] else "minute_completed_dates"].append(str(day))
            progress(f"{day}: 已写入 {accepted[day]} 只, 未通过 {failed[day]} 只", 1)
        cursor += len(window)
        # The gate is run-scoped; keep throttling across windows but clear the
        # shutdown signal once all workers of this window have drained.
        gate.stop.clear()
        if references and not any(accepted.values()):
            break
    result.update(minute_unprocessed_dates=[str(day) for day in days[cursor:]],
                  minute_requests=gate.requests, minute_retries=gate.retries,
                  minute_rate_limits=gate.rate_limits)
    return result
