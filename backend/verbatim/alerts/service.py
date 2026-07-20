"""Alert service: push confirmed-detection evidence and operational notices.

On a confirmed detection this builds the evidence bundle (transcript snippet,
current yes bid/ask from the orderbook logger's latest book, seconds-to-deadline,
console click-through, and the extracted WAV clip), pushes it to ntfy at urgent
priority, and records an :class:`~verbatim.core.models.Alert` row with the send
latency. It also emits low-priority operational alerts (stream died, parser
needs review, GPU restart). Every send is persisted whether or not it succeeds;
when ntfy is unconfigured the alert is recorded as not-sent (degraded mode).
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.alerts.ntfy import NtfyClient
from verbatim.core.logging import get_logger
from verbatim.core.models import Alert, AlertKind, Detection

log = get_logger("verbatim.alerts")


def _now() -> datetime:
    """Return the current UTC time (module-level indirection for tests)."""
    return datetime.now(tz=UTC)


def build_detection_body(
    transcript_snippet: str,
    yes_bid: int | None,
    yes_ask: int | None,
    seconds_to_deadline: float | None,
) -> str:
    """Compose the human-readable detection alert body."""
    lines = [f"“{transcript_snippet.strip()}”"]
    if yes_bid is not None or yes_ask is not None:
        lines.append(f"YES bid/ask: {yes_bid if yes_bid is not None else '-'}¢ / "
                     f"{yes_ask if yes_ask is not None else '-'}¢")
    if seconds_to_deadline is not None:
        lines.append(f"Deadline in: {int(seconds_to_deadline)}s")
    return "\n".join(lines)


async def send_detection_alert(
    session: AsyncSession,
    ntfy: NtfyClient,
    detection: Detection,
    *,
    market_title: str,
    phrase: str,
    transcript_snippet: str,
    yes_bid: int | None = None,
    yes_ask: int | None = None,
    seconds_to_deadline: float | None = None,
    clip_path: str | None = None,
    console_base_url: str = "",
) -> Alert:
    """Push an urgent detection alert and record it with latency.

    Sets ``detection.alert_sent_ts`` on success so the latency scoreboard can
    compute ``edge_seconds`` against the market reaction.
    """
    title = f"{market_title}: {phrase}"
    body = build_detection_body(transcript_snippet, yes_bid, yes_ask, seconds_to_deadline)
    click_url = (
        f"{console_base_url.rstrip('/')}/detections/{detection.id}" if console_base_url else None
    )

    sent_ok = False
    latency_ms: float | None = None
    if ntfy.configured:
        start = time.perf_counter()
        sent_ok = await ntfy.publish(
            title=title, body=body, priority="urgent", click_url=click_url,
            tags=["rotating_light"], attach_path=clip_path,
        )
        latency_ms = (time.perf_counter() - start) * 1000.0
        if sent_ok:
            detection.alert_sent_ts = _now()
    else:
        log.warning("alert_degraded_no_ntfy", detection_id=detection.id)

    alert = Alert(
        kind=AlertKind.DETECTION,
        detection_id=detection.id,
        priority="urgent",
        title=title,
        body=body,
        click_url=click_url,
        sent_ok=sent_ok,
        send_latency_ms=latency_ms,
    )
    session.add(alert)
    await session.flush()
    log.info("detection_alert", detection_id=detection.id, sent_ok=sent_ok)
    return alert


async def send_operational_alert(
    session: AsyncSession,
    ntfy: NtfyClient,
    kind: AlertKind,
    title: str,
    body: str,
    priority: str = "low",
) -> Alert:
    """Push a low-priority operational alert and record it with latency."""
    sent_ok = False
    latency_ms: float | None = None
    if ntfy.configured:
        start = time.perf_counter()
        sent_ok = await ntfy.publish(title=title, body=body, priority=priority, tags=["warning"])
        latency_ms = (time.perf_counter() - start) * 1000.0
    else:
        log.warning("operational_alert_degraded_no_ntfy", kind=kind.value)

    alert = Alert(
        kind=kind, priority=priority, title=title, body=body,
        sent_ok=sent_ok, send_latency_ms=latency_ms,
    )
    session.add(alert)
    await session.flush()
    log.info("operational_alert", kind=kind.value, sent_ok=sent_ok)
    return alert
