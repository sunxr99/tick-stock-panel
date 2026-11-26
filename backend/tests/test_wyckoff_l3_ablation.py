from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from scripts.run_wyckoff_l3_ablation import (
    _outcome_window,
    _ranking_repo_for_history,
    select_variants,
)


def test_variants_keep_l1_l2_basic_filter_and_make_strict_rescue_explicit() -> None:
    l3 = SimpleNamespace(
        survivors=["top", "keep", "leader_single"],
        paths={
            "top": "strict_top_sector",
            "keep": "strict_kept_sector_strength",
            "hot": "strict_hot_sector_strength",
            "leader_single": "strict_leader_strength",
            "leader_multi": "rejected",
            "weak": "rejected",
        },
    )
    variants = select_variants(
        l2_symbols=["top", "keep", "hot", "leader_single", "leader_multi", "weak"],
        basic_symbols={"top", "keep", "hot", "leader_single", "leader_multi"},
        l3_result=l3,
        strength={
            "top": 0.50,
            "keep": 0.65,
            "hot": 0.70,
            "leader_single": 0.85,
            "leader_multi": 0.82,
            "weak": 0.40,
        },
        channels={
            "top": "momentum",
            "keep": "accum",
            "hot": "trend_cont",
            "leader_single": "breakout_accel",
            "leader_multi": "momentum+trend_cont",
            "weak": "ambush",
        },
        independent_min=0.80,
    )

    assert variants["A_CURRENT"] == ["top", "keep", "leader_single"]
    assert variants["B_NO_L3_HARD_GATE"] == ["top", "keep", "hot", "leader_single", "leader_multi"]
    assert variants["C_RESONANCE_PLUS_STRICT_RESCUE"] == ["top", "keep", "hot", "leader_multi"]


def test_variant_c_never_rescues_non_l2_or_basic_filter_rejected_symbols() -> None:
    l3 = SimpleNamespace(survivors=[], paths={"candidate": "rejected"})
    variants = select_variants(
        l2_symbols=["candidate"],
        basic_symbols=set(),
        l3_result=l3,
        strength={"candidate": 0.99},
        channels={"candidate": "momentum+accum"},
        independent_min=0.80,
    )

    assert variants["A_CURRENT"] == []
    assert variants["B_NO_L3_HARD_GATE"] == []
    assert variants["C_RESONANCE_PLUS_STRICT_RESCUE"] == []


def test_historical_ranking_uses_context_history_without_mutating_shared_repo() -> None:
    cached = pl.DataFrame({"symbol": ["600000.SH"], "date": ["2026-11-19"]})
    historical = pl.DataFrame({"symbol": ["600000.SH"], "date": ["2025-08-25"]})
    repo = SimpleNamespace(
        _enriched_history_cache=cached,
        _enriched_history_start=None,
        _enriched_history_generation="generation-1",
    )

    ranking_repo = _ranking_repo_for_history(repo, historical)

    assert ranking_repo is not repo
    assert ranking_repo._enriched_history_cache.equals(historical)
    assert ranking_repo._enriched_history_generation == "generation-1"
    assert repo._enriched_history_cache.equals(cached)


def test_recent_signal_dates_are_kept_and_immature_outcomes_are_explicit():
    calendar = [date(2026, 10, 1) + timedelta(days=i) for i in range(40)]
    signals = [calendar[5], calendar[-3], calendar[-1]]
    last, metadata = _outcome_window(signals, calendar, allow_partial=True)
    assert last == len(calendar) - 1
    assert metadata["mature_signal_days"]["T+1"] == 2
    assert metadata["mature_signal_days"]["T+20"] == 1
    assert metadata["immature_signal_dates"]["T+20"] == [str(calendar[-3]), str(calendar[-1])]


def test_original_full_outcome_requirement_is_still_default():
    calendar = [date(2026, 10, 1) + timedelta(days=i) for i in range(40)]
    with pytest.raises(ValueError, match=r"T\+20"):
        _outcome_window([calendar[-1]], calendar)
    last, metadata = _outcome_window([calendar[5]], calendar)
    assert last == 25
    assert metadata["mature_signal_days"]["T+20"] == 1
