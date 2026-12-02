"""Read-only chart replay and presentation of existing V2 evidence."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict
from datetime import date
from pathlib import Path
from threading import Lock

import polars as pl

from app.wyckoff.v2 import WyckoffV2Config, analyze_wyckoff_v2
from app.wyckoff.v2.replay_archive import AnalysisArchive, RangeScanArchive

_cache: OrderedDict[tuple, object] = OrderedDict()
_lock = Lock()

_TERMINAL_STATES = {
    "SPRING_CONFIRMED", "HARD_INVALIDATION", "TEST_TIMEOUT", "TEST_REJECTED",
    "NO_FOLLOW_THROUGH", "SOS_CONFIRMED", "SOS_FAILED", "LPS_CONFIRMED",
    "LPS_CLASSIC_CONFIRMED", "LPS_SHALLOW_CONFIRMED", "LPS_FAILED",
    "LPS_OBSERVATION_ENDED",
}


def _state_intervals(analysis, dates: list[str]) -> list[dict]:
    """Turn recorded closed-bar transitions into inclusive trading-day spans."""
    day_index = {day: index for index, day in enumerate(dates)}
    event_map = {event.event_id: event for event in analysis.events}
    histories: dict[tuple[str, str], dict[str, object]] = {}
    for transition in analysis.state_transitions:
        if transition.at not in day_index or transition.event_id not in event_map:
            continue
        key = (transition.kind, transition.event_id)
        # Only the last state reached on a closed bar is visible for that day.
        histories.setdefault(key, {})[transition.at] = transition
    intervals = []
    for (kind, event_id), by_day in histories.items():
        event = event_map[event_id]
        if not (event.event_type.startswith("SPRING_") or event.event_type == "SOS" or event.event_type.startswith("LPS")):
            continue
        changes = [by_day[day] for day in sorted(by_day)]
        for position, change in enumerate(changes):
            start_index = day_index[change.at] + (1 if change.state == "LPS_OBSERVATION" else 0)
            next_index = day_index[changes[position + 1].at] if position + 1 < len(changes) else len(dates)
            if start_index >= next_index:
                continue
            terminal = change.state in _TERMINAL_STATES
            end_index = start_index if terminal else max(start_index, next_index - 1)
            intervals.append({
                "event_id": event_id, "parent_event_id": change.parent_event_id,
                "range_id": change.range_id, "event_type": event.event_type,
                "kind": kind, "state": change.state,
                "cause": change.cause,
                "track": "Spring" if event.event_type.startswith("SPRING_") else "SOS/LPS",
                "start_at": dates[start_index], "end_at": dates[end_index],
                "ongoing": not terminal and position == len(changes) - 1,
            })
    return sorted(intervals, key=lambda item: (item["start_at"], item["event_id"], item["kind"]))


def _test_rows(check: dict, spring_low: float | None, bar: dict, cfg: WyckoffV2Config) -> list[dict]:
    """Format recorded verdicts; do not evaluate strategy conditions here."""
    definitions = {
        "spring_low_valid": ("Spring 低点保护", bar.get("low"), f"> {spring_low if spring_low is not None else '—'}"),
        "support_valid": ("收盘支撑位置", bar.get("close"), f">= {check['support_floor']:.6g}" if check.get("support_floor") is not None else None),
        "volume_contraction": (
            "成交量收缩", {"RVOL20": check.get("rvol20"), "相对 Spring": check.get("rvol_spring")},
            f"RVOL20 <= {cfg.spring_test_normal_volume_ratio} 或 (相对 Spring <= {cfg.spring_test_volume_to_spring_max} 且 RVOL20 <= {cfg.spring_test_high_effort_volume_to_normal_max})",
        ),
        "spring_spread_valid": ("相对 Spring 波幅", check.get("spread_to_spring"), f"<= {cfg.spring_test_spread_ratio_max}"),
        "spread_valid": ("TR / 前日 ATR", check.get("range_atr"), f"<= {cfg.spring_test_range_atr_max}"),
        "support_distance_valid": ("低点距支撑 / 固定 ATR", check.get("distance_to_support_atr"), f"<= {cfg.spring_test_max_distance_atr}"),
        "negative_valid": ("负面过滤", check.get("negative_reasons", []), "无负面过滤原因"),
    }
    return [
        {"key": key, "label": definitions.get(key, (key,))[0],
         "actual": definitions.get(key, (key, None, None))[1],
         "threshold": definitions.get(key, (key, None, None))[2], "passed": passed}
        for key, passed in check.get("checks", {}).items()
    ]


def build_wyckoff_timeline(repo, symbol: str, as_of: date, history_start: date | None = None) -> dict:
    """Replay only bars available at the requested cutoff. No selection/watchlist writes."""
    cfg = WyckoffV2Config(range_detection_mode="adaptive")
    # Replay from the earliest locally available bar so the first displayed
    # bars have their original range history and event-chain anchors.
    frame = repo.get_daily(symbol, date(1990, 1, 1), as_of)
    if frame is None or frame.is_empty():
        return {"symbol": symbol, "as_of": as_of.isoformat(), "status": "no_data", "v2_events": [], "checks": [], "state_intervals": []}
    frame = frame.filter(pl.col("date") <= as_of).sort("date").unique("date", keep="last", maintain_order=True).to_pandas()
    if frame.empty:
        return {"symbol": symbol, "as_of": as_of.isoformat(), "status": "no_data", "v2_events": [], "checks": [], "state_intervals": []}
    root = Path(repo.store.data_dir) / "wyckoff_v2_range_archive"
    archive = AnalysisArchive(root, symbol, cfg, frame)
    key = (symbol, archive.input_digest, archive.config_digest)
    with _lock:
        analysis = _cache.get(key)
        if analysis is not None:
            _cache.move_to_end(key)
    if analysis is None:
        analysis = archive.load()
        if analysis is None:
            # Read the existing range archive without flushing or replacing it.
            analysis = analyze_wyckoff_v2(symbol, frame, cfg, range_archive=RangeScanArchive(root, symbol, cfg))
        with _lock:
            _cache[key] = analysis
            while len(_cache) > 16:
                _cache.popitem(last=False)
    cutoff = str(frame["date"].iloc[-1])[:10]
    dates = [str(value)[:10] for value in frame["date"]]
    visible_start = history_start.isoformat() if history_start else dates[max(0, len(dates) - 320)]
    visible_dates = [day for day in dates if day >= visible_start]
    intervals = []
    for interval in _state_intervals(analysis, dates):
        if interval["end_at"] >= visible_start:
            intervals.append({**interval, "start_at": max(interval["start_at"], visible_start)})
    visible_event_ids = {interval["event_id"] for interval in intervals}
    milestones = ("detected_at", "test_candidate_at", "tested_at", "confirmed_at", "invalidated_at")
    events = [
        asdict(event) for event in analysis.events
        if event.event_id in visible_event_ids
        or any(getattr(event, field) is not None and getattr(event, field) >= visible_start for field in milestones)
    ]
    event_map = {event.event_id: event for event in analysis.events}
    checks = []
    bar = frame.iloc[-1].to_dict()
    for check in analysis.diagnostics.get("spring_test_checks", []):
        if check["date"] == cutoff:
            event = event_map.get(check["event_id"])
            spring_bars = frame.loc[frame["date"].astype(str).str[:10] == event.detected_at] if event else frame.iloc[:0]
            spring_low = float(spring_bars.iloc[0]["low"]) if not spring_bars.empty else None
            checks.append({**check, "kind": "spring_test", "conditions": _test_rows(check, spring_low, bar, cfg)})
    for check in analysis.diagnostics.get("lps_negative_checks", []):
        if check["date"] == cutoff:
            # The engine does not record parent IDs for these rejected probes.
            checks.append({**check, "kind": "lps_negative", "conditions": []})
    selected = analysis.diagnostics.get("selected_range")
    trading_range = {
        **selected, "quality_score": selected.get("quality"),
        "mid": (selected["support"] + selected["resistance"]) / 2,
    } if selected else None
    range_candidates = [
        {key: candidate.get(key) for key in (
            "window", "quality", "support_tests", "resistance_tests", "inside_ratio",
            "drift_width_ratio", "slope_width_ratio", "rejection_reasons",
        )}
        for candidate in analysis.diagnostics.get("range_candidates", [])
        if isinstance(candidate, dict)
    ]
    return {
        "symbol": symbol, "as_of": cutoff, "status": "ok", "v2_events": events,
        "trading_range": trading_range, "range_candidates": range_candidates,
        "multi_range": analysis.diagnostics.get("multi_range", {}),
        "checks": checks, "config": asdict(cfg),
        "history_start": visible_start, "history_bars": len(visible_dates),
        "state_intervals": intervals,
    }
