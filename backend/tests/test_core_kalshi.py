"""Tests for the Kalshi client: signing, REST, and the websocket client."""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

from verbatim.core import kalshi
from verbatim.core.kalshi import (
    KalshiClient,
    KalshiSigner,
    KalshiWebSocket,
    sign_message,
    signing_message,
)


def test_signing_message_fixed_fixture():
    """The signed message is exactly timestamp+METHOD+path (fixed fixture)."""
    msg = signing_message(1700000000000, "get", "/trade-api/v2/markets")
    assert msg == "1700000000000GET/trade-api/v2/markets"


def test_signature_verifies_against_public_key(rsa_key):
    """A produced RSA-PSS signature verifies against the public key.

    RSA-PSS is randomized, so we assert verifiability + the exact signed
    message rather than a frozen signature blob.
    """
    ts, method, path = 1700000000000, "GET", "/trade-api/v2/markets"
    message = signing_message(ts, method, path)
    sig_b64 = sign_message(rsa_key, message)
    # Verify with the public key; raises on failure.
    rsa_key.public_key().verify(
        base64.b64decode(sig_b64),
        message.encode("utf-8"),
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )


def test_signer_headers_have_all_three(rsa_key):
    """Signer emits the three Kalshi auth headers with a fixed timestamp."""
    signer = KalshiSigner("key-123", rsa_key)
    headers = signer.headers("GET", "/trade-api/v2/markets", timestamp_ms=1700000000000)
    assert headers["KALSHI-ACCESS-KEY"] == "key-123"
    assert headers["KALSHI-ACCESS-TIMESTAMP"] == "1700000000000"
    assert headers["KALSHI-ACCESS-SIGNATURE"]


def test_signer_from_settings_requires_creds(monkeypatch):
    """from_settings raises a clear error when credentials are missing."""
    monkeypatch.setattr(kalshi.settings, "kalshi_api_key_id", None)
    with pytest.raises(RuntimeError, match="Kalshi credentials missing"):
        KalshiSigner.from_settings()


def test_load_private_key_roundtrip(tmp_path, rsa_key):
    """A PEM written to disk loads back as an RSA key."""
    from cryptography.hazmat.primitives import serialization

    pem = rsa_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "key.pem"
    path.write_bytes(pem)
    loaded = kalshi.load_private_key(str(path))
    assert loaded.key_size == 2048


def test_load_private_key_rejects_non_rsa(tmp_path):
    """A non-RSA key is rejected with a TypeError."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path = tmp_path / "ed.pem"
    path.write_bytes(pem)
    with pytest.raises(TypeError):
        kalshi.load_private_key(str(path))


@pytest.mark.asyncio
async def test_client_signs_and_parses(rsa_key):
    """The REST client signs requests and returns parsed JSON; query excluded."""
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["auth"] = request.headers.get("KALSHI-ACCESS-KEY")
        return httpx.Response(200, json={"markets": [{"ticker": "X"}]})

    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport)
    signer = KalshiSigner("key-1", rsa_key)
    async with KalshiClient(signer, http=http, base_url="https://api.test/trade-api/v2") as c:
        data = await c.get_markets(status="open", limit=5)
    assert data["markets"][0]["ticker"] == "X"
    assert captured["auth"] == "key-1"
    assert captured["path"] == "/trade-api/v2/markets"


@pytest.mark.asyncio
async def test_client_get_market_and_orderbook_and_events(rsa_key):
    """Convenience endpoints hit the right paths."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    c = KalshiClient(KalshiSigner("k", rsa_key), http=http, base_url="https://x/trade-api/v2")
    await c.get_market("MKT-1")
    await c.get_orderbook("MKT-1")
    await c.get_events(cursor="abc")
    await c.get_events()  # no cursor -> falsy-cursor branch
    await c.get_markets(cursor="next")
    await c.aclose()
    assert "/trade-api/v2/markets/MKT-1" in seen
    assert "/trade-api/v2/markets/MKT-1/orderbook" in seen
    assert "/trade-api/v2/events" in seen


# --------------------------------------------------------------------------- WS


class FakeWS:
    """A minimal fake websocket that yields queued frames then stops."""

    def __init__(self, frames: list[str], sent: list[str], fail_first: bool = False):
        """Store frames to yield, a list to record sends, and a fail flag."""
        self._frames = frames
        self.sent = sent
        self._fail_first = fail_first

    async def __aenter__(self):
        """Enter the async context, optionally failing to simulate a drop."""
        if self._fail_first:
            raise ConnectionError("boom")
        return self

    async def __aexit__(self, *exc):
        """No-op async exit."""
        return None

    async def send(self, data: str):
        """Record an outbound frame."""
        self.sent.append(data)

    def __aiter__(self):
        """Iterate queued inbound frames."""
        return self._gen()

    async def _gen(self):
        """Yield each queued frame once."""
        for f in self._frames:
            yield f


@pytest.mark.asyncio
async def test_ws_subscribe_and_receive(rsa_key):
    """WS connects, resubscribes, records the confirmed sid, dispatches messages."""
    received: list[dict] = []
    sent: list[str] = []

    frames = [
        json.dumps({"type": "subscribed", "msg": {"sid": 42, "channel": "orderbook_delta"}}),
        json.dumps({"type": "orderbook_delta", "msg": {"price": 55}}),
    ]

    def connector(url, extra_headers=None):
        return FakeWS(frames, sent)

    async def on_msg(m):
        received.append(m)

    ws = KalshiWebSocket(
        signer=KalshiSigner("k", rsa_key),
        on_message=on_msg,
        connect=connector,
    )
    await ws.subscribe("orderbook_delta", ["MKT-1", "MKT-2"])
    await ws.run(max_reconnects=1)

    # subscribe frame was sent on connect
    assert any("subscribe" in s for s in sent)
    # both frames dispatched
    assert received[0]["type"] == "subscribed"
    assert received[1]["msg"]["price"] == 55
    # sid recorded on the stored subscription
    sub = next(iter(ws._subs.values()))
    assert sub.sid == 42


@pytest.mark.asyncio
async def test_ws_reconnects_with_backoff(rsa_key, monkeypatch):
    """A transport error triggers a backed-off reconnect, then success."""
    sleeps: list[float] = []
    calls = {"n": 0}
    sent: list[str] = []

    def connector(url, extra_headers=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return FakeWS([], sent, fail_first=True)
        return FakeWS(
            [json.dumps({"type": "subscribed", "msg": {"sid": 1, "channel": "orderbook_delta"}})],
            sent,
        )

    async def collected_messages(m):
        return None

    ws = KalshiWebSocket(
        signer=KalshiSigner("k", rsa_key), on_message=collected_messages, connect=connector
    )

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(ws, "_sleep", fake_sleep)
    await ws.subscribe("orderbook_delta", ["MKT-1"])
    await ws.run(max_reconnects=2)
    assert calls["n"] == 2
    assert sleeps  # backoff slept at least once


@pytest.mark.asyncio
async def test_ws_stop_halts_loop(rsa_key):
    """stop() prevents further reconnect iterations."""
    sent: list[str] = []

    def connector(url, extra_headers=None):
        return FakeWS([], sent)

    async def on_msg(m):
        return None

    ws = KalshiWebSocket(signer=KalshiSigner("k", rsa_key), on_message=on_msg, connect=connector)
    ws.stop()
    await ws.run(max_reconnects=5)
    # never connected because running was False from the start
    assert sent == []
