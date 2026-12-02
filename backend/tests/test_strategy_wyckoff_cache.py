from __future__ import annotations

from types import SimpleNamespace

from app.api import strategy as strategy_api


def _request(tmp_path):
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(repo=repo)))


def test_wyckoff_chart_reads_strategy_level_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(strategy_api.strategy_cache, "read_cache", lambda *_args: {
        "as_of": "2026-09-06",
        "results": {
            "wyckoff_funnel": {
                "as_of": "2026-09-06",
                "rows": [{
                    "symbol": "000001.SZ",
                    "wyckoff_channel": "trend",
                    "wyckoff_stage": "Markup",
                    "wyckoff_trigger": "sos",
                }],
                "evidence": {
                    "wyckoff_snapshot": {
                        "layer1_symbols": ["000001.SZ"],
                        "layer2_symbols": ["000001.SZ"],
                        "layer3_symbols": ["000001.SZ"],
                        "top_sectors": ["测试行业"],
                        "trading_ranges": {"000001.SZ": {"low": 10.0}},
                        "triggers": {"sos": [{"symbol": "000001.SZ", "score": 1.0}]},
                    },
                },
            },
        },
    })

    payload = strategy_api.get_wyckoff_chart_data("000001.SZ", _request(tmp_path))

    assert payload["status"] == "ok"
    assert payload["layers"] == {"l1": True, "l2": True, "l3": True}
    assert payload["trading_range"] == {"low": 10.0}
    assert payload["triggers"]["sos"] == {"symbol": "000001.SZ", "score": 1.0}


def test_wyckoff_chart_uses_frozen_range_for_v2_only_signal(monkeypatch, tmp_path):
    monkeypatch.setattr(strategy_api.strategy_cache, "read_cache", lambda *_args: {
        "as_of": "2026-11-17",
        "results": {"wyckoff_funnel": {
            "as_of": "2026-11-17",
            "rows": [{
                "symbol": "000819.SZ",
                "wyckoff_source": "V2 signal",
                "wyckoff_v2_events": [{
                    "event_type": "LPS", "state": "LPS_CANDIDATE",
                    "range_snapshot": {
                        "support": 10.0, "resistance": 12.0, "creek": 11.5,
                        "window_start": "2026-10-01", "window_end": "2026-11-01",
                    },
                }],
            }],
            "evidence": {"wyckoff_snapshot": {
                "layer1_symbols": ["000819.SZ"],
                "layer2_symbols": [], "layer3_symbols": [],
                "v2": {"range_detection_mode": "adaptive", "trading_ranges": {}},
            }},
        }},
    })

    payload = strategy_api.get_wyckoff_chart_data("000819.SZ", _request(tmp_path))

    assert payload["status"] == "ok"
    assert payload["layers"] == {"l1": True, "l2": False, "l3": False}
    assert payload["trading_range"]["support"] == 10.0
    assert payload["trading_range"]["mid"] == 11.0


def test_wyckoff_chart_preserves_spring_milestone_dates(monkeypatch, tmp_path):
    event = {
        "event_type": "SPRING_NEUTRAL", "state": "SPRING_CONFIRMED",
        "detected_at": "2026-11-23", "test_candidate_at": "2026-11-25",
        "tested_at": None, "confirmed_at": "2026-11-27",
    }
    monkeypatch.setattr(strategy_api.strategy_cache, "read_cache", lambda *_args: {
        "as_of": "2026-11-27", "results": {"wyckoff_funnel": {
            "rows": [{"symbol": "001232.SZ", "wyckoff_v2_events": [event]}],
        }},
    })
    payload = strategy_api.get_wyckoff_chart_data("001232.SZ", _request(tmp_path))
    assert payload["v2_events"] == [event]
