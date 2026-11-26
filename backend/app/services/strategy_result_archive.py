"""Durable, parameter-aware archives for completed daily strategy runs.

The live ``strategy_cache`` keeps the latest screen responsive.  This module
keeps immutable-by-key snapshots so expensive daily calculations (notably the
Wyckoff VP enrichment) are reused when the same date and configuration are
requested again.  A forced run writes the same key atomically and replaces its
previous result.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

_ROOT = "strategy_result_archive"
_SCHEMA_VERSION = 1


def _json_value(value: Any) -> Any:
    """Return a JSON-safe copy without allowing NaN into an archive."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return value


def signature(
    *,
    strategy_id: str,
    asset_type: str,
    timeframe: str,
    pool: list[str] | None,
    params: dict[str, Any],
    overrides: dict[str, Any],
) -> str:
    """Stable key for inputs that can change a strategy result."""
    payload = _json_value({
        "strategy_id": strategy_id,
        "asset_type": asset_type,
        "timeframe": timeframe,
        "pool": pool,
        "params": params,
        "overrides": overrides,
    })
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _path(data_dir: Path, *, as_of: str, strategy_id: str, input_signature: str) -> Path:
    # quote keeps user-defined IDs from escaping the archive root on Windows.
    strategy_dir = f"strategy={quote(strategy_id, safe='-_.')}"
    return data_dir / _ROOT / f"date={as_of}" / strategy_dir / f"{input_signature}.json"


def _metadata(path: Path, data_dir: Path, status: str) -> dict[str, str]:
    return {"status": status, "path": str(path.relative_to(data_dir))}


def read_result(
    data_dir: Path,
    *,
    as_of: str,
    strategy_id: str,
    input_signature: str,
) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Read one exact archive.  Malformed or mismatched files are cache misses."""
    path = _path(data_dir, as_of=as_of, strategy_id=strategy_id, input_signature=input_signature)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        return None

    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if (
        payload.get("schema_version") != _SCHEMA_VERSION
        or payload.get("as_of") != as_of
        or payload.get("strategy_id") != strategy_id
        or payload.get("input_signature") != input_signature
        or not isinstance(result, dict)
    ):
        return None
    return result, _metadata(path, data_dir, "hit")


def write_result(
    data_dir: Path,
    *,
    as_of: str,
    strategy_id: str,
    input_signature: str,
    result: dict[str, Any],
) -> dict[str, str]:
    """Atomically replace the archive for an exact strategy input key."""
    path = _path(data_dir, as_of=as_of, strategy_id=strategy_id, input_signature=input_signature)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": _SCHEMA_VERSION,
        "as_of": as_of,
        "strategy_id": strategy_id,
        "input_signature": input_signature,
        "saved_at": datetime.now().astimezone().isoformat(),
        "result": _json_value(result),
    }
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return _metadata(path, data_dir, "computed")
