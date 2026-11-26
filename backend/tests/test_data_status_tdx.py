from __future__ import annotations

from types import SimpleNamespace

import polars as pl

from app.api.data import _safe_aggregate_tdx


def test_tdx_profile_uses_latest_exact_member_snapshot(tmp_path):
    root = tmp_path / "tdx_board_history_recent"
    root.mkdir()
    pl.DataFrame({
        "trade_date": ["20260923", "20260924", "20260924", "20260924"],
        "ts_code": ["881001.TDX", "881001.TDX", "881479.TDX", "880201.TDX"],
        "idx_type": ["行业板块", "行业板块", "行业板块", "地域板块"],
    }).write_parquet(root / "tdx_index.parquet")
    members_dir = root / "tdx_members" / "trade_date=20260924"
    members_dir.mkdir(parents=True)
    pl.DataFrame({"con_code": ["000001.SZ", "000001.SZ", "600000.SH"]}).write_parquet(members_dir / "part.parquet")

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    assert _safe_aggregate_tdx(repo) == {
        "rows": 3,
        "earliest_date": "20260923",
        "latest_date": "20260924",
        "symbols_covered": 2,
        "trading_days": 2,
        "board_count": 3,
        "industry_board_count": 2,
        "resonance_industry_board_count": 2,
        "snapshot_scope": "full",
    }
