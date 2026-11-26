from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from threading import Barrier, get_ident

import pytest

from app.plugins.tushare_proxy.provider import TushareProxyProvider


class _FakeClient:
    def __init__(self) -> None:
        self.daily_calls: list[dict] = []
        self.minute_calls: list[dict] = []

    def daily(self, **kwargs):
        self.daily_calls.append(kwargs)
        return [
            {
                "ts_code": "000001.SZ",
                "trade_date": kwargs["trade_date"],
                "open": 10,
                "high": 11,
                "low": 9,
                "close": 10.5,
                "vol": 12,
                "amount": 345,
            },
            {
                "ts_code": "600000.SH",
                "trade_date": kwargs["trade_date"],
                "open": 8,
                "high": 9,
                "low": 7,
                "close": 8.5,
                "vol": 1,
                "amount": 2,
            },
        ]

    def stk_mins(self, **kwargs):
        self.minute_calls.append(kwargs)
        return [
            {
                "ts_code": kwargs["ts_code"],
                "trade_time": "2024-01-02 09:31:00",
                "open": 10,
                "high": 10.2,
                "low": 9.9,
                "close": 10.1,
                "vol": 123_400,
                "amount": 1_245_600,
            }
        ]


def test_daily_batches_by_weekday_filters_symbols_and_scales_units() -> None:
    client = _FakeClient()
    provider = TushareProxyProvider(client_factory=lambda: client)

    frame = provider.get_daily(
        ["000001.SZ"],
        datetime(2024, 1, 5),
        datetime(2024, 1, 8),
    )

    assert [call["trade_date"] for call in client.daily_calls] == ["20240105", "20240108"]
    assert frame.height == 2
    assert frame["symbol"].unique().to_list() == ["000001.SZ"]
    assert frame["volume"].to_list() == [1200.0, 1200.0]
    assert frame["amount"].to_list() == [345000.0, 345000.0]
    assert frame["date"].to_list() == [date(2024, 1, 5), date(2024, 1, 8)]


def test_daily_does_not_substitute_requested_date_for_invalid_response() -> None:
    client = _FakeClient()
    original = client.daily
    client.daily = lambda **kw: [{**row, "trade_date": "invalid"} for row in original(**kw)]
    provider = TushareProxyProvider(client_factory=lambda: client)
    assert provider.get_daily(["000001.SZ"], datetime(2024, 1, 5), datetime(2024, 1, 5)).is_empty()


def test_minute_uses_tushare_frequency_and_preserves_share_yuan_units() -> None:
    client = _FakeClient()
    provider = TushareProxyProvider(client_factory=lambda: client)

    frame = provider.get_minute(
        ["600000.SH"],
        datetime(2024, 1, 2, 9, 30),
        datetime(2024, 1, 2, 15),
        freq="5m",
    )

    assert client.minute_calls[0]["freq"] == "5min"
    assert frame.to_dicts() == [{
        "symbol": "600000.SH",
        "datetime": datetime(2024, 1, 2, 9, 31),
        "open": 10.0,
        "high": 10.2,
        "low": 9.9,
        "close": 10.1,
        "volume": 123400.0,
        "amount": 1245600.0,
    }]


def test_provider_declares_only_daily_and_minute() -> None:
    provider = TushareProxyProvider(client_factory=_FakeClient)

    assert set(provider.config.datasets) == {"daily", "minute"}


def test_clients_are_reused_per_thread_but_not_shared_between_threads():
    created = []

    def factory():
        created.append(get_ident())
        return _FakeClient()

    provider = TushareProxyProvider(client_factory=factory)
    barrier = Barrier(2)

    def fetch():
        barrier.wait(timeout=3)
        for _ in range(2):
            provider.get_minute(["000001.SZ"], datetime(2024, 1, 2), datetime(2024, 1, 2, 15))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: fetch(), range(2)))
    assert len(created) == len(set(created)) == 2


def test_pooled_transport_reuses_session_and_does_not_hide_http_429(monkeypatch):
    import requests

    from app.plugins.tushare_proxy import provider as module

    sessions = []

    class Response:
        def raise_for_status(self):
            if len(sessions[0].calls) == 3:
                raise requests.HTTPError("429 Too Many Requests")

        def json(self):
            return {"code": 0, "data": {"fields": ["value"], "items": [[1]]}}

    class Session:
        def __init__(self):
            self.calls = []
            self.closed = False
            sessions.append(self)

        def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

        def close(self):
            self.closed = True

    monkeypatch.setattr(requests, "Session", Session)
    monkeypatch.setattr(module.settings, "tushare_token", "test-only-token")
    monkeypatch.setattr(module.settings, "tushare_api_url", "http://test.invalid")
    client = module._create_client()
    assert client.daily(trade_date="20240102")["value"].to_list() == [1]
    client.stk_mins(ts_code="000001.SZ")
    assert len(sessions) == 1
    assert all(call[1]["timeout"] == 30 for call in sessions[0].calls)
    with pytest.raises(requests.HTTPError, match="429"):
        client.stk_mins(ts_code="000001.SZ")
    client.close()
    assert sessions[0].closed
