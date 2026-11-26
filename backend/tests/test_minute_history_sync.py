import time as clock_time
from datetime import date, datetime, time, timedelta
from threading import Lock
from types import SimpleNamespace

import polars as pl
import pytest

from app.services import minute_history_sync as sync
from app.services.pipeline_jobs import JobCancelledError
from app.tickflow.repository import DataStore, KlineRepository

DAY = date(2026, 7, 15)
SYMBOLS = ["000001.SZ", "600000.SH"]


@pytest.fixture(autouse=True)
def serial_legacy_tests(monkeypatch):
    # Existing cancellation/order assertions deliberately exercise one worker.
    monkeypatch.setattr(sync, "_WORKERS", 1, raising=False)


def bars(symbol=SYMBOLS[0], *, ratio=1.0):
    times = [
        datetime.combine(DAY, start) + timedelta(minutes=i)
        for start in (time(9, 31), time(13, 1))
        for i in range(120)
    ]
    return pl.DataFrame({
        "symbol": [symbol] * 240,
        "datetime": times,
        **{c: [10.0 * ratio] * 240 for c in ("open", "high", "low", "close")},
        "volume": [100.0] * 240,
        "amount": [1000.0] * 240,
    })


@pytest.fixture
def repo(tmp_path):
    daily = pl.DataFrame({
        "symbol": SYMBOLS,
        "date": [DAY] * 2,
        **{c: [10.0] * 2 for c in ("open", "high", "low", "close")},
        "volume": [24000.0] * 2,
        "amount": [240000.0] * 2,
    })
    enriched = daily.with_columns(
        pl.col("close").alias("raw_close"),
        *[(pl.col(c) * 0.5).alias(c) for c in ("open", "high", "low", "close")],
    )
    for table, frame in (("kline_daily", daily), ("kline_daily_enriched", enriched)):
        path = tmp_path / table / f"date={DAY}" / "part.parquet"
        path.parent.mkdir(parents=True)
        frame.write_parquet(path)
    store = DataStore(tmp_path)
    repository = KlineRepository(store)
    yield repository
    store.db.close()


def install_provider(monkeypatch, *, partial=False, fail=False):
    calls = []

    def fetch(symbols, **kwargs):
        calls.append(symbols)
        if fail:
            raise RuntimeError("upstream unavailable")
        result = pl.concat([bars(symbol) for symbol in symbols])
        return result.head(100) if partial else result

    def daily(symbols, **_kwargs):
        return pl.DataFrame({
            "symbol": symbols, "volume": [24000.0] * len(symbols),
            "date": [DAY] * len(symbols),
            "amount": [240000.0] * len(symbols),
            **{c: [10.0] * len(symbols) for c in ("open", "high", "low", "close")},
        })

    monkeypatch.setattr(sync, "resolve_provider", lambda: SimpleNamespace(get_minute=fetch, get_daily=daily))
    return calls


def test_reuses_complete_tickflow_day_without_request(monkeypatch, repo):
    repo.replace_minute_day_symbols(DAY, pl.concat([bars(s, ratio=0.5) for s in SYMBOLS]))
    calls = install_provider(monkeypatch)
    result = sync.sync_history(repo, DAY, DAY)
    assert calls == []
    assert result["minute_skipped_dates"] == [str(DAY)]


def test_repairs_only_incomplete_symbol_and_then_skips(monkeypatch, repo):
    repo.replace_minute_day_symbols(DAY, bars(ratio=0.5))
    calls = install_provider(monkeypatch)
    result = sync.sync_history(repo, DAY, DAY)
    assert calls == [[SYMBOLS[1]]]
    assert result["minute_completed_dates"] == [str(DAY)]
    actual = repo.get_minute_by_dates(SYMBOLS, [DAY])
    assert actual.height == 480
    assert actual["close"].unique().to_list() == [5.0]
    assert actual["volume"].sum() == 48000
    sync.sync_history(repo, DAY, DAY)
    assert len(calls) == 1


def test_force_selected_date_replaces_but_failed_fetch_preserves_old(monkeypatch, repo):
    original = pl.concat([bars(s, ratio=0.5) for s in SYMBOLS])
    repo.replace_minute_day_symbols(DAY, original)
    calls = install_provider(monkeypatch)
    result = sync.sync_history(repo, DAY, DAY, force_dates=[DAY])
    assert sorted(s for batch in calls for s in batch) == SYMBOLS
    assert result["minute_rows"] == 480
    install_provider(monkeypatch, fail=True)
    failed = sync.sync_history(repo, DAY, DAY, force_dates=[DAY])
    assert failed["minute_failed_dates"] == [str(DAY)]
    assert repo.get_minute_by_dates(SYMBOLS, [DAY]).equals(original)


def test_partial_response_does_not_replace_good_data(monkeypatch, repo):
    original = pl.concat([bars(s, ratio=0.5) for s in SYMBOLS])
    repo.replace_minute_day_symbols(DAY, original)
    install_provider(monkeypatch, partial=True)
    result = sync.sync_history(repo, DAY, DAY, force_dates=[DAY])
    assert result["minute_failed_dates"] == [str(DAY)]
    assert result["minute_rows"] == 0
    assert repo.get_minute_by_dates(SYMBOLS, [DAY]).equals(original)


def test_missing_interior_minute_is_not_complete(repo):
    reference = sync.daily_reference(repo, DAY)
    incomplete = bars(ratio=0.5).filter(pl.col("datetime").dt.time() != time(10, 0))
    assert sync.complete_symbols(incomplete, reference, DAY) == set()
    wrong_volume = bars(ratio=0.5).with_columns(pl.lit(10.0).alias("volume"))
    assert sync.complete_symbols(wrong_volume, reference, DAY) == set()


def test_tickflow_grid_with_opening_auction_is_complete(repo):
    reference = sync.daily_reference(repo, DAY)
    opening = bars(ratio=0.5).head(1).with_columns(
        pl.lit(datetime.combine(DAY, time(9, 30))).alias("datetime"),
        pl.lit(0.0).alias("volume"), pl.lit(0.0).alias("amount"),
        *[pl.lit(9.0).alias(c) for c in ("open", "high", "low", "close")],
    )
    frame = pl.concat([opening, bars(ratio=0.5)])
    assert sync.complete_symbols(frame, reference, DAY) == {SYMBOLS[0]}
    # A duplicated minute cannot stand in for a missing minute even if totals match.
    duplicate = pl.concat([frame.filter(pl.col("datetime").dt.time() != time(10, 0)), opening])
    assert sync.complete_symbols(duplicate, reference, DAY) == set()


def test_rejects_unknown_dates_and_force_outside_range(repo):
    with pytest.raises(ValueError, match="日 K"):
        sync.sync_history(repo, DAY - timedelta(days=2), DAY - timedelta(days=1))
    with pytest.raises(ValueError, match="范围"):
        sync.validate_range(DAY, DAY, [DAY + timedelta(days=1)])


def test_cancel_propagates_before_next_request(monkeypatch, repo):
    calls = install_provider(monkeypatch)

    def cancel(*_args):
        raise JobCancelledError("test")

    with pytest.raises(JobCancelledError):
        sync.sync_history(repo, DAY, DAY, on_progress=cancel)
    assert calls == []


def test_interrupted_import_resumes_from_published_batch(monkeypatch, repo):
    monkeypatch.setattr(sync, "_BATCH_SIZE", 1)
    calls = install_provider(monkeypatch)

    def cancel_on_second_request(_stage, _pct, message):
        if "补齐 2/2" in message:
            raise JobCancelledError("test")

    with pytest.raises(JobCancelledError):
        sync.sync_history(repo, DAY, DAY, on_progress=cancel_on_second_request)
    assert repo.get_minute_by_dates(SYMBOLS, [DAY]).height == 240
    sync.sync_history(repo, DAY, DAY)
    assert calls == [[SYMBOLS[0]], [SYMBOLS[1]]]


def test_legacy_lot_volume_is_explicitly_verified_and_preserved(monkeypatch, repo):
    path = repo.store.data_dir / "kline_daily" / f"date={DAY}" / "part.parquet"
    daily = pl.read_parquet(path).with_columns((pl.col("volume") / 100).alias("volume"))
    daily.write_parquet(path)
    install_provider(monkeypatch)
    sync.sync_history(repo, DAY, DAY)
    actual = repo.get_minute_by_dates(SYMBOLS, [DAY])
    assert actual["volume"].sum() == 480
    assert actual["amount"].sum() == 480000
    assert sync.complete_symbols(actual, sync.daily_reference(repo, DAY), DAY) == set(SYMBOLS)


def test_unknown_volume_unit_fails_closed(repo):
    reference = sync.daily_reference(repo, DAY)
    remote = reference.select("symbol", "close", "amount").with_columns(pl.lit(123.0).alias("volume"))
    with pytest.raises(ValueError, match="成交量"):
        sync.volume_scales(reference, remote)


def test_rounded_lots_and_vendor_correction_share_one_proven_unit(repo):
    local = sync.daily_reference(repo, DAY).with_columns(
        pl.Series("volume", [4439.0, 10971.0]),
    )
    remote = local.with_columns(pl.Series("volume", [443852.0, 972139.0]))
    assert sync.volume_scales(local, remote)["volume_scale"].to_list() == [0.01, 0.01]


def test_mixed_unproven_storage_units_are_not_guessed(repo):
    local = sync.daily_reference(repo, DAY)
    remote = local.with_columns(pl.Series("volume", [24000.0, 2400000.0]))
    with pytest.raises(ValueError, match="单位"):
        sync.volume_scales(local, remote)


@pytest.mark.parametrize("bad", ["missing", "wrong_date", "invalid_ohlc"])
def test_tushare_reference_still_requires_valid_same_day_bars(repo, bad):
    local = sync.daily_reference(repo, DAY)
    remote = local.with_columns(pl.lit(DAY).alias("date"))
    if bad == "missing":
        remote = remote.head(1)
    elif bad == "wrong_date":
        remote = remote.with_columns(pl.lit(DAY - timedelta(days=1)).alias("date"))
    else:
        remote = remote.with_columns(pl.lit(0.0).alias("high"))
    with pytest.raises(ValueError, match="Tushare"):
        sync.tushare_reference(local, remote, DAY)


def test_tushare_daily_is_authority_despite_local_price_volume_amount_conflict(monkeypatch, repo):
    calls = []

    def daily(symbols, **_kwargs):
        return pl.DataFrame({
            "symbol": symbols, "date": [DAY] * len(symbols),
            **{c: [11.0 if s == SYMBOLS[0] else 10.0 for s in symbols]
               for c in ("open", "high", "low", "close")},
            "volume": [48000.0 if s == SYMBOLS[0] else 24000.0 for s in symbols],
            "amount": [528000.0 if s == SYMBOLS[0] else 240000.0 for s in symbols],
        })

    def minute(symbols, **_kwargs):
        calls.extend(symbols)
        frame = bars(symbols[0])
        if symbols[0] == SYMBOLS[0]:
            frame = frame.with_columns(
                *[pl.lit(11.0).alias(c) for c in ("open", "high", "low", "close")],
                pl.lit(200.0).alias("volume"), pl.lit(2200.0).alias("amount"),
            )
        return frame

    monkeypatch.setattr(sync, "resolve_provider", lambda: SimpleNamespace(get_daily=daily, get_minute=minute))
    first = sync.sync_history(repo, DAY, DAY)
    assert first["minute_completed_dates"] == [str(DAY)]
    assert first["minute_source_difference_count"] == 1
    actual = repo.get_minute_by_dates([SYMBOLS[0]], [DAY])
    assert actual["close"].unique().to_list() == [5.5]
    assert actual["volume"].sum() == 48000
    assert actual["amount"].sum() == 528000
    # Persist the source reference across invocations: do not compare TS data
    # back to the conflicting local daily and refetch it on every resume.
    second = sync.sync_history(repo, DAY, DAY)
    assert second["minute_skipped_dates"] == [str(DAY)]
    assert calls == SYMBOLS
    saved = repo.get_tushare_minute_reference(DAY)
    # A partial forced response must not publish its new daily benchmark over
    # the previous successfully imported session's reference.
    monkeypatch.setattr(sync, "resolve_provider", lambda: SimpleNamespace(
        get_daily=daily, get_minute=lambda *_a, **_kw: bars().head(10),
    ))
    failed = sync.sync_history(repo, DAY, DAY, force_dates=[DAY])
    assert failed["minute_failed_dates"] == [str(DAY)]
    assert repo.get_tushare_minute_reference(DAY).equals(saved)


def test_raw_prices_are_not_accepted_as_existing_adjusted_data(repo):
    assert sync.complete_symbols(bars(), sync.daily_reference(repo, DAY), DAY) == set()


def test_current_unclosed_date_is_rejected(monkeypatch):
    monkeypatch.setattr(sync, "cn_now", lambda: datetime(2026, 7, 15, 14, 30))
    with pytest.raises(ValueError, match="收盘"):
        sync.validate_range(DAY, DAY, [])


def add_days(repo, count):
    for offset in range(1, count):
        for table in ("kline_daily", "kline_daily_enriched"):
            root = repo.store.data_dir / table
            frame = pl.read_parquet(root / f"date={DAY}" / "part.parquet")
            path = root / f"date={DAY + timedelta(days=offset)}" / "part.parquet"
            path.parent.mkdir(parents=True, exist_ok=True)
            frame.with_columns(pl.lit(DAY + timedelta(days=offset)).alias("date")).write_parquet(path)


def range_provider(monkeypatch, *, delay=0.0, truncate=False):
    calls = []
    state = {"active": 0, "peak": 0}
    lock = Lock()

    def fetch(symbols, start_time, end_time, **_kwargs):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            calls.append((symbols[0], start_time.date(), end_time.date()))
        try:
            clock_time.sleep(delay)
            frames = []
            for offset in range((end_time.date() - start_time.date()).days + 1):
                day = start_time.date() + timedelta(days=offset)
                frames.append(bars(symbols[0]).with_columns(
                    (pl.col("datetime") + pl.duration(days=(day - DAY).days)).alias("datetime"),
                ))
            frame = pl.concat(frames)
            return frame.head(240) if truncate else frame
        finally:
            with lock:
                state["active"] -= 1

    def daily(symbols, start_time, end_time, **_kwargs):
        return pl.concat([
            pl.DataFrame({
                "symbol": symbols, "date": [start_time.date() + timedelta(days=i)] * len(symbols),
                **{c: [10.0] * len(symbols) for c in ("open", "high", "low", "close")},
                "volume": [24000.0] * len(symbols), "amount": [240000.0] * len(symbols),
            }) for i in range((end_time.date() - start_time.date()).days + 1)
        ])

    monkeypatch.setattr(sync, "resolve_provider", lambda: SimpleNamespace(get_daily=daily, get_minute=fetch))
    return calls, state


def test_combines_adjacent_missing_days_into_one_request_per_symbol(monkeypatch, repo):
    add_days(repo, 3)
    calls, _state = range_provider(monkeypatch)
    result = sync.sync_history(repo, DAY, DAY + timedelta(days=2))
    assert len(calls) == 2  # Old per-day loop made six network requests.
    assert result["minute_rows"] == 1440
    assert len(result["minute_completed_dates"]) == 3
    assert all(start == DAY and end == DAY + timedelta(days=2) for _, start, end in calls)


def test_parallel_fetches_are_bounded_and_writes_stay_on_coordinator(monkeypatch, repo):
    from threading import get_ident

    monkeypatch.setattr(sync, "_WORKERS", 2)
    calls, state = range_provider(monkeypatch, delay=0.05)
    writer = get_ident()
    original = repo.replace_minute_day_symbols

    def publish(*args, **kwargs):
        assert get_ident() == writer
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, "replace_minute_day_symbols", publish)
    sync.sync_history(repo, DAY, DAY)
    assert len(calls) == 2
    assert state["peak"] == 2


def test_complete_middle_day_is_not_fetched_or_overwritten(monkeypatch, repo):
    add_days(repo, 3)
    middle = DAY + timedelta(days=1)
    complete = pl.concat([bars(s, ratio=0.5) for s in SYMBOLS]).with_columns(
        (pl.col("datetime") + pl.duration(days=1)).alias("datetime"),
    )
    repo.replace_minute_day_symbols(middle, complete)
    calls, _state = range_provider(monkeypatch)
    sync.sync_history(repo, DAY, DAY + timedelta(days=2))
    assert all(not (start <= middle <= end) for _, start, end in calls)
    assert repo.get_minute_by_dates(SYMBOLS, [middle]).equals(complete)


def test_truncated_multi_day_response_only_publishes_complete_days_and_resumes(monkeypatch, repo):
    add_days(repo, 3)
    calls, _state = range_provider(monkeypatch, truncate=True)
    result = sync.sync_history(repo, DAY, DAY + timedelta(days=2))
    assert result["minute_rows"] == 480
    assert result["minute_completed_dates"] == [str(DAY)]
    assert len(result["minute_failed_dates"]) == 2
    assert len(calls) == 2
    calls, _state = range_provider(monkeypatch)
    sync.sync_history(repo, DAY, DAY + timedelta(days=2))
    assert all(start == DAY + timedelta(days=1) for _, start, _ in calls)


def test_cancel_flushes_validated_buffer_and_never_writes_from_worker(monkeypatch, repo):
    monkeypatch.setattr(sync, "_BATCH_SIZE", 50)
    calls, _state = range_provider(monkeypatch)

    def cancel(_stage, _pct, message):
        if "补齐 2/2" in message:
            raise JobCancelledError("test")

    with pytest.raises(JobCancelledError):
        sync.sync_history(repo, DAY, DAY, on_progress=cancel)
    assert len(calls) == 1
    assert repo.get_minute_by_dates(SYMBOLS, [DAY]).height == 240
    sync.sync_history(repo, DAY, DAY)
    assert len(calls) == 2


def test_rate_limit_retries_share_cooldown_and_reduce_concurrency(monkeypatch):
    from threading import Event

    gate = sync._RequestGate(4)
    waited = []

    class NoDelay(Event):
        def wait(self, timeout=None):
            waited.append(timeout)
            gate.until = 0
            return False

    gate.stop = NoDelay()
    calls = []

    def fetch(*_args, **_kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise RuntimeError("429 rate limit with secret that must never be exposed")
        return bars()

    frame = gate.fetch(SimpleNamespace(get_minute=fetch), SYMBOLS[0], [DAY])
    assert frame.height == 240
    assert gate.requests == 3
    assert gate.retries == gate.rate_limits == 2
    assert gate.limit == 1
    assert waited


def test_cancel_during_rate_limit_backoff_prevents_retry():
    gate = sync._RequestGate(4)
    calls = []

    def fetch(*_args, **_kwargs):
        calls.append(1)
        gate.stop.set()
        raise RuntimeError("429 rate limit")

    with pytest.raises(RuntimeError, match="停止"):
        gate.fetch(SimpleNamespace(get_minute=fetch), SYMBOLS[0], [DAY])
    assert len(calls) == 1


def test_gateway_5xx_is_retried_without_exposing_error_details():
    from threading import Event

    import requests

    gate = sync._RequestGate(4)

    class NoDelay(Event):
        def wait(self, timeout=None):
            gate.until = 0
            return False

    gate.stop = NoDelay()
    calls = []

    def fetch(*_args, **_kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise requests.HTTPError("private gateway details", response=SimpleNamespace(status_code=503))
        return bars()

    assert gate.fetch(SimpleNamespace(get_minute=fetch), SYMBOLS[0], [DAY]).height == 240
    assert gate.requests == 2 and gate.retries == 1 and gate.rate_limits == 0


def test_multi_day_request_windows_are_bounded(monkeypatch, repo):
    add_days(repo, 3)
    monkeypatch.setattr(sync, "_WINDOW_DAYS", 2)
    calls, _state = range_provider(monkeypatch)
    result = sync.sync_history(repo, DAY, DAY + timedelta(days=2))
    assert all((end - start).days < 2 for _, start, end in calls)
    assert len(calls) == 4
    assert len(result["minute_completed_dates"]) == 3
