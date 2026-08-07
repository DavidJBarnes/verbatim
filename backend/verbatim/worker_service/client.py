"""HTTP client for the DeepOdds Verbatim API.

This is the worker's ONLY outbound dependency. The GPU box holds no database
credentials, no AWS credentials and no Kalshi key — it authenticates with a single
service token and receives short-lived presigned URLs for clip upload.

Every method is failure-tolerant by design: a push that fails must never take down
the detection pipeline, because the audio is live and unrepeatable. Pushes log and
drop; only `fetch_work` propagates, since a supervisor that cannot see its work
list has nothing useful to do anyway.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from verbatim.core.logging import get_logger

log = get_logger("verbatim.worker.client")


class DeepOddsClient:
    """Thin async client over the /api/v1/verbatim worker routes."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 20.0) -> None:
        self._base = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=f"{self._base}/api/v1/verbatim",
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- pull -------------------------------------------------------------
    async def fetch_work(self) -> dict[str, Any]:
        resp = await self._client.get("/worker/work")
        resp.raise_for_status()
        return resp.json()

    # -- push -------------------------------------------------------------
    async def _post(self, path: str, payload: dict) -> dict | None:
        """POST and swallow failures.

        A dropped transcript line costs a line of console output; an exception
        escaping into `process_chunk` would kill ingest for a live stream.
        """
        try:
            resp = await self._client.post(path, json=payload)
            resp.raise_for_status()
            return resp.json() if resp.content else None
        except Exception as exc:  # noqa: BLE001
            log.warning("push_failed", path=path, error=str(exc))
            return None

    async def push_transcripts(self, chunks: list[dict]) -> None:
        if chunks:
            await self._post("/worker/transcripts", {"chunks": chunks})

    async def push_near_miss(self, payload: dict) -> None:
        await self._post("/worker/near-miss", payload)

    async def push_detection(self, payload: dict) -> dict | None:
        return await self._post("/worker/detections", payload)

    async def push_heartbeat(self, payload: dict) -> None:
        await self._post("/worker/heartbeats", payload)

    async def push_stream_status(
        self, stream_id: int, status: str, restart_count: int | None = None
    ) -> None:
        await self._post(
            "/worker/stream-status",
            {"stream_id": stream_id, "status": status, "restart_count": restart_count},
        )

    # -- clips ------------------------------------------------------------
    async def upload_clip(self, stream_id: int, data: bytes) -> str | None:
        """Upload evidence audio straight to S3 and return its object key.

        Two hops on purpose: DeepOdds signs, we upload. Clip bytes never transit
        the API box, which has 5GB of disk and a history of memory pressure.
        """
        try:
            resp = await self._client.post(
                "/worker/clip-url", json={"stream_id": stream_id, "suffix": "wav"}
            )
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:  # noqa: BLE001
            log.warning("clip_url_failed", error=str(exc))
            return None
        try:
            # Bare client: the presigned URL carries its own auth, and sending our
            # service token to S3 would be both useless and a leak.
            async with httpx.AsyncClient(timeout=60.0) as raw:
                put = await raw.put(body["url"], content=data)
                put.raise_for_status()
            return body["key"]
        except Exception as exc:  # noqa: BLE001
            log.warning("clip_upload_failed", error=str(exc))
            return None


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None
