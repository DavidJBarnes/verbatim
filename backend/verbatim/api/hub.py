"""Websocket fan-out hub.

A single :class:`Hub` multiplexes live events (transcript lines, near-miss
pulses, detections, heartbeats, market ticks) to every connected console client.
Workers call :meth:`broadcast`; the API's ``/ws`` endpoint registers sockets via
:meth:`connect`/:meth:`disconnect`. Broadcasts are resilient: a client that
errors on send is dropped rather than breaking the fan-out.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from verbatim.core.logging import get_logger

log = get_logger("verbatim.api.hub")


class WebSocketLike(Protocol):
    """Minimal async websocket surface used by the hub (eases testing)."""

    async def send_json(self, data: Any) -> None:
        """Send a JSON-serializable payload to the client."""
        ...


class Hub:
    """Tracks connected websockets and broadcasts events to all of them."""

    def __init__(self) -> None:
        """Initialize an empty connection set with a guarding lock."""
        self._clients: set[WebSocketLike] = set()
        self._lock = asyncio.Lock()

    @property
    def client_count(self) -> int:
        """Number of currently connected clients."""
        return len(self._clients)

    async def connect(self, ws: WebSocketLike) -> None:
        """Register a websocket as a broadcast target."""
        async with self._lock:
            self._clients.add(ws)
        log.info("ws_client_connected", clients=len(self._clients))

    async def disconnect(self, ws: WebSocketLike) -> None:
        """Deregister a websocket (idempotent)."""
        async with self._lock:
            self._clients.discard(ws)
        log.info("ws_client_disconnected", clients=len(self._clients))

    async def broadcast(self, event_type: str, payload: dict[str, Any]) -> None:
        """Send ``{"type": event_type, "data": payload}`` to every client.

        Clients that raise on send are dropped so one dead socket cannot stall
        the fan-out.
        """
        message = {"type": event_type, "data": payload}
        async with self._lock:
            targets = list(self._clients)
        dead: list[WebSocketLike] = []
        for ws in targets:
            try:
                await ws.send_json(message)
            except Exception:  # noqa: BLE001 - drop broken clients
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)
            log.warning("ws_clients_dropped", dropped=len(dead))


hub = Hub()
