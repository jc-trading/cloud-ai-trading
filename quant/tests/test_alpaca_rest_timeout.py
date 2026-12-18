"""The shared Alpaca REST client carries a default per-request HTTP timeout:
applied to alpaca-py's own request path, never overriding a caller's timeout,
passing positional arguments through, and a client without the expected
``_session`` refuses to build. The universe refresh's TradingClient gets the
same bound. Fake keys and a patched ``requests.Session.request`` (no network)."""

from __future__ import annotations

from types import SimpleNamespace

import alpaca.data.historical as alpaca_historical
import alpaca.trading.client as alpaca_trading
import pytest
import requests

from quant.data import securities
from quant.data.providers import alpaca_rest


@pytest.fixture
def client(monkeypatch):
    seen: list[dict] = []

    def fake_request(self, method, url, *args, **kwargs):
        seen.append({**kwargs, "args": args})
        return SimpleNamespace(raise_for_status=lambda: None, text="")

    monkeypatch.setattr(requests.Session, "request", fake_request)
    monkeypatch.setattr(alpaca_rest, "_keys", lambda: ("k", "s"))
    alpaca_rest._client.cache_clear()
    yield alpaca_rest._client(), seen
    alpaca_rest._client.cache_clear()


def test_alpaca_requests_get_the_default_timeout(client):
    c, seen = client
    c._request("GET", "/stocks/bars", {"symbols": "AAPL"})
    (kwargs,) = seen
    assert kwargs["timeout"] == (10, 30)
    assert kwargs["params"] == {"symbols": "AAPL"}


def test_an_explicit_timeout_is_kept(client):
    c, seen = client
    c._session.request("GET", "https://example.invalid", timeout=5)
    c._session.request("GET", "https://example.invalid")
    assert [k["timeout"] for k in seen] == [5, (10, 30)]


def test_positional_arguments_pass_through(client):
    c, seen = client
    c._session.request("GET", "https://example.invalid", {"symbols": "AAPL"}, None)
    (kwargs,) = seen
    assert kwargs["args"] == ({"symbols": "AAPL"}, None)
    assert kwargs["timeout"] == (10, 30)


def test_a_client_without_session_refuses_to_build(monkeypatch):
    class NoSession:
        def __init__(self, key, sec):
            pass

    monkeypatch.setattr(alpaca_historical, "StockHistoricalDataClient", NoSession)
    monkeypatch.setattr(alpaca_rest, "_keys", lambda: ("k", "s"))
    alpaca_rest._client.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="_session"):
            alpaca_rest._client()
    finally:
        alpaca_rest._client.cache_clear()


@pytest.fixture
def trading(monkeypatch):
    seen: list[dict] = []
    made: list = []

    def fake_request(self, method, url, *args, **kwargs):
        seen.append({**kwargs, "url": url})
        return SimpleNamespace(raise_for_status=lambda: None, text="[]", json=lambda: [])

    class Recorded(alpaca_trading.TradingClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(requests.Session, "request", fake_request)
    monkeypatch.setattr(alpaca_trading, "TradingClient", Recorded)
    monkeypatch.setattr(alpaca_rest, "_keys", lambda: ("k", "s"))
    monkeypatch.setattr(securities, "dotenv_values", lambda path: {})
    monkeypatch.delenv("ALPACA_MODE", raising=False)
    return made, seen


def test_trading_client_requests_get_the_default_timeout(trading):
    _, seen = trading
    assert securities.fetch_alpaca_assets() == []
    (kwargs,) = seen
    assert kwargs["url"].endswith("/assets")
    assert kwargs["timeout"] == (10, 30)


def test_trading_client_keeps_an_explicit_timeout(trading):
    made, seen = trading
    securities.fetch_alpaca_assets()
    (client,) = made
    client._session.request("GET", "https://example.invalid", timeout=5)
    assert [k["timeout"] for k in seen] == [(10, 30), 5]
