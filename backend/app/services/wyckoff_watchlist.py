"""Persistent observation list for independently dated Wyckoff V2 events."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from uuid import uuid4

from app.config import settings

_LOCK = threading.RLock()
_INVALID = frozenset({
    "HARD_INVALIDATION", "TEST_TIMEOUT", "TEST_REJECTED",
    "NO_FOLLOW_THROUGH", "SOS_FAILED", "LPS_FAILED",
})
_TYPES = frozenset({"SOS", "LPS", "LPS_SHALLOW", "SPRING_LOW_SUPPLY", "SPRING_HIGH_EFFORT", "SPRING_NEUTRAL"})


def _path(data_dir: Path) -> Path:
    return data_dir / "user_data" / "wyckoff_watchlist.json"


def _read(data_dir: Path) -> dict[str, dict]:
    path = _path(data_dir)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("stocks"), dict):
        raise ValueError("Wyckoff 观察池数据格式错误")
    return value["stocks"]


def _write(data_dir: Path, stocks: dict[str, dict]) -> None:
    path = _path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps({"version": 1, "stocks": stocks}, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def list_rows(data_dir: Path) -> list[dict]:
    with _LOCK:
        return [dict(row) for row in _read(data_dir).values()]


def active_symbols(data_dir: Path) -> list[str]:
    with _LOCK:
        return [symbol for symbol, row in _read(data_dir).items() if row.get("status") == "active"]


def remove(data_dir: Path, symbol: str) -> bool:
    with _LOCK:
        stocks = _read(data_dir)
        row = stocks.get(symbol)
        if not row or row.get("status") != "active":
            return False
        row["status"] = "removed"
        row["exit_reason"] = "manual"
        _write(data_dir, stocks)
        return True


def signal_for_event(event: dict, as_of: str) -> str | None:
    if event.get("event_type") not in _TYPES or event.get("state") in _INVALID:
        return None
    kind = str(event["event_type"])
    state = str(event.get("state") or "")
    if event.get("confirmed_at") == as_of:
        return "Test" if state == "TEST_VALID" else ("Spring" if kind.startswith("SPRING_") else kind)
    if event.get("tested_at") == as_of and state == "TEST_VALID":
        return "Test"
    if event.get("test_candidate_at") == as_of and state == "SPRING_TEST_CANDIDATE":
        return "Test 观察"
    if event.get("detected_at") == as_of:
        if kind.startswith("SPRING_") and state in {"SPRING_DETECTED", "WAIT_TEST"}:
            return "Spring 观察"
        if kind == "SOS" and state in {"SOS_DETECTED", "SOS_CONFIRMED"}:
            return "SOS 观察"
        if kind in {"LPS", "LPS_SHALLOW"} and state.endswith("CANDIDATE"):
            return "LPS 观察"
    return None


def _age(trading_dates: list[str], first: str, as_of: str) -> int | None:
    if as_of not in trading_dates:
        return None
    if first not in trading_dates:
        return len(trading_dates) if trading_dates and first < trading_dates[0] else None
    return trading_dates.index(as_of) - trading_dates.index(first)


def _current(item: dict, dates: list[str], as_of: str, limit: int) -> bool:
    age = _age(dates, item["origin_date"], as_of)
    return item["state"] not in _INVALID and (age is None or age < limit)


def update(
    data_dir: Path, *, as_of: str, observations: dict[str, dict], trading_dates: list[str],
    max_trading_days: int | None = None,
) -> bool:
    """Merge a completed daily scan; only new same-day stages may enter the list."""
    limit = max_trading_days or settings.wyckoff_watchlist_max_trading_days
    dates = sorted(set(trading_dates))
    with _LOCK:
        stocks = _read(data_dir)
        before = json.dumps(stocks, sort_keys=True, ensure_ascii=False)
        for symbol, observation in observations.items():
            if not observation.get("checked") or observation.get("as_of") != as_of:
                continue
            row = stocks.get(symbol)
            existing_ids = set((row or {}).get("events") or {})
            events = dict((row or {}).get("events") or {})
            new_signals: list[tuple[str, str, dict]] = []
            for event in observation.get("events") or []:
                event_id = str(event.get("event_id") or "")
                if not event_id or event.get("event_type") not in _TYPES:
                    continue
                current = events.get(event_id)
                signal = signal_for_event(event, as_of)
                if current:
                    current["state"] = event.get("state")
                    if signal and row and row.get("status") == "active" and current.get("signal_date") != as_of:
                        current.update(signal=signal, signal_date=as_of, price=observation.get("price"))
                        new_signals.append((as_of, event_id, current))
                elif signal:
                    origin = str(event.get("detected_at") or as_of)
                    events[event_id] = {
                        "event_id": event_id, "origin_date": origin, "signal": signal,
                        "signal_date": as_of, "price": observation.get("price"),
                        "state": event.get("state"),
                    }
                    new_signals.append((as_of, event_id, events[event_id]))
            if row is None and not new_signals:
                continue
            if row is None:
                first = new_signals[0][2]
                row = {
                    "stock_code": symbol, "stock_name": observation.get("name") or "",
                    "added_date": as_of, "initial_signal": first["signal"],
                    "status": "active", "exit_reason": None, "events": events,
                }
                stocks[symbol] = row
            elif row.get("status") != "active" and any(
                item[1] not in (row.get("events") or {}) for item in new_signals
            ):
                row.update(status="active", exit_reason=None, added_date=as_of,
                           initial_signal=new_signals[0][2]["signal"])
            elif row.get("status") == "active" and any(item[1] not in existing_ids for item in new_signals):
                if not any(_current(events[event_id], dates, as_of, limit) for event_id in existing_ids):
                    row.update(added_date=as_of, initial_signal=new_signals[0][2]["signal"])
            row["events"] = events
            if row.get("status") != "active":
                continue
            if observation.get("name"):
                row["stock_name"] = observation["name"]
            row["last_check_date"] = as_of
            row["latest_detection"] = [
                {"event_id": event.get("event_id"), "event_type": event.get("event_type"),
                 "state": event.get("state")}
                for event in observation.get("events") or []
            ]
            active_event = observation.get("active_event")
            row["latest_active_event"] = (
                {"event_id": active_event.get("event_id"), "event_type": active_event.get("event_type"),
                 "state": active_event.get("state"), "detected_at": active_event.get("detected_at"),
                 "reason": active_event.get("reason")}
                if isinstance(active_event, dict) and active_event.get("event_type") in _TYPES
                and active_event.get("state") not in _INVALID else None
            )
            if new_signals:
                latest = new_signals[-1][2]
                row.update(latest_signal=latest["signal"], latest_signal_date=latest["signal_date"],
                           signal_price=latest["price"], event_id=latest["event_id"])
            valid = [item for item in events.values() if _current(item, dates, as_of, limit)]
            if valid:
                latest = max(valid, key=lambda item: (
                    item["signal_date"], item["event_id"] == row.get("event_id"), item["event_id"],
                ))
                row.update(latest_signal=latest["signal"], latest_signal_date=latest["signal_date"],
                           signal_price=latest["price"], event_id=latest["event_id"])
            elif events:
                row["status"] = "removed"
                row["exit_reason"] = (
                    "invalidated" if all(item["state"] in _INVALID for item in events.values()) else "expired"
                )
            age = _age(dates, row["added_date"], as_of)
            row["observed_trading_days"] = age + 1 if age is not None else None
        changed = json.dumps(stocks, sort_keys=True, ensure_ascii=False) != before
        if changed:
            _write(data_dir, stocks)
        return changed
