"""Tests for the scheduler: schedule parsing, sync, and manual arming."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from verbatim.core.models import ListeningWindow, Market, Stream, StreamStatus
from verbatim.scheduler import calendar

SCHEDULE_HTML = """
<ul>
  <li class="schedule-item" data-speaker="President" data-end="2026-07-20T15:00:00Z"
      data-stream="https://youtu.be/live1">
    <time datetime="2026-07-20T14:00:00Z">2 PM</time> Remarks on the economy
  </li>
  <li class="event" data-end="not-a-valid-date">
    <time datetime="2026-07-20T18:00:00+00:00">6 PM</time> Press briefing
  </li>
  <li class="schedule-item">
    <time datetime="2026-07-20T22:00:00">10 PM naive</time> Evening remarks
  </li>
  <li>No time here, skipped</li>
  <li><time datetime="not-a-date">bad</time> should skip</li>
</ul>
"""


def test_parse_schedule_html():
    """Entries with parseable times become events; others are skipped."""
    events = calendar.parse_schedule_html(SCHEDULE_HTML)
    assert len(events) == 3
    first = events[0]
    assert first.start_utc == datetime(2026, 7, 20, 14, 0, tzinfo=timezone.utc)
    assert first.end_utc == datetime(2026, 7, 20, 15, 0, tzinfo=timezone.utc)
    assert first.speaker == "President"
    assert first.stream_hint == "https://youtu.be/live1"
    # second event has an invalid data-end -> default +1h
    assert events[1].end_utc == datetime(2026, 7, 20, 19, 0, tzinfo=timezone.utc)
    assert events[1].speaker == "President"
    # third event's time is naive -> coerced to UTC
    assert events[2].start_utc == datetime(2026, 7, 20, 22, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_sync_listening_windows_dedups(session):
    """Syncing twice does not duplicate windows."""
    events = calendar.parse_schedule_html(SCHEDULE_HTML)
    created1 = await calendar.sync_listening_windows(session, events)
    assert len(created1) == 3
    created2 = await calendar.sync_listening_windows(session, events)
    assert created2 == []
    rows = (await session.execute(select(ListeningWindow))).scalars().all()
    assert len(rows) == 3


@pytest.mark.asyncio
async def test_refresh_schedule_success(session):
    """A successful fetch parses and persists windows."""
    async def fetcher(url):
        return SCHEDULE_HTML

    windows = await calendar.refresh_schedule(session, fetcher)
    assert len(windows) == 3


@pytest.mark.asyncio
async def test_refresh_schedule_failure_alerts(session):
    """A fetch failure logs, alerts low-priority, and returns empty."""
    async def broken(url):
        raise RuntimeError("403 blocked")

    alerts: list[tuple[str, str]] = []

    async def alert(title, body):
        alerts.append((title, body))

    windows = await calendar.refresh_schedule(session, broken, alert)
    assert windows == []
    assert alerts and "Schedule scrape failed" in alerts[0][0]

    # failure with no alert hook still degrades gracefully
    windows2 = await calendar.refresh_schedule(session, broken, None)
    assert windows2 == []


@pytest.mark.asyncio
async def test_create_listening_window_manual(session):
    """Manual windows are marked source=manual."""
    w = await calendar.create_listening_window(
        session,
        datetime(2026, 7, 20, 20, 0, tzinfo=timezone.utc),
        datetime(2026, 7, 20, 21, 0, tzinfo=timezone.utc),
        speaker="VP",
    )
    assert w.source == "manual"
    assert w.expected_speaker == "VP"


@pytest.mark.asyncio
async def test_arm_stream_creates_and_arms_markets(session):
    """Arming a new URL creates a stream and arms attached markets."""
    m = Market(ticker="MK", title="say x", raw_rules="r")
    session.add(m)
    await session.flush()

    stream = await calendar.arm_stream(
        session, "https://youtu.be/live", market_ids=[m.id], label="Live 1"
    )
    assert stream.status is StreamStatus.ARMED
    assert stream.label == "Live 1"
    assert m.armed is True


@pytest.mark.asyncio
async def test_arm_stream_ignores_missing_market(session):
    """A non-existent market id in the watchlist is silently skipped."""
    stream = await calendar.arm_stream(session, "https://x/missing", market_ids=[424242])
    assert stream.status is StreamStatus.ARMED


@pytest.mark.asyncio
async def test_arm_stream_reuses_existing(session):
    """Arming the same URL twice reuses the stream row."""
    s1 = await calendar.arm_stream(session, "https://x/live")
    s2 = await calendar.arm_stream(session, "https://x/live")
    assert s1.id == s2.id
    rows = (await session.execute(select(Stream))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_disarm_stream_and_missing(session):
    """Disarming sets idle; a missing id raises."""
    s = await calendar.arm_stream(session, "https://x/dis")
    disarmed = await calendar.disarm_stream(session, s.id)
    assert disarmed.status is StreamStatus.IDLE
    with pytest.raises(ValueError):
        await calendar.disarm_stream(session, 987654)
