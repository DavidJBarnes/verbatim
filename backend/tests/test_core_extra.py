"""Supplemental core tests closing remaining branch/line gaps."""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives import serialization

from verbatim.core import db as dbmod
from verbatim.core import kalshi
from verbatim.core.kalshi import KalshiClient, KalshiSigner, KalshiWebSocket
from verbatim.core.logging import get_logger


def test_signer_from_settings_success(tmp_path, rsa_key, monkeypatch):
    """from_settings builds a signer when creds and key file are present."""
    pem = rsa_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "k.pem"
    path.write_bytes(pem)
    monkeypatch.setattr(kalshi.settings, "kalshi_api_key_id", "key-1")
    monkeypatch.setattr(kalshi.settings, "kalshi_private_key_path", str(path))
    signer = KalshiSigner.from_settings()
    assert signer.api_key_id == "key-1"


@pytest.mark.asyncio
async def test_client_owns_and_closes_http(rsa_key):
    """A client that creates its own http closes it on aclose."""
    client = KalshiClient(KalshiSigner("k", rsa_key), base_url="https://x/trade-api/v2")
    assert client._owns_http is True
    await client.aclose()  # exercises the owned-close path
    assert client._http.is_closed


@pytest.mark.asyncio
async def test_ws_subscribe_while_connected(rsa_key):
    """Subscribing while connected sends the subscribe frame immediately."""
    sent: list[str] = []

    class LiveWS:
        async def send(self, data):
            sent.append(data)

    async def on_msg(m):
        return None

    ws = KalshiWebSocket(signer=KalshiSigner("k", rsa_key), on_message=on_msg)
    ws._ws = LiveWS()  # pretend we're connected
    await ws.subscribe("orderbook_delta", ["MK"])
    assert sent and "subscribe" in sent[0]


@pytest.mark.asyncio
async def test_ws_handle_sid_skips_nonmatching_sub(rsa_key):
    """sid assignment skips subs on other channels."""
    async def on_msg(m):
        return None

    ws = KalshiWebSocket(signer=KalshiSigner("k", rsa_key), on_message=on_msg)
    await ws.subscribe("ticker", ["A"])  # different channel, should be skipped
    await ws.subscribe("orderbook_delta", ["B"])
    await ws._handle(json.dumps({"type": "subscribed", "msg": {"sid": 7, "channel": "orderbook_delta"}}))
    subs = {s.channel: s for s in ws._subs.values()}
    assert subs["orderbook_delta"].sid == 7
    assert subs["ticker"].sid is None

    # a subscribed message for an unknown channel matches no sub (loop exhausts)
    await ws._handle(json.dumps({"type": "subscribed", "msg": {"sid": 9, "channel": "nope"}}))
    assert all(s.sid != 9 for s in ws._subs.values())


@pytest.mark.asyncio
async def test_ws_stop_during_message_breaks(rsa_key):
    """stop() during message handling breaks the loop before reconnecting."""
    sent: list[str] = []

    class FakeWS:
        def __init__(self):
            self._frames = [json.dumps({"type": "x", "msg": {}})]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def send(self, data):
            sent.append(data)

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for f in self._frames:
                yield f

    ws = None
    connects = {"n": 0}

    def connector(url, extra_headers=None):
        connects["n"] += 1
        return FakeWS()

    async def on_msg(m):
        ws.stop()  # request stop while handling the first message

    ws = KalshiWebSocket(signer=KalshiSigner("k", rsa_key), on_message=on_msg, connect=connector)
    await ws.run(max_reconnects=5)
    assert connects["n"] == 1  # stopped after the first connection, no reconnect


def test_bound_logger_debug_and_error(capsys):
    """BoundLogger.debug and .error emit records with structured fields."""
    from verbatim.core import logging as vlog

    vlog.configure_logging("DEBUG")
    log = get_logger("verbatim.extra")
    log.debug("dbg", a=1)
    log.error("err", b=2)
    lines = capsys.readouterr().out.strip().splitlines()
    payloads = [json.loads(x) for x in lines[-2:]]
    assert {p["message"] for p in payloads} == {"dbg", "err"}


@pytest.mark.asyncio
async def test_dispose_engine_when_none():
    """dispose_engine is a safe no-op when no engine exists."""
    dbmod._engine = None
    dbmod._sessionmaker = None
    await dbmod.dispose_engine()  # exercises the engine-is-None branch
    assert dbmod._engine is None
