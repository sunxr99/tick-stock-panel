"""AKShare Sina A-share one-minute provider.

The Sina endpoint is queried per security.  This provider keeps that detail at
the data-provider boundary and returns the project's canonical Beijing-wall-
clock minute schema.
"""
from __future__ import annotations

import importlib.util
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime

import polars as pl

from app.data_providers.base import AssetType

logger = logging.getLogger(__name__)

_DATASETS = ("minute", "full_minute")
_CANONICAL = ["symbol", "datetime", "open", "high", "low", "close", "volume", "amount"]
# AKShare imports a native JavaScript runtime which is not thread-safe on this
# Windows Python build.  A single request worker is slower but prevents its
# process-wide native crash during full-market Sina pulls.
_WORKERS = 1


@dataclass
class _AkShareConfig:
    name: str = "akshare"
    display_name: str = "AKShare (Sina minute)"
    datasets: dict = field(default_factory=lambda: dict.fromkeys(_DATASETS))
    path: None = None
    builtin: bool = True


def availability() -> tuple[bool, str]:
    if importlib.util.find_spec("akshare") is None:
        return False, "akshare is not installed; install it to enable this provider"
    return True, "ok"


def _to_sina_symbol(symbol: str) -> str | None:
    """Map canonical ``000001.SZ`` symbols to Sina's prefixed input."""
    try:
        code, exchange = symbol.upper().rsplit(".", 1)
    except ValueError:
        return None
    prefix = {"SH": "sh", "SZ": "sz", "BJ": "bj"}.get(exchange)
    return f"{prefix}{code}" if prefix and code.isdigit() else None


def _as_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _as_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except ValueError:
        return None


class AkShareProvider:
    """Recent A-share 1-minute bars from AKShare, normalized for TSP."""

    name = "akshare"
    builtin = True
    minute_history_days = 5

    def __init__(self) -> None:
        # Import AKShare before launching the worker pool.  AKShare imports
        # optional JavaScript-runtime modules; letting several workers perform
        # that initial import concurrently can crash the native runtime.
        import akshare as ak

        self.config = _AkShareConfig()
        self._minute_fetch = ak.stock_zh_a_minute

    def close(self) -> None:
        pass

    def get_minute(
        self,
        symbols: list[str],
        start_time: datetime | None,
        end_time: datetime | None,
        asset_type: AssetType = "stock",
        freq: str = "1m",
        on_chunk_done: Callable[[int, int], None] | None = None,
    ) -> pl.DataFrame:
        if str(freq) != "1m":
            raise ValueError("AKShare plugin currently supports only 1m bars")
        if not symbols:
            return pl.DataFrame(schema={c: pl.Null for c in _CANONICAL})
        start = (start_time or datetime.now()).strftime("%Y-%m-%d 00:00:00")
        end = (end_time or datetime.now()).strftime("%Y-%m-%d 23:59:59")
        frames: list[pl.DataFrame] = []
        total = len(symbols)
        logger.info("AKShare minute pull: %d symbols, %s ~ %s", total, start, end)
        with ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="akshare-minute") as pool:
            futures = {
                pool.submit(self._fetch_one, symbol, start, end): symbol
                for symbol in symbols
            }
            for completed, future in enumerate(as_completed(futures), start=1):
                symbol = futures[future]
                try:
                    frame = future.result()
                except Exception as exc:  # individual symbols must not abort full-market repair
                    logger.warning("AKShare minute failed for %s: %s", symbol, exc)
                    frame = pl.DataFrame()
                if not frame.is_empty():
                    frames.append(frame)
                if on_chunk_done:
                    on_chunk_done(completed, total)
        if not frames:
            return pl.DataFrame(schema={c: pl.Null for c in _CANONICAL})
        return pl.concat(frames, how="vertical_relaxed").select(_CANONICAL)

    def get_intraday_batch(
        self,
        symbols: list[str],
        count: int = 300,
        asset_type: AssetType = "stock",
    ) -> pl.DataFrame:
        now = datetime.now()
        return self.get_minute(
            symbols,
            start_time=now.replace(hour=0, minute=0, second=0, microsecond=0),
            end_time=now,
            asset_type=asset_type,
        )

    def _fetch_one(self, symbol: str, start: str, end: str) -> pl.DataFrame:
        sina_symbol = _to_sina_symbol(symbol)
        if sina_symbol is None:
            return pl.DataFrame()
        raw = self._minute_fetch(symbol=sina_symbol, period="1", adjust="")
        records = raw.to_dict("records") if raw is not None and not raw.empty else []
        if not records:
            return pl.DataFrame()
        start_dt = _as_datetime(start)
        end_dt = _as_datetime(end)
        rows: list[dict] = []
        for record in records:
            dt = _as_datetime(record.get("day"))
            if (
                dt is None
                or (start_dt is not None and dt < start_dt)
                or (end_dt is not None and dt > end_dt)
            ):
                continue
            rows.append({
                "symbol": symbol,
                "datetime": dt,
                "open": _as_float(record.get("open")),
                "high": _as_float(record.get("high")),
                "low": _as_float(record.get("low")),
                "close": _as_float(record.get("close")),
                "volume": _as_float(record.get("volume")),
                "amount": _as_float(record.get("amount")),
            })
        return pl.DataFrame(rows) if rows else pl.DataFrame()

    def test_dataset(self, dataset: str, symbols: list[str] | None = None) -> dict:
        if dataset not in _DATASETS:
            raise ValueError(f"AKShare plugin does not support {dataset}")
        now = datetime.now()
        df = self.get_minute(
            (symbols or ["000001.SZ"])[:1],
            now.replace(hour=0, minute=0, second=0, microsecond=0), now,
        )
        return {
            "provider": self.name,
            "dataset": dataset,
            "rows": df.height,
            "columns": df.columns,
            "preview": df.head(5).to_dicts(),
        }
