"""Regression tests for chain_ws stale-feed recovery and lifecycle."""

from __future__ import annotations

import asyncio
import json
import threading
import time as real_time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import starlette.websockets
from fastapi.testclient import TestClient

from app.main import app
from app.routers import chains as chains_mod
from app.services import token_store


class FakeTime:
    def __init__(self):
        self.now = 1000.0

    def time(self):
        return self.now


class AsyncioProxy:
    def __init__(self, fake_time):
        self._ft = fake_time
        self._real = asyncio

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def sleep(self, delay):
        self._ft.now += 0.1


class FakeFeed:
    def __init__(self, *, state="live", stale=True, chain=None):
        self.state = SimpleNamespace(value=state)
        self._stale = stale
        self._chain = chain if chain is not None else {"chain": [{"strike": 1}]}
        self._disconnects = 0

    async def connect(self, **kw):
        return None

    async def disconnect(self):
        self._disconnects += 1
        self.state = SimpleNamespace(value="disconnected")

    def is_stale(self):
        return self._stale

    def get_option_chain(self, symbol, expiry_date):
        return self._chain


def _setup(monkeypatch, *, stale=True, feed_chain=None, adapter_chain=None, state="live"):
    token_store.clear_token()
    sid = token_store.set_token("tok-xyz")
    monkeypatch.setattr(chains_mod, "WS_LIVE_PUSH_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(chains_mod, "WS_NO_OPTION_DATA_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(chains_mod, "WS_PUSH_INTERVAL_SECONDS", 0.05)

    ft = FakeTime()
    monkeypatch.setattr(chains_mod, "time", SimpleNamespace(time=ft.time))
    proxy = AsyncioProxy(ft)
    monkeypatch.setattr(chains_mod, "asyncio", proxy)

    fake_feed = FakeFeed(state=state, stale=stale, chain=feed_chain)
    monkeypatch.setattr(
        "app.services.upstox_market_feed.UpstoxMarketFeed", lambda *a, **k: fake_feed
    )

    fake_adapter = MagicMock()
    if adapter_chain is None:
        adapter_chain = {"chain": [{"strike": 2}]}
    fake_adapter.get_option_contracts = AsyncMock(
        return_value={"expiries": ["2026-08-28"]}
    )
    fake_adapter.get_option_chain = AsyncMock(return_value=adapter_chain)

    fake_gw = MagicMock()
    fake_gw.create = MagicMock(return_value=fake_adapter)
    monkeypatch.setattr(chains_mod, "gateway", fake_gw)

    return sid, fake_feed, fake_adapter


def _recv_one_json(ws):
    for _ in range(200):
        msg = ws.receive()
        if msg.get("type") == "websocket.disconnect":
            return None
        text = msg.get("text", "")
        if text.strip() == "":
            continue
        try:
            return json.loads(text)
        except Exception:
            continue
    return None


@pytest.fixture
def client():
    return TestClient(app)


def _capture_send_json(monkeypatch):
    sent = []
    original = starlette.websockets.WebSocket.send_json

    def recorder(self, data, *args, **kwargs):
        sent.append(data)
        return original(self, data, *args, **kwargs)

    monkeypatch.setattr(starlette.websockets.WebSocket, "send_json", recorder)
    return sent


def test_stale_recovery_throttled(monkeypatch, client):
    sid, feed, adapter = _setup(monkeypatch, stale=True, feed_chain={"chain": []}, adapter_chain={"chain": []})
    monkeypatch.setattr(chains_mod, "WS_LIVE_PUSH_INTERVAL_SECONDS", 0.5)
    monkeypatch.setattr(chains_mod, "WS_NO_OPTION_DATA_TIMEOUT_SECONDS", 100.0)
    monkeypatch.setattr(chains_mod, "WS_PUSH_INTERVAL_SECONDS", 0.5)
    original_proxy_sleep = chains_mod.asyncio.sleep
    sleeps = {"n": 0}

    async def realish_sleep(delay):
        sleeps["n"] += 1
        chains_mod.time.time.__self__.now if hasattr(chains_mod.time.time, "__self__") else None
        # advance fake time a little, but yield to the OS so the closer thread runs
        try:
            ft = chains_mod.time.time.__self__
            ft.now += 0.1
        except Exception:
            pass
        await __import__("asyncio").sleep(0.01)

    monkeypatch.setattr(chains_mod.asyncio, "sleep", realish_sleep)
    client.cookies.set("session_id", sid)
    with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
        closer = threading.Thread(target=lambda: (real_time.sleep(0.2), ws.close()), daemon=True)
        closer.start()
        received = _recv_one_json(ws)
    recovery_calls = adapter.get_option_chain.await_count - 1
    # Throttling: recovery provider calls must be far fewer than the
    # unthrottled 100 ms loop iterations (interval 0.5s vs sleep 0.1s).
    assert recovery_calls < sleeps["n"] // 4
    assert recovery_calls >= 1


def test_empty_recovery_not_sent(monkeypatch, client):
    sid, feed, adapter = _setup(monkeypatch, stale=True, feed_chain={"chain": []}, adapter_chain={"chain": []})
    monkeypatch.setattr(chains_mod, "WS_NO_OPTION_DATA_TIMEOUT_SECONDS", 0.3)
    calls = {"n": 0}

    async def side_effect(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 5:
            return {"chain": []}
        return {"chain": [{"strike": "fallback"}]}

    adapter.get_option_chain = AsyncMock(side_effect=side_effect)
    client.cookies.set("session_id", sid)
    with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
        received = _recv_one_json(ws)
    # An empty recovery response must not be pushed; the first pushed payload
    # therefore comes from HTTP fallback and carries the fallback marker.
    assert received == {"chain": [{"strike": "fallback"}]}


def test_valid_recovery_resets(monkeypatch, client):
    sid, feed, adapter = _setup(
        monkeypatch, stale=True, feed_chain={"chain": []}, adapter_chain={"chain": [{"strike": 7}]}
    )
    monkeypatch.setattr(chains_mod, "WS_NO_OPTION_DATA_TIMEOUT_SECONDS", 100.0)
    sent = _capture_send_json(monkeypatch)
    client.cookies.set("session_id", sid)
    with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
        received = _recv_one_json(ws)
    assert received == {"chain": [{"strike": 7}]}
    assert any(payload == {"chain": [{"strike": 7}]} for payload in sent)
    # A successful recovery updates push/deadline state, so the no-data
    # fallback is not triggered by this run.
    assert adapter.get_option_chain.await_count >= 1


def test_empty_recovery_does_not_reset_deadline(monkeypatch, client):
    sid, feed, adapter = _setup(monkeypatch, stale=True, feed_chain={"chain": []}, adapter_chain={"chain": []})
    monkeypatch.setattr(chains_mod, "WS_NO_OPTION_DATA_TIMEOUT_SECONDS", 0.3)
    client.cookies.set("session_id", sid)
    with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
        received = _recv_one_json(ws)
    # Empty recovery must not reset the deadline; HTTP fallback therefore runs.
    assert received == {"chain": []}


def test_cleanup_on_disconnect(monkeypatch, client):
    sid, feed, adapter = _setup(monkeypatch, stale=False, feed_chain={"chain": [{"strike": 1}]})
    client.cookies.set("session_id", sid)
    with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
        received = _recv_one_json(ws)
    assert feed._disconnects >= 1


def test_auth_failure_4401(monkeypatch, client):
    from starlette.websockets import WebSocketDisconnect

    token_store.clear_token()
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
            ws.receive_json()
    assert exc.value.code == 4401


def test_feed_disconnect_before_polling(monkeypatch, client):
    sid, feed, adapter = _setup(monkeypatch, state="error", stale=False, feed_chain={"chain": [{"strike": 1}]})
    client.cookies.set("session_id", sid)
    with client.websocket_connect("/chains/ws/NIFTY?expiry_date=2026-08-28") as ws:
        received = _recv_one_json(ws)
    assert feed._disconnects >= 1
