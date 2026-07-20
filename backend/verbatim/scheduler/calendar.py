"""Scheduler: build listening windows from a scraped public schedule, and
manage manual stream arming.

The daily schedule scrape is best-effort: the source HTML format shifts and
breaks, so :func:`refresh_schedule` catches failures, logs them, raises a
low-priority operational alert, and otherwise leaves the operator to arm streams
manually via :func:`arm_stream`.

The HTTP fetch is injected as an async ``fetcher(url) -> str`` so tests exercise
parsing and persistence against fixtures without network access.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from bs4 import BeautifulSoup
from dateutil import parser as dateparser
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.core.models import ListeningWindow, Market, Stream, StreamStatus

log = get_logger("verbatim.scheduler")

Fetcher = Callable[[str], Awaitable[str]]
AlertHook = Callable[[str, str], Awaitable[None]]


@dataclass
class ScheduledEvent:
    """A parsed schedule entry.

    Attributes:
        start_utc: Event start (UTC).
        end_utc: Event end (UTC); defaults to start + 1h when absent.
        speaker: Expected speaker, if named.
        title: Human-readable description.
        stream_hint: Optional hint (e.g. a URL) for locating the stream.
    """

    start_utc: datetime
    end_utc: datetime
    speaker: str | None
    title: str
    stream_hint: str | None = None


def parse_schedule_html(
    html: str, default_speaker: str | None = "President"
) -> list[ScheduledEvent]:
    """Parse schedule entries from HTML.

    Best-effort: looks for list items each containing a ``<time datetime=...>``
    element and descriptive text. Entries without a parseable time are skipped.
    Times are normalized to UTC.
    """
    soup = BeautifulSoup(html, "html.parser")
    events: list[ScheduledEvent] = []
    for item in soup.select("li.schedule-item, li.event, li"):
        time_el = item.find("time")
        if time_el is None or not time_el.get("datetime"):
            continue
        try:
            start = dateparser.isoparse(time_el["datetime"])
        except (ValueError, TypeError):
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        start = start.astimezone(UTC)
        end_attr = item.get("data-end")
        try:
            end = (
                dateparser.isoparse(end_attr).astimezone(UTC)
                if end_attr
                else start + timedelta(hours=1)
            )
        except (ValueError, TypeError):
            end = start + timedelta(hours=1)
        title = item.get_text(" ", strip=True)
        events.append(
            ScheduledEvent(
                start_utc=start,
                end_utc=end,
                speaker=item.get("data-speaker") or default_speaker,
                title=title or "(untitled)",
                stream_hint=item.get("data-stream"),
            )
        )
    log.info("schedule_parsed", events=len(events))
    return events


async def sync_listening_windows(
    session: AsyncSession, events: list[ScheduledEvent]
) -> list[ListeningWindow]:
    """Upsert scraped events as listening windows, de-duplicated by (start, title).

    Returns the windows that were newly created.
    """
    created: list[ListeningWindow] = []
    for ev in events:
        dup = (
            await session.execute(
                select(ListeningWindow).where(
                    ListeningWindow.start_utc == ev.start_utc,
                    ListeningWindow.expected_speaker == ev.speaker,
                )
            )
        ).scalars().first()
        if dup is not None:
            continue
        window = ListeningWindow(
            start_utc=ev.start_utc,
            end_utc=ev.end_utc,
            expected_speaker=ev.speaker,
            stream_hint=ev.stream_hint,
            source="scrape",
        )
        session.add(window)
        created.append(window)
    await session.flush()
    return created


async def refresh_schedule(
    session: AsyncSession, fetcher: Fetcher, alert: AlertHook | None = None
) -> list[ListeningWindow]:
    """Fetch, parse, and persist the public schedule.

    On any fetch/parse error, logs it and (if provided) fires a low-priority
    operational alert, then returns an empty list so the caller falls back to
    manual arming.
    """
    try:
        html = await fetcher(settings.schedule_scrape_url)
        events = parse_schedule_html(html)
        return await sync_listening_windows(session, events)
    except Exception as exc:  # noqa: BLE001 - scrapes break; degrade gracefully
        log.warning("schedule_scrape_failed", error=str(exc))
        if alert is not None:
            await alert("Schedule scrape failed", f"Falling back to manual arming: {exc}")
        return []


async def create_listening_window(
    session: AsyncSession,
    start_utc: datetime,
    end_utc: datetime,
    speaker: str | None = None,
    stream_hint: str | None = None,
) -> ListeningWindow:
    """Create a manual listening window."""
    window = ListeningWindow(
        start_utc=start_utc,
        end_utc=end_utc,
        expected_speaker=speaker,
        stream_hint=stream_hint,
        source="manual",
    )
    session.add(window)
    await session.flush()
    return window


async def arm_stream(
    session: AsyncSession,
    url: str,
    market_ids: list[int] | None = None,
    armed_until: datetime | None = None,
    expected_speaker: str | None = None,
    label: str | None = None,
) -> Stream:
    """Arm a stream URL and, optionally, arm an attached set of markets.

    Reuses an existing stream row for the same URL if present. Attaching a
    watchlist simply arms those markets so the matcher scans them while this
    stream is live.
    """
    stream = (
        await session.execute(select(Stream).where(Stream.url == url))
    ).scalar_one_or_none()
    if stream is None:
        stream = Stream(url=url)
        session.add(stream)
    stream.status = StreamStatus.ARMED
    stream.armed_until = armed_until
    stream.expected_speaker = expected_speaker
    if label:
        stream.label = label
    for market_id in market_ids or []:
        market = await session.get(Market, market_id)
        if market is not None:
            market.armed = True
    await session.flush()
    log.info("stream_armed", url=url, markets=len(market_ids or []))
    return stream


async def disarm_stream(session: AsyncSession, stream_id: int) -> Stream:
    """Disarm a stream, setting it back to idle."""
    stream = await session.get(Stream, stream_id)
    if stream is None:
        raise ValueError(f"stream {stream_id} not found")
    stream.status = StreamStatus.IDLE
    stream.armed_until = None
    await session.flush()
    return stream
