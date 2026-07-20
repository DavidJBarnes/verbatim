"""Kalshi API v2 client: RSA request signing, REST helpers, and a resilient
async websocket client.

Authentication follows Kalshi's scheme: each request carries three headers ---
``KALSHI-ACCESS-KEY`` (the api key id), ``KALSHI-ACCESS-TIMESTAMP`` (unix epoch
milliseconds), and ``KALSHI-ACCESS-SIGNATURE`` (RSA-PSS/SHA-256 signature of the
concatenation ``timestamp + METHOD + path``, base64-encoded). The signed
``path`` excludes the query string.

RSA-PSS signatures are randomized, so two signings of the same message differ.
Tests therefore verify a signature against the public key (and assert the exact
signed *message*) rather than comparing to a frozen signature blob.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from verbatim.core.config import settings
from verbatim.core.logging import get_logger

log = get_logger("verbatim.kalshi")


def load_private_key(path: str) -> RSAPrivateKey:
    """Load an unencrypted RSA private key in PEM format from ``path``."""
    with open(path, "rb") as fh:
        key = serialization.load_pem_private_key(fh.read(), password=None)
    if not isinstance(key, RSAPrivateKey):
        raise TypeError("Kalshi private key must be an RSA key")
    return key


def sign_message(private_key: RSAPrivateKey, message: str) -> str:
    """Return the base64 RSA-PSS/SHA-256 signature of ``message``.

    Uses MGF1(SHA-256) and a salt length equal to the digest length, matching
    Kalshi's reference implementation.
    """
    signature = private_key.sign(
        message.encode("utf-8"),
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode("ascii")


def signing_message(timestamp_ms: int, method: str, path: str) -> str:
    """Build the exact string that gets signed for a request.

    Args:
        timestamp_ms: Unix epoch milliseconds.
        method: HTTP method; upper-cased for signing.
        path: Request path *without* query string (e.g. ``/trade-api/v2/markets``).
    """
    return f"{timestamp_ms}{method.upper()}{path}"


class KalshiSigner:
    """Produces authentication headers for Kalshi requests."""

    def __init__(self, api_key_id: str, private_key: RSAPrivateKey) -> None:
        """Store the api key id and loaded private key used for signing."""
        self.api_key_id = api_key_id
        self.private_key = private_key

    @classmethod
    def from_settings(cls) -> KalshiSigner:
        """Construct a signer from configured credentials.

        Raises:
            RuntimeError: if the api key id or private key path is unset.
        """
        if not settings.kalshi_api_key_id or not settings.kalshi_private_key_path:
            raise RuntimeError(
                "Kalshi credentials missing: set KALSHI_API_KEY_ID and "
                "KALSHI_PRIVATE_KEY_PATH."
            )
        return cls(
            settings.kalshi_api_key_id,
            load_private_key(settings.kalshi_private_key_path),
        )

    def headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict[str, str]:
        """Return the three Kalshi auth headers for a request.

        Args:
            method: HTTP method.
            path: Path without query string.
            timestamp_ms: Optional fixed timestamp (ms); defaults to now.
        """
        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        message = signing_message(ts, method, path)
        return {
            "KALSHI-ACCESS-KEY": self.api_key_id,
            "KALSHI-ACCESS-SIGNATURE": sign_message(self.private_key, message),
            "KALSHI-ACCESS-TIMESTAMP": str(ts),
        }


class KalshiClient:
    """Async REST client for the Kalshi trade API v2.

    Wraps an :class:`httpx.AsyncClient` and signs every request. Inject a
    pre-built client and signer in tests to mock the transport.
    """

    def __init__(
        self,
        signer: KalshiSigner,
        http: httpx.AsyncClient | None = None,
        base_url: str | None = None,
    ) -> None:
        """Create the client.

        Args:
            signer: Configured :class:`KalshiSigner`.
            http: Optional injected httpx client (for tests / connection reuse).
            base_url: Optional base URL override; defaults to settings.
        """
        self.signer = signer
        self.base_url = (base_url or settings.kalshi_api_base).rstrip("/")
        self._http = http or httpx.AsyncClient(timeout=15.0)
        self._owns_http = http is None

    async def __aenter__(self) -> KalshiClient:
        """Enter async context, returning self."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Close the underlying client on context exit if we own it."""
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying httpx client if this instance created it."""
        if self._owns_http:
            await self._http.aclose()

    def _sign_path(self, url: str) -> str:
        """Return the path portion of ``url`` used for signing (no query)."""
        return urlparse(url).path

    async def request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """Perform a signed request and return the parsed JSON body.

        Args:
            method: HTTP method.
            path: API path relative to the base URL (leading slash optional).
            **kwargs: Passed through to httpx (``params``, ``json``, ...).
        """
        url = f"{self.base_url}/{path.lstrip('/')}"
        auth = self.signer.headers(method, self._sign_path(url))
        resp = await self._http.request(method, url, headers=auth, **kwargs)
        resp.raise_for_status()
        return resp.json()

    async def get_markets(
        self, *, status: str = "open", limit: int = 100, cursor: str | None = None, **params: Any
    ) -> dict[str, Any]:
        """List markets, filtered by ``status`` with pagination support."""
        query: dict[str, Any] = {"status": status, "limit": limit, **params}
        if cursor:
            query["cursor"] = cursor
        return await self.request("GET", "/markets", params=query)

    async def get_events(
        self, *, status: str = "open", limit: int = 100, cursor: str | None = None, **params: Any
    ) -> dict[str, Any]:
        """List events, filtered by ``status`` with pagination support."""
        query: dict[str, Any] = {"status": status, "limit": limit, **params}
        if cursor:
            query["cursor"] = cursor
        return await self.request("GET", "/events", params=query)

    async def get_market(self, ticker: str) -> dict[str, Any]:
        """Fetch a single market by ticker."""
        return await self.request("GET", f"/markets/{ticker}")

    async def get_orderbook(self, ticker: str, depth: int = 100) -> dict[str, Any]:
        """Fetch the current orderbook snapshot for a market ticker."""
        return await self.request("GET", f"/markets/{ticker}/orderbook", params={"depth": depth})


# ---------------------------------------------------------------------------
# Websocket client
# ---------------------------------------------------------------------------


@dataclass
class Subscription:
    """A pending or active websocket channel subscription.

    Attributes:
        channel: Kalshi channel name, e.g. ``"orderbook_delta"``.
        market_tickers: Tickers the subscription covers.
        sid: Server-assigned subscription id, populated once confirmed.
    """

    channel: str
    market_tickers: tuple[str, ...]
    sid: int | None = None


MessageHandler = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class KalshiWebSocket:
    """Resilient async websocket client for Kalshi orderbook channels.

    Reconnects with exponential backoff and re-establishes all subscriptions
    after every (re)connect. The ``connect`` callable is injected so tests can
    supply a fake transport; in production it defaults to ``websockets.connect``.

    Attributes:
        signer: Signer used to authenticate the websocket handshake.
        on_message: Async callback invoked for each non-control message.
    """

    signer: KalshiSigner
    on_message: MessageHandler
    url: str = field(default_factory=lambda: settings.kalshi_ws_url)
    connect: Callable[..., Any] | None = None
    _subs: dict[str, Subscription] = field(default_factory=dict)
    _cmd_id: int = 0
    _ws: Any = None
    _running: bool = False

    def _next_id(self) -> int:
        """Return a monotonically increasing command id for WS messages."""
        self._cmd_id += 1
        return self._cmd_id

    def _connector(self) -> Callable[..., Any]:
        """Return the websocket connect callable (injected or the real one)."""
        if self.connect is not None:
            return self.connect
        import websockets  # imported lazily so tests need not install it

        return websockets.connect

    def _auth_headers(self) -> dict[str, str]:
        """Return signed headers for the websocket handshake path."""
        path = urlparse(self.url).path
        return self.signer.headers("GET", path)

    async def subscribe(self, channel: str, market_tickers: list[str]) -> None:
        """Register (and, if connected, send) a channel subscription.

        Subscriptions are remembered so they are re-sent verbatim after a
        reconnect.
        """
        key = f"{channel}:{','.join(sorted(market_tickers))}"
        self._subs[key] = Subscription(channel=channel, market_tickers=tuple(market_tickers))
        if self._ws is not None:
            await self._send_subscribe(self._subs[key])

    async def _send_subscribe(self, sub: Subscription) -> None:
        """Send a single subscribe command over the live websocket."""
        import json

        cmd = {
            "id": self._next_id(),
            "cmd": "subscribe",
            "params": {
                "channels": [sub.channel],
                "market_tickers": list(sub.market_tickers),
            },
        }
        await self._ws.send(json.dumps(cmd))
        log.info("ws_subscribe_sent", channel=sub.channel, tickers=list(sub.market_tickers))

    async def _resubscribe_all(self) -> None:
        """Re-send every remembered subscription after a (re)connect."""
        for sub in self._subs.values():
            sub.sid = None
            await self._send_subscribe(sub)

    async def _handle(self, raw: str | bytes) -> None:
        """Parse one raw frame and dispatch confirmations / data messages."""
        import json

        msg = json.loads(raw)
        if msg.get("type") == "subscribed":
            sid = msg.get("msg", {}).get("sid")
            channel = msg.get("msg", {}).get("channel")
            for sub in self._subs.values():
                if sub.channel == channel and sub.sid is None:
                    sub.sid = sid
                    break
        await self.on_message(msg)

    async def run(self, max_reconnects: int | None = None) -> None:
        """Connect and process messages, reconnecting on failure.

        Args:
            max_reconnects: Optional cap on reconnect attempts (used by tests to
                make ``run`` terminate). ``None`` means run until :meth:`stop`.
        """
        self._running = True
        backoff = settings.kalshi_ws_reconnect_base_s
        attempts = 0
        # Exits are explicit breaks (stop requested / max reconnects reached).
        while True:
            try:
                async with self._connector()(self.url, extra_headers=self._auth_headers()) as ws:
                    self._ws = ws
                    backoff = settings.kalshi_ws_reconnect_base_s  # reset on success
                    await self._resubscribe_all()
                    async for raw in ws:
                        await self._handle(raw)
            except Exception as exc:  # noqa: BLE001 - reconnect on any transport error
                log.warning("ws_disconnected", error=str(exc), backoff_s=backoff)
            finally:
                self._ws = None
            if not self._running:
                break
            attempts += 1
            if max_reconnects is not None and attempts >= max_reconnects:
                break
            await self._sleep(backoff)
            backoff = min(backoff * 2, settings.kalshi_ws_reconnect_max_s)

    async def _sleep(self, seconds: float) -> None:
        """Sleep between reconnects (indirection point for tests)."""
        import asyncio

        await asyncio.sleep(seconds)

    def stop(self) -> None:
        """Signal :meth:`run` to stop after the current iteration."""
        self._running = False
