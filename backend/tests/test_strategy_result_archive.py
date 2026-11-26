from __future__ import annotations

from app.services import strategy_result_archive as archive


def _signature(*, threshold: float = 1.0) -> str:
    return archive.signature(
        strategy_id="wyckoff/funnel",
        asset_type="stock",
        timeframe="1d",
        pool=None,
        params={"threshold": threshold},
        overrides={"params": {"threshold": threshold}},
    )


def test_archive_round_trip_and_same_key_overwrite(tmp_path):
    signature = _signature()
    first = {"as_of": "2026-07-20", "strategy": "wyckoff/funnel", "total": 1, "rows": [{"symbol": "000001.SZ"}]}
    meta = archive.write_result(
        tmp_path,
        as_of="2026-07-20",
        strategy_id="wyckoff/funnel",
        input_signature=signature,
        result=first,
    )

    loaded = archive.read_result(
        tmp_path,
        as_of="2026-07-20",
        strategy_id="wyckoff/funnel",
        input_signature=signature,
    )
    assert loaded is not None
    assert loaded[0] == first
    assert loaded[1]["status"] == "hit"
    assert "strategy=wyckoff%2Ffunnel" in meta["path"]

    replacement = {**first, "total": 2, "rows": [{"symbol": "600000.SH"}, {"symbol": "000001.SZ"}]}
    archive.write_result(
        tmp_path,
        as_of="2026-07-20",
        strategy_id="wyckoff/funnel",
        input_signature=signature,
        result=replacement,
    )
    replaced = archive.read_result(
        tmp_path,
        as_of="2026-07-20",
        strategy_id="wyckoff/funnel",
        input_signature=signature,
    )
    assert replaced is not None
    assert replaced[0] == replacement


def test_archive_signature_changes_with_result_inputs():
    assert _signature(threshold=1.0) != _signature(threshold=2.0)


def test_non_object_archive_is_a_cache_miss(tmp_path):
    signature = _signature()
    path = archive._path(tmp_path, as_of="2026-07-20", strategy_id="wyckoff/funnel", input_signature=signature)
    path.parent.mkdir(parents=True)
    path.write_text("[]", encoding="utf-8")
    assert archive.read_result(
        tmp_path, as_of="2026-07-20", strategy_id="wyckoff/funnel", input_signature=signature,
    ) is None
