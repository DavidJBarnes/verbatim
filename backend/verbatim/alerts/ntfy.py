"""Thin async ntfy client.

Publishes messages to ``{NTFY_URL}/{NTFY_TOPIC}`` with title, priority, tags, and
an optional click-through URL. When an attachment path is supplied the file is
sent as the request body (with the human message moved to the ``Message``
header), which is how ntfy attaches files.

The httpx client is injected so tests mock the transport; :meth:`configured`
reflects whether credentials are present for degraded-mode handling upstream.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from verbatim.core.config import settings
from verbatim.core.logging import get_logger

log = get_logger("verbatim.alerts.ntfy")


class NtfyClient:
    """Publishes alerts to an ntfy topic."""

    def __init__(
        self,
        http: httpx.AsyncClient | None = None,
        base_url: str | None = None,
        topic: str | None = None,
    ) -> None:
        """Create the client, defaulting URL/topic from settings."""
        self.base_url = (base_url if base_url is not None else settings.ntfy_url) or ""
        self.topic = (topic if topic is not None else settings.ntfy_topic) or ""
        self._http = http or httpx.AsyncClient(timeout=10.0)
        self._owns_http = http is None

    @property
    def configured(self) -> bool:
        """Whether a base URL and topic are both set."""
        return bool(self.base_url and self.topic)

    @property
    def url(self) -> str:
        """The full publish URL for the configured topic."""
        return f"{self.base_url.rstrip('/')}/{self.topic}"

    async def aclose(self) -> None:
        """Close the underlying httpx client if this instance created it."""
        if self._owns_http:
            await self._http.aclose()

    async def publish(
        self,
        title: str,
        body: str,
        priority: str = "default",
        click_url: str | None = None,
        tags: list[str] | None = None,
        attach_path: str | Path | None = None,
    ) -> bool:
        """Publish one message; returns True on a 2xx response.

        Raises:
            RuntimeError: if the client is not configured (caller handles the
                degraded path).
        """
        if not self.configured:
            raise RuntimeError("ntfy is not configured (NTFY_URL / NTFY_TOPIC unset)")
        headers: dict[str, str] = {"Title": title, "Priority": priority}
        if tags:
            headers["Tags"] = ",".join(tags)
        if click_url:
            headers["Click"] = click_url

        if attach_path is not None:
            path = Path(attach_path)
            headers["Message"] = body
            headers["Filename"] = path.name
            content = path.read_bytes()
        else:
            content = body.encode("utf-8")

        resp = await self._http.post(self.url, content=content, headers=headers)
        ok = resp.is_success
        log.info("ntfy_published", status=resp.status_code, priority=priority, ok=ok)
        return ok
