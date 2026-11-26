from types import SimpleNamespace

import pandas as pd

from app.jobs import daily_pipeline
from app.tickflow import pools


def test_all_a_sync_uses_exact_active_universe_and_refreshes_wrong_cache(monkeypatch, tmp_path):
    import polars as pl

    queries = []
    universes = [
        {"id": "CN_Equity_A_Expired", "name": "沪深退市A股"},
        {"id": "CN_Equity_A", "name": "沪深京A股"},
    ]

    def quotes(ids, **_kwargs):
        queries.append(ids)
        return pd.DataFrame({"symbol": ["000001.SZ", "600519.SH"] if ids == ["CN_Equity_A"] else ["000016.SZ"]})

    client = SimpleNamespace(
        universes=SimpleNamespace(list=lambda: universes),
        quotes=SimpleNamespace(get_by_universes=quotes),
    )
    monkeypatch.setattr(pools, "get_client", lambda: client)
    monkeypatch.setattr(pools.settings, "data_dir", tmp_path)
    target = tmp_path / "pools" / "CN_Equity_A.parquet"
    target.parent.mkdir()
    pl.DataFrame({"symbol": ["000016.SZ"]}).write_parquet(target)

    result = daily_pipeline._resolve_universe(SimpleNamespace(has=lambda _cap: True))

    assert result == ["000001.SZ", "600519.SH"]
    assert queries == [["CN_Equity_A"]]
    assert pl.read_parquet(target)["symbol"].to_list() == result


def test_all_a_does_not_substitute_expired_universe_when_active_id_is_absent(monkeypatch):
    queries = []
    client = SimpleNamespace(
        universes=SimpleNamespace(list=lambda: [{"id": "CN_Equity_A_Expired", "name": "沪深退市A股"}]),
        quotes=SimpleNamespace(get_by_universes=lambda ids, **_kwargs: queries.append(ids)),
    )
    monkeypatch.setattr(pools, "get_client", lambda: client)
    assert pools._fetch_pool("CN_Equity_A") == []
    assert queries == []


def test_named_index_pool_still_supports_fuzzy_name_discovery(monkeypatch):
    monkeypatch.setattr(pools, "get_client", lambda: SimpleNamespace(
        universes=SimpleNamespace(list=lambda: [SimpleNamespace(id="index_300", name="沪深300成分股")]),
    ))
    assert pools._find_universe_id(["沪深300", "CSI300"]) == "index_300"
