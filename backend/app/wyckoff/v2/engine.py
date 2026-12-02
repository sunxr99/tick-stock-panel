# ruff: noqa: RUF001
"""Closed-bar event state machine for the independent Wyckoff v2 engine."""

from __future__ import annotations

from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any

import pandas as pd

from app.wyckoff.v2.config import WyckoffV2Config
from app.wyckoff.v2.diagnostics import summarize_events
from app.wyckoff.v2.entry_policy import entry_from_event
from app.wyckoff.v2.event_detector import evr_candidate, sos_candidate, spring_candidate
from app.wyckoff.v2.features import clv, median_volume_before, numeric, prepare_ohlcv
from app.wyckoff.v2.lps_rejection import evaluate_lps_rejection
from app.wyckoff.v2.models import (
    EntrySignal,
    TradingRangeSnapshot,
    WyckoffEvent,
    WyckoffStateTransition,
    WyckoffV2Analysis,
)
from app.wyckoff.v2.range_diagnostics import multi_range_diagnostics, record_range_scan
from app.wyckoff.v2.range_engine import (
    identify_range_before,
    prepare_range_inputs,
    scan_adaptive_ranges,
)
from app.wyckoff.v2.research_features import finite_research, spring_snapshot, test_snapshot
from app.wyckoff.v2.spring_test import evaluate_spring_test
from app.wyckoff.v2.state_machine import is_terminal

if TYPE_CHECKING:
    from app.wyckoff.v2.replay_archive import RangeScanArchive


def _date(frame: pd.DataFrame, index: int) -> str:
    return str(pd.Timestamp(frame["date"].iloc[index]).date())


def _event_id(symbol: str, event_type: str, occurred_at: str) -> str:
    return f"{symbol}:{event_type}:{occurred_at}"


def _event(
    symbol: str,
    event_type: str,
    state: str,
    occurred_at: str,
    trading_range: TradingRangeSnapshot,
    *,
    parent_event_id: str | None = None,
    invalidation: float | None = None,
    reason: str = "",
    metrics: dict[str, float] | None = None,
    research: dict[str, object] | None = None,
    range_diagnostics: dict | None = None,
) -> WyckoffEvent:
    return WyckoffEvent(
        event_id=_event_id(symbol, event_type, occurred_at),
        symbol=symbol,
        event_type=event_type,
        range_id=trading_range.range_id,
        state=state,
        detected_at=occurred_at,
        range_snapshot=trading_range,
        parent_event_id=parent_event_id,
        invalidation=invalidation,
        reason=reason,
        metrics=metrics or {},
        research=finite_research(research or {}),
        range_diagnostics=range_diagnostics or {},
    )


def _replace_event(events: list[WyckoffEvent], event_id: str, **changes: Any) -> WyckoffEvent:
    for position, event in enumerate(events):
        if event.event_id == event_id:
            updated = replace(event, **changes)
            events[position] = updated
            return updated
    raise KeyError(event_id)


def _bar(frame: pd.DataFrame, index: int) -> tuple[float, float, float, float, float]:
    row = frame.iloc[index]
    return tuple(float(row[column]) for column in ("open", "high", "low", "close", "volume"))


def _expired(index: int, start_index: int, bars: int) -> bool:
    return index - start_index > max(int(bars), 0)


def _ranges_match(current: TradingRangeSnapshot, previous: TradingRangeSnapshot) -> bool:
    """Recognize a rolling observation of the same structural trading range."""
    scale = max(current.atr, previous.atr, 1e-9)
    support_distance = abs(current.support - previous.support) / scale
    resistance_distance = abs(current.resistance - previous.resistance) / scale
    current_start = pd.Timestamp(current.window_start)
    current_end = pd.Timestamp(current.window_end)
    previous_start = pd.Timestamp(previous.window_start)
    previous_end = pd.Timestamp(previous.window_end)
    overlap = max(0, (min(current_end, previous_end) - max(current_start, previous_start)).days + 1)
    shortest = max(1, min((current_end - current_start).days + 1, (previous_end - previous_start).days + 1))
    return support_distance <= 1.0 and resistance_distance <= 1.0 and overlap / shortest >= 0.60


def _identify_range_id(
    symbol: str,
    current: TradingRangeSnapshot,
    known_ranges: list[TradingRangeSnapshot],
    *,
    update_match: bool = False,
) -> TradingRangeSnapshot:
    for position in range(len(known_ranges) - 1, -1, -1):
        previous = known_ranges[position]
        if _ranges_match(current, previous):
            identified = replace(current, range_id=previous.range_id)
            if update_match:
                known_ranges[position] = identified
            return identified
    range_id = f"{symbol}:range:{len(known_ranges) + 1}:{current.window_start}"
    identified = replace(current, range_id=range_id)
    known_ranges.append(identified)
    return identified


def analyze_wyckoff_v2(
    symbol: str,
    source: pd.DataFrame,
    cfg: WyckoffV2Config | None = None,
    *,
    full_replay: bool = False,
    range_archive: RangeScanArchive | None = None,
) -> WyckoffV2Analysis:
    """Replay OHLCV in order and return independently-derived event chains.

    Every range is built from bars strictly before its event bar.  The function
    has no dependency on legacy trigger/stage/score output.
    """
    cfg = cfg or WyckoffV2Config()
    frame = prepare_ohlcv(source, include_limit_data=cfg.lps_negative_filter_enabled or cfg.spring_test_negative_filter_enabled)
    # A parent SOS cannot produce an LPS after its configured horizon.  Older
    # bars therefore cannot alter any active chain and need not be replayed on
    # every all-market scan.
    range_lookback = cfg.range_lookback if cfg.range_detection_mode == "fixed" else max(cfg.adaptive_range_windows)
    min_range_bars = cfg.range_min_bars if cfg.range_detection_mode == "fixed" else min(cfg.adaptive_range_windows)
    replay_tail = range_lookback + max(
        2 * cfg.spring_test_max_bars,
        cfg.sos_follow_through_max_bars + cfg.lps_max_bars_after_sos,
    ) + 2
    # Adaptive range IDs are anchored by the first qualifying observation.
    # A bounded tail cannot reconstruct that anchor for a long-lived range.
    # Keep the research mode point-in-time reproducible by replaying its full
    # available history; the production fixed mode retains the tail fast path.
    effective_full_replay = full_replay or cfg.range_detection_mode == "adaptive"
    if not effective_full_replay and len(frame) > replay_tail:
        frame = frame.tail(replay_tail).reset_index(drop=True)
    range_inputs = prepare_range_inputs(frame, cfg)
    event_horizon = max(2 * cfg.spring_test_max_bars, cfg.sos_follow_through_max_bars + cfg.lps_max_bars_after_sos)
    scan_start = min_range_bars if effective_full_replay else max(min_range_bars, len(frame) - event_horizon - 1)
    events: list[WyckoffEvent] = []
    entries: list[EntrySignal] = []
    state_transitions: list[WyckoffStateTransition] = []
    ranges = 0
    spring_trackers: dict[str, dict[str, Any]] = {}
    sos_trackers: dict[str, dict[str, Any]] = {}
    lps_trackers: dict[str, dict[str, Any]] = {}
    shallow_lps_trackers: dict[str, dict[str, Any]] = {}
    known_ranges: list[TradingRangeSnapshot] = []
    funnel = {name: 0 for name in (
        "TRADING_RANGE", "SOS_DETECTED", "SOS_HELD", "SOS_CONFIRMED",
        "LPS_CLASSIC_CANDIDATE", "LPS_SHALLOW_CANDIDATE", "LPS_SUPPLY_TEST",
        "LPS_CLASSIC_CONFIRMED", "LPS_SHALLOW_CONFIRMED",
    )}
    rejection_reasons: dict[str, int] = {}
    lps_negative_checks: list[dict[str, object]] = []
    spring_test_checks: list[dict[str, object]] = []
    last_adaptive_scan = None
    multi_range_statistics: dict[str, dict[str, int]] = {}
    last_range = None
    occurred_at = ""
    closed_lps_windows: set[str] = set()
    ended_lps_observations: set[str] = set()

    def append_event(event: WyckoffEvent) -> None:
        events.append(event)
        state_transitions.append(WyckoffStateTransition(
            event.event_id, event.range_id, event.state, event.detected_at,
            parent_event_id=event.parent_event_id,
        ))

    def update_event(event_id: str, *, transition_cause: str | None = None, **changes: Any) -> WyckoffEvent:
        previous = next(event for event in events if event.event_id == event_id)
        updated = _replace_event(events, event_id, **changes)
        if updated.state != previous.state:
            state_transitions.append(WyckoffStateTransition(
                event_id, updated.range_id, updated.state, occurred_at,
                parent_event_id=updated.parent_event_id, cause=transition_cause,
            ))
        return updated

    def close_lps_window(event_id: str, *, cause: str | None = None, release_sos: bool = True) -> None:
        # Releasing the old SOS for a new breakout is the existing horizon rule.
        # A structural LPS failure ends its displayed observation only.
        if release_sos:
            closed_lps_windows.add(event_id)
        if event_id in ended_lps_observations:
            return
        ended_lps_observations.add(event_id)
        parent = sos_trackers[event_id]["event"]
        state_transitions.append(WyckoffStateTransition(
            event_id, parent.range_id, "LPS_OBSERVATION_ENDED", occurred_at,
            kind="observation", cause=cause,
        ))

    def reject(reason: str) -> None:
        rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1

    for index in range(scan_start, len(frame)):
        if cfg.range_detection_mode == "adaptive":
            last_adaptive_scan = (
                range_archive.scan(range_inputs, index, cfg)
                if range_archive is not None else scan_adaptive_ranges(range_inputs, index, cfg)
            )
            trading_range = last_adaptive_scan.selected
            record_range_scan(multi_range_statistics, last_adaptive_scan)
        else:
            trading_range = identify_range_before(range_inputs, index, cfg)
        if trading_range is not None:
            ranges += 1
            funnel["TRADING_RANGE"] += 1
            trading_range = _identify_range_id(
                symbol, trading_range, known_ranges,
                update_match=cfg.range_detection_mode == "adaptive",
            )
        last_range = trading_range
        occurred_at = _date(frame, index)
        atr = float(range_inputs.atr[index])
        if atr <= 0:
            continue
        _open, high, low, close, volume = _bar(frame, index)
        spread = high - low

        # Spring state machine.  The frozen range and Spring low are retained
        # so later K lines cannot move the original reference boundary.
        for event_id, tracker in list(spring_trackers.items()):
            event = tracker["event"]
            if index <= tracker["index"] or is_terminal(event.state):
                continue
            frozen = event.range_snapshot
            if low < tracker["spring_low"] - frozen.tolerance:
                event = update_event(event_id, state="HARD_INVALIDATION", invalidated_at=occurred_at)
                tracker["event"] = event
                continue
            if event.state in {"TEST_VALID", "SPRING_TEST_CANDIDATE"} and _expired(index, tracker["test_index"], cfg.spring_test_max_bars):
                tracker["event"] = update_event(event_id, state="NO_FOLLOW_THROUGH", invalidated_at=occurred_at, transition_cause="timeout")
                continue
            if event.state in {"SPRING_DETECTED", "WAIT_TEST"} and _expired(index, tracker["index"], cfg.spring_test_max_bars):
                state = "TEST_REJECTED" if tracker.get("test_rejected") else "TEST_TIMEOUT"
                tracker["event"] = update_event(event_id, state=state, invalidated_at=occurred_at, transition_cause="timeout")
                continue
            normal_volume = median_volume_before(frame, index, cfg.spring_test_normal_volume_window)
            confirm_normal_volume = (
                normal_volume if cfg.demand_confirm_volume_window == cfg.spring_test_normal_volume_window
                else median_volume_before(frame, index, cfg.demand_confirm_volume_window)
            )
            demand_ok = (
                close > _open
                and clv(_open, high, low, close) >= cfg.demand_confirm_min_clv
                and confirm_normal_volume is not None
                and volume >= confirm_normal_volume
            )
            # A weak close can still identify a supply-test area.  It becomes
            # an entry only on a later demand bar, without undercutting its low.
            if event.state == "SPRING_TEST_CANDIDATE":
                if low < tracker["test_low"]:
                    event = update_event(event_id, state="WAIT_TEST")
                    tracker["event"] = event
                    for key in ("test_index", "test_high", "test_low"):
                        tracker.pop(key, None)
                else:
                    test_high = float(numeric(frame.iloc[tracker["test_index"]:index], "high").max())
                    if demand_ok and close > test_high:
                        event = update_event(event_id, state="SPRING_CONFIRMED", confirmed_at=occurred_at,
                            research={**event.research, "confirmation_path": "test_rebound"},
                        )
                        tracker["event"] = event
                        entries.append(entry_from_event(
                            event, entry_type="spring_test_confirmed", occurred_at=occurred_at,
                            price=close, invalidation=tracker["spring_low"] - frozen.tolerance,
                            reason="Spring 缩量回测候选守住低点后，需求 K 线收盘突破回测结构高点",
                        ))
                        continue
            if (
                event.state in {"SPRING_DETECTED", "WAIT_TEST"}
                and event.event_type == "SPRING_LOW_SUPPLY"
                and event.test_candidate_at is None
                and event.tested_at is None
                and low >= tracker["spring_low"]
                and demand_ok
                and close > tracker["spring_high"] + cfg.demand_confirm_atr_buffer * atr
            ):
                event = update_event(event_id, state="SPRING_CONFIRMED", confirmed_at=occurred_at,
                    research={**event.research, "confirmation_path": "direct"},
                )
                tracker["event"] = event
                entries.append(entry_from_event(
                    event, entry_type="spring_direct_confirmed", occurred_at=occurred_at,
                    price=close, invalidation=tracker["spring_low"] - frozen.tolerance,
                    reason="低供应 Spring 后未回测，需求 K 线直接突破 Spring 高点及 ATR 缓冲",
                ))
                continue
            distance_to_support_atr = abs(low - frozen.support) / frozen.atr
            test_ok = False
            test_evidence = {}
            if event.state in {"SPRING_DETECTED", "WAIT_TEST", "SPRING_TEST_CANDIDATE"}:
                test_evidence = evaluate_spring_test(
                    frame, index, spring_index=tracker["index"], trading_range=frozen,
                    previous_atr=float(range_inputs.atr[index - 1]), cfg=cfg,
                )
                spring_test_checks.append({"event_id": event_id, "date": occurred_at, **test_evidence})
                test_ok = bool(test_evidence["valid"])
            test_probe = low >= tracker["spring_low"] - frozen.tolerance and distance_to_support_atr <= cfg.spring_test_max_distance_atr
            if event.state in {"SPRING_DETECTED", "WAIT_TEST"} and test_probe and not test_ok:
                tracker["test_rejected"] = True
                tracker["event"] = update_event(event_id,
                    research={
                        **event.research,
                        **test_snapshot(
                            frame,
                            index,
                            spring_index=tracker["index"],
                            spring_low=tracker["spring_low"],
                            trading_range=frozen,
                            atr=frozen.atr,
                        ),
                        "test_volume_ratio_vs_normal": test_evidence.get("rvol20"),
                        "test_evidence": test_evidence,
                    },
                )
            if event.state in {"SPRING_DETECTED", "WAIT_TEST", "SPRING_TEST_CANDIDATE"} and test_ok:
                test_research = test_snapshot(
                    frame,
                    index,
                    spring_index=tracker["index"],
                    spring_low=tracker["spring_low"],
                    trading_range=frozen,
                    atr=frozen.atr,
                )
                test_research["test_volume_ratio_vs_normal"] = test_evidence["rvol20"]
                event = update_event(event_id,
                    state="TEST_VALID",
                    tested_at=occurred_at,
                    metrics={
                        **event.metrics,
                        "test_volume_to_normal": test_evidence["rvol20"],
                        "test_volume_to_spring": volume / tracker["spring_volume"],
                        "test_distance_to_support_atr": distance_to_support_atr,
                    },
                    research={**event.research, **test_research, "test_evidence": test_evidence},
                )
                tracker.update(event=event, test_high=high, test_low=low, test_index=index)
                entries.append(
                    entry_from_event(
                        event,
                        entry_type="spring_standard",
                        occurred_at=occurred_at,
                        price=close,
                        invalidation=tracker["spring_low"] - frozen.tolerance,
                        reason="Spring Test 在冻结支撑区域缩量缩幅，守住 Spring 低点且无负面量价证据",
                    )
                )
            elif event.state == "TEST_VALID" and close > float(tracker["test_high"]):
                confirm_normal_volume = median_volume_before(frame, index, cfg.demand_confirm_volume_window)
                confirm_clv = clv(_open, high, low, close)
                structure_highs = numeric(frame.iloc[tracker["test_index"] : index], "high")
                swing_high = float(structure_highs.max()) if not structure_highs.empty else float(tracker["test_high"])
                variants = {
                    "SPRING_CONFIRM_BASE": True,
                    "SPRING_CONFIRM_ATR": close > float(tracker["test_high"]) + cfg.demand_confirm_atr_buffer * atr,
                    "SPRING_CONFIRM_CLV": confirm_clv >= cfg.demand_confirm_min_clv,
                    "SPRING_CONFIRM_VOLUME": confirm_normal_volume is not None and volume >= confirm_normal_volume,
                    "SPRING_CONFIRM_CLV_VOLUME": (
                        confirm_clv >= cfg.demand_confirm_min_clv
                        and confirm_normal_volume is not None
                        and volume >= confirm_normal_volume
                    ),
                    "SPRING_CONFIRM_SWING_HIGH": close > swing_high,
                }
                event = update_event(event_id, state="SPRING_CONFIRMED", confirmed_at=occurred_at)
                tracker["event"] = event
                entries.append(
                    entry_from_event(
                        event,
                        entry_type="spring_conservative",
                        occurred_at=occurred_at,
                        price=close,
                        invalidation=tracker["spring_low"] - frozen.tolerance,
                        reason="收盘突破已验证 Test 的高点，需求获得后续确认",
                        research={
                            **event.research,
                            "confirm_clv": confirm_clv,
                            "confirm_volume_ratio_vs_normal": volume / confirm_normal_volume if confirm_normal_volume else None,
                            "confirm_breakout_atr": (close - float(tracker["test_high"])) / atr,
                            "confirm_swing_high": swing_high,
                            "experiment_variants": [name for name, eligible in variants.items() if eligible],
                        },
                    )
                )
                for variant, eligible in variants.items():
                    if variant == "SPRING_CONFIRM_BASE" or not eligible:
                        continue
                    entries.append(
                        entry_from_event(
                            event,
                            entry_type=variant.lower(),
                            occurred_at=occurred_at,
                            price=close,
                            invalidation=tracker["spring_low"] - frozen.tolerance,
                            reason=f"研究变体：{variant}",
                            research={**event.research, "experiment_variants": [variant]},
                        )
                    )
            elif event.state == "SPRING_DETECTED":
                tracker["event"] = update_event(event_id, state="WAIT_TEST")

        # SOS must receive one subsequent closed-bar follow-through before it
        # becomes eligible as a parent of an LPS chain.
        for event_id, tracker in list(sos_trackers.items()):
            event = tracker["event"]
            if index <= tracker["index"] or event.state == "SOS_FAILED":
                continue
            frozen = event.range_snapshot
            if event.state == "SOS_CONFIRMED":
                if index - tracker["index"] <= 3:
                    impulse = max(float(tracker["sos_close"]) - frozen.creek, 1e-9)
                    retention = (close - frozen.creek) / impulse
                    tracker.setdefault("retentions", []).append(retention)
                    tracker.setdefault("closes", []).append(close)
                    research = {
                        **event.research,
                        "sos_retention_min": min(tracker["retentions"]),
                        "sos_retention_mean": sum(tracker["retentions"]) / len(tracker["retentions"]),
                        "sos_min_close_distance_atr": min((value - frozen.creek) / frozen.atr for value in tracker.get("closes", [close])),
                        "sos_back_in_range": any(value < frozen.creek for value in tracker.get("closes", [close])),
                    }
                    tracker["event"] = update_event(event_id, research=research)
                continue
            if close < frozen.creek - frozen.tolerance:
                tracker["event"] = update_event(event_id, state="SOS_FAILED", invalidated_at=occurred_at)
                reject("SOS_BACK_IN_RANGE")
            elif close >= frozen.creek:
                funnel["SOS_HELD"] += 1
                funnel["SOS_CONFIRMED"] += 1
                retention = (close - frozen.creek) / max(float(tracker["sos_close"]) - frozen.creek, 1e-9)
                tracker["event"] = update_event(event_id,
                    state="SOS_CONFIRMED",
                    confirmed_at=occurred_at,
                    research={**event.research, "sos_retention_1": retention, "sos_held": True},
                )
                tracker["confirmed_index"] = index
                state_transitions.append(WyckoffStateTransition(
                    event_id, frozen.range_id, "LPS_OBSERVATION", occurred_at,
                    kind="observation",
                ))
            elif _expired(index, tracker["index"], cfg.sos_follow_through_max_bars):
                tracker["event"] = update_event(event_id, state="SOS_FAILED", invalidated_at=occurred_at, transition_cause="timeout")
                reject("SOS_NOT_HELD")

        # LPS is impossible without a confirmed, frozen SOS parent.  A single
        # tracker is retained per parent event to prevent rolling recalculation
        # from producing duplicate daily LPS signals.
        for sos_id, sos_tracker in list(sos_trackers.items()):
            parent = sos_tracker["event"]
            if parent.state != "SOS_CONFIRMED" or index <= sos_tracker.get("confirmed_index", sos_tracker["index"]):
                continue
            if _expired(index, sos_tracker["index"], cfg.lps_max_bars_after_sos):
                close_lps_window(sos_id, cause="timeout")
                if sos_id not in lps_trackers:
                    reject("NO_PULLBACK")
                    lps_trackers[sos_id] = {"expired": True}
                elif "event" in lps_trackers[sos_id] and not is_terminal(lps_trackers[sos_id]["event"].state):
                    reject("NO_DEMAND_CONFIRMATION")
                    lps_trackers[sos_id]["event"] = update_event(lps_trackers[sos_id]["event"].event_id,
                        state="LPS_FAILED",
                        invalidated_at=occurred_at, transition_cause="timeout",
                    )
                continue
            frozen = parent.range_snapshot
            tracker = lps_trackers.get(sos_id)
            if tracker is None:
                invalidation = frozen.creek - cfg.lps_close_below_creek_atr * atr
                if close < invalidation or (frozen.creek - low) / atr > cfg.lps_pullback_depth_atr_max:
                    reject("CREEK_INVALIDATED")
                    lps_trackers[sos_id] = {"failed": True}
                    continue
                if low <= frozen.creek + cfg.lps_pullback_distance_atr * atr:
                    if cfg.lps_negative_filter_enabled:
                        evidence = evaluate_lps_rejection(frame, index, float(range_inputs.atr[index - 1]), cfg)
                        if evidence["reasons"] or evidence["missing_metrics"]:
                            lps_negative_checks.append({
                                "symbol": symbol, "date": occurred_at, **evidence,
                            })
                        if evidence["reasons"]:
                            for reason in evidence["reasons"]:
                                reject(str(reason))
                            continue
                    event = _event(
                        symbol,
                        "LPS",
                        "LPS_CANDIDATE",
                        occurred_at,
                        frozen,
                        parent_event_id=parent.event_id,
                        invalidation=invalidation,
                        reason="已确认 SOS 后首次回到冻结 Creek 附近，等待供应测试和转强",
                    )
                    append_event(event)
                    tracker = {"event": event, "index": index, "sos_volume": sos_tracker["volume"]}
                    lps_trackers[sos_id] = tracker
                    funnel["LPS_CLASSIC_CANDIDATE"] += 1
                continue
            if tracker.get("failed"):
                continue
            event = tracker["event"]
            if is_terminal(event.state):
                continue
            if close < float(event.invalidation or frozen.creek):
                tracker["event"] = update_event(event.event_id, state="LPS_FAILED", invalidated_at=occurred_at)
                reject("CREEK_INVALIDATED")
                continue
            start = tracker["index"]
            pullback_lows = numeric(frame.iloc[start : index + 1], "low")
            pullback_volumes = numeric(frame.iloc[start : index + 1], "volume")
            pullback_depth = (frozen.creek - float(pullback_lows.min())) / atr
            volume_to_sos = float(pullback_volumes.median()) / float(tracker["sos_volume"])
            normal_volume = median_volume_before(frame, index, cfg.lps_normal_volume_window)
            volume_to_normal = float(pullback_volumes.median()) / float(normal_volume) if normal_volume else None
            if pullback_depth > cfg.lps_pullback_depth_atr_max:
                tracker["event"] = update_event(event.event_id, state="LPS_FAILED", invalidated_at=occurred_at)
                reject("CLASSIC_PULLBACK_TOO_DEEP")
                continue
            if (
                volume_to_sos <= cfg.lps_volume_to_sos_max
                and volume_to_normal is not None
                and volume_to_normal <= cfg.lps_volume_to_normal_max
                and event.state == "LPS_CANDIDATE"
            ):
                event = update_event(event.event_id,
                    state="SUPPLY_TEST",
                    metrics={
                        "pullback_depth_atr": pullback_depth,
                        "volume_to_sos": volume_to_sos,
                        "volume_to_normal": volume_to_normal,
                    },
                )
                tracker["event"] = event
                funnel["LPS_SUPPLY_TEST"] += 1
            elif event.state == "LPS_CANDIDATE" and volume_to_sos > cfg.lps_volume_to_sos_max:
                reject("VOLUME_NOT_CONTRACTED_VS_SOS")
            elif event.state == "LPS_CANDIDATE" and volume_to_normal is not None and volume_to_normal > cfg.lps_volume_to_normal_max:
                reject("VOLUME_NOT_CONTRACTED_VS_NORMAL")
            previous_highs = numeric(frame.iloc[max(start, index - cfg.lps_turning_lookback) : index], "high")
            if event.state == "SUPPLY_TEST" and not previous_highs.empty and close > float(previous_highs.max()):
                event = update_event(event.event_id, state="LPS_CONFIRMED", confirmed_at=occurred_at)
                tracker["event"] = event
                entries.append(
                    entry_from_event(
                        event,
                        entry_type="lps_classic_standard",
                        occurred_at=occurred_at,
                        price=close,
                        invalidation=float(event.invalidation or frozen.creek),
                        reason="确认 SOS 后回踩 Creek 相对 SOS 与正常量均收缩，且突破回踩局部高点",
                    )
                )
                # Kept as a compatibility alias for saved P0 UI selections.
                entries.append(
                    entry_from_event(
                        event,
                        entry_type="lps_standard",
                        occurred_at=occurred_at,
                        price=close,
                        invalidation=float(event.invalidation or frozen.creek),
                        reason="P0 compatibility alias of lps_classic_standard",
                    )
                )
                pullback_swing_highs = numeric(frame.iloc[start:index], "high")
                if not pullback_swing_highs.empty and close > float(pullback_swing_highs.max()):
                    entries.append(
                        entry_from_event(
                            event,
                            entry_type="lps_classic_swing_high",
                            occurred_at=occurred_at,
                            price=close,
                            invalidation=float(event.invalidation or frozen.creek),
                            reason="Classic LPS 研究变体：突破完整回撤结构的 swing high",
                        )
                    )
                held_retention = float(parent.research.get("sos_retention_min", parent.research.get("sos_retention_1", 0.0)) or 0.0)
                for threshold in cfg.sos_held_retention_thresholds:
                    if held_retention >= threshold:
                        entries.append(
                            entry_from_event(
                                event,
                                entry_type=f"lps_classic_sos_held_{int(threshold * 100):02d}",
                                occurred_at=occurred_at,
                                price=close,
                                invalidation=float(event.invalidation or frozen.creek),
                                reason=f"Classic LPS 研究变体：SOS 最低 retention ≥ {threshold:.0%}",
                                research={**event.research, "sos_held_threshold": threshold},
                            )
                        )
                funnel["LPS_CLASSIC_CONFIRMED"] += 1

        # Shallow LPS is intentionally a separate experiment, not a loosened
        # Classic Creek-retest rule.  It requires a retained SOS, a measurable
        # post-breakout impulse, no return to the old range, contracted supply,
        # and the same later demand confirmation.
        for sos_id, sos_tracker in list(sos_trackers.items()):
            parent = sos_tracker["event"]
            if parent.state != "SOS_CONFIRMED" or index <= sos_tracker.get("confirmed_index", sos_tracker["index"]):
                continue
            if _expired(index, sos_tracker["index"], cfg.lps_max_bars_after_sos):
                tracker = shallow_lps_trackers.get(sos_id)
                if tracker and "event" in tracker and not is_terminal(tracker["event"].state):
                    tracker["event"] = update_event(tracker["event"].event_id, state="LPS_FAILED", invalidated_at=occurred_at, transition_cause="timeout",
                    )
                continue
            frozen = parent.range_snapshot
            tracker = shallow_lps_trackers.setdefault(
                sos_id,
                {"peak_high": float(sos_tracker["sos_high"]), "peak_index": sos_tracker["index"]},
            )
            if tracker.get("failed"):
                continue
            if low < frozen.creek:
                tracker["failed"] = True
                if "event" in tracker and not is_terminal(tracker["event"].state):
                    tracker["event"] = update_event(tracker["event"].event_id, state="LPS_FAILED", invalidated_at=occurred_at,
                    )
                reject("SOS_BACK_IN_RANGE")
                continue
            tracker["peak_high"] = max(float(tracker["peak_high"]), high)
            impulse = float(tracker["peak_high"]) - frozen.creek
            if impulse < cfg.lps_shallow_min_impulse_atr * atr:
                continue
            retracement = (float(tracker["peak_high"]) - low) / impulse
            event = tracker.get("event")
            if event is None:
                if cfg.lps_shallow_retracement_min <= retracement <= cfg.lps_shallow_retracement_max:
                    event = _event(
                        symbol,
                        "LPS_SHALLOW",
                        "LPS_SHALLOW_CANDIDATE",
                        occurred_at,
                        frozen,
                        parent_event_id=parent.event_id,
                        invalidation=frozen.creek,
                        reason="SOS 后未回到旧区间的浅回撤，等待缩量与需求确认",
                        research={"sos_impulse_atr": impulse / atr, "pullback_retracement_ratio": retracement},
                    )
                    append_event(event)
                    tracker.update(event=event, index=index)
                    funnel["LPS_SHALLOW_CANDIDATE"] += 1
                elif retracement > cfg.lps_shallow_retracement_max:
                    tracker["failed"] = True
                    reject("SHALLOW_RETRACE_TOO_DEEP")
                continue
            if event.state in {"LPS_SHALLOW_CONFIRMED", "LPS_FAILED"}:
                continue
            start = int(tracker["index"])
            pullback_volumes = numeric(frame.iloc[start : index + 1], "volume")
            volume_to_sos = float(pullback_volumes.median()) / float(sos_tracker["volume"])
            normal_volume = median_volume_before(frame, index, cfg.lps_normal_volume_window)
            volume_to_normal = float(pullback_volumes.median()) / float(normal_volume) if normal_volume else None
            if volume_to_sos > cfg.lps_shallow_volume_to_sos_max:
                reject("VOLUME_NOT_CONTRACTED_VS_SOS")
                continue
            if volume_to_normal is None or volume_to_normal > cfg.lps_shallow_volume_to_normal_max:
                reject("VOLUME_NOT_CONTRACTED_VS_NORMAL")
                continue
            previous_highs = numeric(frame.iloc[max(start, index - cfg.lps_turning_lookback) : index], "high")
            if not previous_highs.empty and close > float(previous_highs.max()):
                event = update_event(event.event_id,
                    state="LPS_SHALLOW_CONFIRMED",
                    confirmed_at=occurred_at,
                    research={**event.research, "volume_to_sos": volume_to_sos, "volume_to_normal": volume_to_normal},
                )
                tracker["event"] = event
                entries.append(
                    entry_from_event(
                        event,
                        entry_type="lps_shallow_standard",
                        occurred_at=occurred_at,
                        price=close,
                        invalidation=frozen.creek,
                        reason="Shallow LPS 缩量回撤后突破局部高点",
                    )
                )
                funnel["LPS_SHALLOW_CONFIRMED"] += 1

        # The parent observation has no remaining path once both independent
        # LPS variants have failed.  Keep its historical window from appearing
        # active on the next bar; candidate/confirmation rules are unchanged.
        for sos_id, sos_tracker in sos_trackers.items():
            if sos_id in ended_lps_observations or sos_tracker["event"].state != "SOS_CONFIRMED":
                continue
            classic = lps_trackers.get(sos_id)
            shallow = shallow_lps_trackers.get(sos_id)
            if classic is None or shallow is None:
                continue
            classic_failed = classic.get("failed") or (
                "event" in classic and classic["event"].state == "LPS_FAILED"
            )
            shallow_failed = shallow.get("failed") or (
                "event" in shallow and shallow["event"].state == "LPS_FAILED"
            )
            if classic_failed and shallow_failed:
                close_lps_window(sos_id, cause="invalidation", release_sos=False)

        # New events are evaluated after updates, so they cannot confirm or
        # invalidate themselves on their own bar.
        if trading_range is None:
            continue
        spring = spring_candidate(frame, index, trading_range, atr, cfg)
        active_spring_in_range = any(
            tracker_event.event_type.startswith("SPRING_")
            and tracker_event.range_id == trading_range.range_id
            and (not is_terminal(tracker_event.state) or tracker_event.confirmed_at == occurred_at)
            for tracker in spring_trackers.values()
            for tracker_event in [tracker["event"]]
        )
        if spring is not None and not active_spring_in_range:
            event_type, metrics = spring
            event = _event(
                symbol,
                event_type,
                "SPRING_DETECTED",
                occurred_at,
                trading_range,
                invalidation=low - trading_range.tolerance,
                reason="刺穿支撑后收回，穿透幅度与收盘位置满足 Spring 候选条件",
                metrics=metrics,
                research=spring_snapshot(frame, index, trading_range, atr),
                range_diagnostics=multi_range_diagnostics(
                    last_adaptive_scan, as_of=occurred_at, close=close, low=low,
                ) if last_adaptive_scan is not None else None,
            )
            append_event(event)
            spring_trackers[event.event_id] = {
                "event": event,
                "index": index,
                "spring_low": low,
                "spring_high": high,
                "spring_volume": volume,
                "spring_spread": spread,
                "test_rejected": False,
            }
            if event_type == "SPRING_LOW_SUPPLY":
                entries.append(entry_from_event(
                    event,
                    entry_type="spring_aggressive",
                    occurred_at=occurred_at,
                    price=close,
                    invalidation=low - trading_range.tolerance,
                    reason="低供应 Spring 当日收回支撑；属于激进入场观察",
                ))

        sos = sos_candidate(frame, index, trading_range, atr, cfg)
        active_sos_in_range = any(
            tracker["event"].range_id == trading_range.range_id
            and (
                tracker["event"].state == "SOS_DETECTED"
                or (tracker["event"].state == "SOS_CONFIRMED" and event_id not in closed_lps_windows)
            )
            for event_id, tracker in sos_trackers.items()
        )
        if sos is not None and not active_sos_in_range:
            event = _event(
                symbol,
                "SOS",
                "SOS_DETECTED",
                occurred_at,
                trading_range,
                invalidation=trading_range.creek - trading_range.tolerance,
                reason="真实穿越冻结 Creek，价格推进、收盘位置和自身历史量能均达标",
                metrics=sos,
                range_diagnostics=multi_range_diagnostics(
                    last_adaptive_scan, as_of=occurred_at, close=close, low=low,
                ) if last_adaptive_scan is not None else None,
            )
            append_event(event)
            sos_trackers[event.event_id] = {"event": event, "index": index, "volume": volume, "sos_close": close, "sos_high": high, "closes": [close]}
            funnel["SOS_DETECTED"] += 1

        evr = evr_candidate(frame, index, trading_range, atr, cfg)
        if evr is not None:
            event_type, metrics = evr
            append_event(
                _event(
                    symbol,
                    event_type,
                    "OBSERVATION",
                    occurred_at,
                    trading_range,
                    reason="高 effort、低 result 的量价异常，按位置和收盘位置归类为供需证据",
                    metrics=metrics,
                )
            )

    diagnostics = summarize_events(
        events,
        bars=len(frame),
        range_evaluations=ranges,
        funnel=funnel,
        rejection_reasons=rejection_reasons,
    )
    if cfg.lps_negative_filter_enabled:
        diagnostics["lps_negative_checks"] = lps_negative_checks
    diagnostics["spring_test_checks"] = spring_test_checks
    if cfg.range_detection_mode == "adaptive" and last_adaptive_scan is not None:
        diagnostics["range_detection_mode"] = "adaptive"
        diagnostics["range_candidates"] = [asdict(candidate) for candidate in last_adaptive_scan.candidates]
        diagnostics["selected_range"] = asdict(last_range) if last_range is not None else None
        diagnostics["multi_range"] = multi_range_diagnostics(
            last_adaptive_scan, as_of=occurred_at,
            close=float(frame["close"].iloc[-1]), low=float(frame["low"].iloc[-1]),
        )
        diagnostics["multi_range_statistics"] = multi_range_statistics
    return WyckoffV2Analysis(
        symbol=symbol,
        events=tuple(events),
        entries=tuple(entries),
        diagnostics=diagnostics,
        state_transitions=tuple(state_transitions),
    )
