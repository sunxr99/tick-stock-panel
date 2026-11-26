"""Tushare-compatible proxy provider for raw daily and minute bars."""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from threading import local
from typing import Any

import polars as pl

from app.config import settings
from app.data_providers.normalizer import normalize_daily, to_polars

logger = logging.getLogger(__name__)

_MINUTE_COLUMNS = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
_MINUTE_WINDOW_DAYS = 20


@dataclass(frozen=True)
class _Config:
    datasets: dict[str, object] = field(
        default_factory=lambda: {"daily": {}, "minute": {}}
    )


def availability() -> tuple[bool, str]:
    """Check local SDK and .env configuration without making a network request."""
    if not (settings.tushare_token or "").strip():
        return False, "未配置 TUSHARE_TOKEN (此插件仅读取 .env / 环境变量)"
    if not (settings.tushare_api_url or "").strip():
        return False, "未配置 TUSHARE_API_URL"
    try:
        import tushare  # noqa: F401
    except ImportError:
        return False, "未安装 tushare; 请执行 uv sync"
    return True, "ok"


class TushareProxyProvider:
    """Fetch A-share daily and minute bars through a Tushare-compatible proxy.

    The SDK has no public base-URL argument.  The proxy therefore uses the
    same private URL override required by the compatible gateway.
    """

    name = "tushare_proxy"
    builtin = True

    def __init__(self, client_factory: Callable[[], Any] | None = None) -> None:
        self.config = _Config()
        self._client_factory = client_factory or _create_client
        self._thread_client = local()

    def _client(self):
        """Reuse SDK clients without sharing mutable client state across workers."""
        if not hasattr(self._thread_client, "client"):
            self._thread_client.client = self._client_factory()
        return self._thread_client.client

    def close(self) -> None:
        client = getattr(self._thread_client, "client", None)
        if client is not None and callable(getattr(client, "close", None)):
            client.close()
        self._thread_client = local()

    def get_daily(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """Fetch daily bars in one full-market request per weekday.

        Tushare's daily endpoint supports a trade-date request covering the
        entire market.  This is substantially less request-heavy than making a
        separate range request for every symbol during a batch sync.
        """
        if not symbols:
            return pl.DataFrame()
        end = (end_time or datetime.now()).date()
        start = (start_time or (datetime.now() - timedelta(days=365))).date()
        if start > end:
            return pl.DataFrame()

        wanted = set(symbols)
        days = list(_weekdays(start, end))
        client = self._client()
        frames: list[pl.DataFrame] = []
        for index, day in enumerate(days, start=1):
            raw = client.daily(trade_date=day.strftime("%Y%m%d"))
            frame = to_polars(raw)
            if not frame.is_empty() and {"ts_code", "trade_date"}.issubset(frame.columns):
                frame = frame.filter(pl.col("ts_code").is_in(wanted))
                if not frame.is_empty():
                    # Tushare uses YYYYMMDD strings, which a generic Date cast
                    # cannot parse. Never substitute the requested day for a
                    # missing/invalid response date: validation must fail closed.
                    if frame.schema["trade_date"] != pl.Date:
                        frame = frame.with_columns(pl.coalesce(
                            pl.col("trade_date").cast(pl.String).str.strptime(pl.Date, "%Y%m%d", strict=False),
                            pl.col("trade_date").cast(pl.Date, strict=False),
                        ).alias("trade_date"))
                    # A-share daily uses hands and thousand yuan; the internal
                    # provider contract requires shares and yuan.
                    frame = _scale_daily_units(frame)
                    normalized = normalize_daily(frame, source=self.name).filter(pl.col("date") == day)
                    if not normalized.is_empty():
                        frames.append(normalized)
            if on_chunk_done:
                on_chunk_done(index, len(days))
        return pl.concat(frames, how="diagonal_relaxed") if frames else pl.DataFrame()

    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: str = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        """Fetch per-symbol minute bars, splitting windows below 8,000 rows."""
        if not symbols:
            return pl.DataFrame()
        end = end_time or datetime.now()
        start = start_time or (end - timedelta(days=_MINUTE_WINDOW_DAYS))
        if start > end:
            return pl.DataFrame()

        windows = list(_minute_windows(start, end))
        client = self._client()
        frames: list[pl.DataFrame] = []
        total = len(symbols) * len(windows)
        current = 0
        for symbol in symbols:
            for window_start, window_end in windows:
                current += 1
                raw = client.stk_mins(
                    ts_code=symbol,
                    start_date=_minute_time(window_start),
                    end_date=_minute_time(window_end),
                    freq=_minute_frequency(freq),
                )
                frame = _normalize_minute(raw, symbol)
                if not frame.is_empty():
                    frames.append(frame)
                if on_chunk_done:
                    on_chunk_done(current, total)
        if not frames:
            return pl.DataFrame()
        return pl.concat(frames, how="diagonal_relaxed").unique(
            subset=["symbol", "datetime"], keep="last"
        ).sort("symbol", "datetime")

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        symbols = symbols or ["600000.SH"]
        if dataset == "daily":
            frame = self.get_daily(symbols, datetime.now() - timedelta(days=7), datetime.now())
        elif dataset == "minute":
            frame = self.get_minute(symbols, datetime.now() - timedelta(days=1), datetime.now())
        else:
            raise ValueError(f"Tushare 中转不支持数据集: {dataset}")
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": frame.height,
            "columns": frame.columns,
            "preview": frame.head(5).to_dicts(),
        }


def _create_client() -> Any:
    import pandas as pd
    import requests
    from tushare.pro.client import DataApi

    class PooledDataApi(DataApi):
        """Keep the SDK API contract, pooling HTTP per thread and exposing 429.

        The SDK's requests.post creates a new connection for every call and
        returns an empty frame on HTTP errors, hiding rate-limit responses.
        """

        def __init__(self) -> None:
            super().__init__((settings.tushare_token or "").strip(), timeout=30)
            self._transport = requests.Session()
            self._endpoint = settings.tushare_api_url.rstrip("/")
            self._proxy_token = (settings.tushare_token or "").strip()

        def query(self, api_name, fields="", **kwargs):
            response = self._transport.post(
                f"{self._endpoint}/{api_name}",
                json={"api_name": api_name, "token": self._proxy_token, "params": kwargs, "fields": fields},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("code") != 0:
                raise RuntimeError(str(payload.get("msg") or "Tushare 请求失败"))
            data = payload["data"]
            return pd.DataFrame(data["items"], columns=data["fields"])

        def close(self) -> None:
            self._transport.close()

        def __del__(self) -> None:
            # A worker's thread-local client is released when its pool exits.
            transport = self.__dict__.get("_transport")
            if transport is not None:
                transport.close()

    return PooledDataApi()


def _weekdays(start: date, end: date) -> Iterable[date]:
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


def _minute_windows(start: datetime, end: datetime) -> Iterable[tuple[datetime, datetime]]:
    current = start
    while current <= end:
        window_end = min(current + timedelta(days=_MINUTE_WINDOW_DAYS), end)
        yield current, window_end
        current = window_end + timedelta(microseconds=1)


def _minute_frequency(freq: str) -> str:
    digits = "".join(char for char in str(freq) if char.isdigit())
    return f"{digits or '1'}min"


def _minute_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _scale_daily_units(frame: pl.DataFrame) -> pl.DataFrame:
    expressions: list[pl.Expr] = []
    if "vol" in frame.columns:
        expressions.append((pl.col("vol").cast(pl.Float64, strict=False) * 100).alias("vol"))
    if "amount" in frame.columns:
        expressions.append((pl.col("amount").cast(pl.Float64, strict=False) * 1_000).alias("amount"))
    return frame.with_columns(expressions) if expressions else frame


def _normalize_minute(raw: Any, symbol: str) -> pl.DataFrame:
    frame = to_polars(raw)
    if frame.is_empty() or "trade_time" not in frame.columns:
        return pl.DataFrame()
    if frame.schema["trade_time"] == pl.String:
        datetime_expr = pl.col("trade_time").str.to_datetime(strict=False)
    else:
        datetime_expr = pl.col("trade_time").cast(pl.Datetime, strict=False)
    frame = frame.with_columns(
        pl.lit(symbol).alias("symbol"),
        datetime_expr.alias("datetime"),
    )
    for column in ("open", "high", "low", "close", "vol", "amount"):
        if column in frame.columns:
            frame = frame.with_columns(pl.col(column).cast(pl.Float64, strict=False))
    frame = frame.rename({"vol": "volume"} if "vol" in frame.columns else {})
    keep = [column for column in _MINUTE_COLUMNS if column in frame.columns]
    return frame.select(keep).drop_nulls(subset=["symbol", "datetime"])
