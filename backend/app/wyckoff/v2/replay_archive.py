"""Reusable adaptive range scans for overlapping daily replay windows."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from app.wyckoff.v2.config import WyckoffV2Config
from app.wyckoff.v2.models import (
    EntrySignal,
    TradingRangeSnapshot,
    WyckoffEvent,
    WyckoffStateTransition,
    WyckoffV2Analysis,
)
from app.wyckoff.v2.range_engine import (
    AdaptiveRangeCandidate,
    AdaptiveRangeScan,
    RangeInputs,
    scan_adaptive_ranges,
)

_ARCHIVE_VERSION = 4
_ANALYSIS_ARCHIVE_VERSION = 4


@lru_cache(maxsize=1)
def _algorithm_digest() -> str:
    """Invalidate persisted analyses when any V2 implementation file changes."""
    digest = hashlib.sha256()
    for path in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _config_digest(cfg: WyckoffV2Config) -> str:
    digest = hashlib.sha256()
    digest.update(json.dumps(asdict(cfg), sort_keys=True, allow_nan=False).encode())
    digest.update(_algorithm_digest().encode())
    return digest.hexdigest()


class AnalysisArchive:
    """Persist exact full-replay results for an unchanged OHLCV input."""

    def __init__(self, root: Path, symbol: str, cfg: WyckoffV2Config, frame: pd.DataFrame) -> None:
        self.symbol = symbol
        self.path = Path(root) / f"{hashlib.sha256(symbol.encode()).hexdigest()}.analysis.json.gz"
        self.config_digest = _config_digest(cfg)
        columns = ("date", "open", "high", "low", "close", "volume")
        if cfg.lps_negative_filter_enabled or cfg.spring_test_negative_filter_enabled:
            optional = ("signal_limit_down", "raw_close", "limit_down", "has_price_limit")
            columns = (*columns, *(column for column in optional if column in frame.columns))
        self.input_digest = hashlib.sha256(
            pd.util.hash_pandas_object(frame.loc[:, columns], index=False).to_numpy().tobytes()
        ).hexdigest()

    def load(self) -> WyckoffV2Analysis | None:
        try:
            with gzip.open(self.path, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
            if (
                payload.get("version") != _ANALYSIS_ARCHIVE_VERSION
                or payload.get("symbol") != self.symbol
                or payload.get("config_digest") != self.config_digest
                or payload.get("input_digest") != self.input_digest
            ):
                return None
            analysis = payload["analysis"]
            analysis_digest = hashlib.sha256(
                json.dumps(analysis, sort_keys=True, allow_nan=False).encode()
            ).hexdigest()
            if analysis_digest != payload.get("analysis_digest"):
                return None
            events = tuple(WyckoffEvent(
                **{**event, "range_snapshot": TradingRangeSnapshot(**event["range_snapshot"])}
            ) for event in analysis["events"])
            entries = tuple(EntrySignal(**entry) for entry in analysis["entries"])
            diagnostics = analysis["diagnostics"]
            for candidate in diagnostics.get("range_candidates", []):
                candidate["rejection_reasons"] = tuple(candidate["rejection_reasons"])
            transitions = tuple(WyckoffStateTransition(**item) for item in analysis["state_transitions"])
            return WyckoffV2Analysis(self.symbol, events, entries, diagnostics, transitions)
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            return None

    def save(self, analysis: WyckoffV2Analysis) -> None:
        content = asdict(analysis)
        payload = {
            "version": _ANALYSIS_ARCHIVE_VERSION,
            "symbol": self.symbol,
            "config_digest": self.config_digest,
            "input_digest": self.input_digest,
            "analysis": content,
            "analysis_digest": hashlib.sha256(
                json.dumps(content, sort_keys=True, allow_nan=False).encode()
            ).hexdigest(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.{uuid4().hex}.tmp")
        try:
            with gzip.open(temporary, "wt", encoding="utf-8") as handle:
                json.dump(payload, handle, allow_nan=False, separators=(",", ":"))
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)


class RangeScanArchive:
    """Cache completed-bar range scans while replaying event state from scratch.

    The strategy's 320-bar input rolls forward daily. An old event-state
    checkpoint cannot be resumed safely after its first bar disappears, but
    a scan whose entire price/ATR dependency is unchanged can be reused.
    """

    def __init__(self, root: Path, symbol: str, cfg: WyckoffV2Config) -> None:
        self.symbol = symbol
        self.path = Path(root) / f"{hashlib.sha256(symbol.encode()).hexdigest()}.json.gz"
        self.config_digest = _config_digest(cfg)
        self.previous: dict[str, dict] = {}
        self.current: dict[str, dict] = {}
        self.hits = 0
        self.misses = 0
        try:
            with gzip.open(self.path, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
            if (
                payload.get("version") == _ARCHIVE_VERSION
                and payload.get("symbol") == symbol
                and payload.get("config_digest") == self.config_digest
                and isinstance(payload.get("records"), dict)
            ):
                self.previous = payload["records"]
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _signature(self, inputs: RangeInputs, index: int, cfg: WyckoffV2Config) -> str:
        # ATR needs the previous close before its rolling window; swings and
        # quantiles only read bars within the largest candidate window.
        width = max(max(cfg.adaptive_range_windows), int(cfg.atr_window) + 1)
        start = max(0, index - width)
        digest = hashlib.sha256()
        dates = np.asarray(inputs.dates[start:index], dtype="datetime64[ns]")
        digest.update(np.ascontiguousarray(dates.view(np.int64)).tobytes())
        for values in (inputs.high, inputs.low, inputs.close):
            digest.update(np.ascontiguousarray(values[start:index], dtype=np.float64).tobytes())
        digest.update(np.float64(inputs.atr[index - 1]).tobytes())
        return digest.hexdigest()

    def scan(self, inputs: RangeInputs, index: int, cfg: WyckoffV2Config) -> AdaptiveRangeScan:
        try:
            occurred_at = str(np.datetime64(inputs.dates[index], "D"))
            signature = self._signature(inputs, index, cfg)
        except (TypeError, ValueError):
            self.misses += 1
            return scan_adaptive_ranges(inputs, index, cfg)
        record = self.previous.get(occurred_at)
        # The last scan also supplies per-window diagnostics, so calculate it.
        if (
            index != len(inputs.dates) - 1
            and isinstance(record, dict)
            and record.get("signature") == signature
        ):
            try:
                selected = record.get("selected")
                if selected is not None and not isinstance(selected, dict):
                    raise ValueError("invalid archived range")
                selected_digest = hashlib.sha256(
                    json.dumps(selected, sort_keys=True, allow_nan=False).encode()
                ).hexdigest()
                if selected_digest != record.get("selected_digest"):
                    raise ValueError("archived range checksum mismatch")
                candidates = record["candidates"]
                candidates_digest = hashlib.sha256(
                    json.dumps(candidates, sort_keys=True, allow_nan=False).encode()
                ).hexdigest()
                if candidates_digest != record.get("candidates_digest"):
                    raise ValueError("archived candidates checksum mismatch")
                restored = tuple(AdaptiveRangeCandidate(**{
                    **item, "rejection_reasons": tuple(item["rejection_reasons"]),
                }) for item in candidates)
                snapshot = TradingRangeSnapshot(**selected) if isinstance(selected, dict) else None
                self.current[occurred_at] = record
                self.hits += 1
                return AdaptiveRangeScan(snapshot, restored)
            except (KeyError, TypeError, ValueError):
                pass
        result = scan_adaptive_ranges(inputs, index, cfg)
        selected = asdict(result.selected) if result.selected is not None else None
        # Historical events only need qualified alternatives. The last day is
        # always rescanned above and still returns every rejection diagnostic.
        candidates = [asdict(candidate) for candidate in result.candidates if not candidate.rejection_reasons]
        self.current[occurred_at] = {
            "signature": signature,
            "selected": selected,
            "candidates": candidates,
            "candidates_digest": hashlib.sha256(
                json.dumps(candidates, sort_keys=True, allow_nan=False).encode()
            ).hexdigest(),
            "selected_digest": hashlib.sha256(
                json.dumps(selected, sort_keys=True, allow_nan=False).encode()
            ).hexdigest(),
        }
        self.misses += 1
        return result

    def flush(self) -> None:
        if not self.current or self.current == self.previous:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.{uuid4().hex}.tmp")
        try:
            with gzip.open(temporary, "wt", encoding="utf-8") as handle:
                json.dump({
                    "version": _ARCHIVE_VERSION,
                    "symbol": self.symbol,
                    "config_digest": self.config_digest,
                    "records": self.current,
                }, handle, allow_nan=False, separators=(",", ":"))
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
