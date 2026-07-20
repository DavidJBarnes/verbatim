"""Tests for the DB layer and model persistence."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from verbatim.core import db as dbmod
from verbatim.core.models import Market, ParseStatus, Stream, StreamStatus


@pytest.mark.asyncio
async def test_persist_and_query_market(session):
    """A market round-trips through the session with its enum status."""
    m = Market(
        ticker="PREZ-SAY-TARIFF",
        title="Will the President say 'tariff'?",
        raw_rules="Resolves yes if ...",
        parse_status=ParseStatus.PENDING,
    )
    session.add(m)
    await session.commit()

    got = (await session.execute(select(Market).where(Market.ticker == "PREZ-SAY-TARIFF"))).scalar_one()
    assert got.parse_status is ParseStatus.PENDING
    assert got.armed is False
    assert got.created_at is not None


@pytest.mark.asyncio
async def test_stream_defaults(session):
    """Stream status defaults to IDLE and restart_count to 0."""
    s = Stream(url="https://youtu.be/live")
    session.add(s)
    await session.commit()
    assert s.status is StreamStatus.IDLE
    assert s.restart_count == 0


@pytest.mark.asyncio
async def test_session_scope_commits(monkeypatch, sessionmaker):
    """session_scope commits on clean exit and rolls back on error."""
    monkeypatch.setattr(dbmod, "_sessionmaker", sessionmaker)
    async with dbmod.session_scope() as s:
        s.add(Stream(url="u1"))
    async with dbmod.session_scope() as s:
        count = (await s.execute(select(Stream))).scalars().all()
    assert len(count) == 1


@pytest.mark.asyncio
async def test_session_scope_rolls_back(monkeypatch, sessionmaker):
    """An exception in the scope rolls back and re-raises."""
    monkeypatch.setattr(dbmod, "_sessionmaker", sessionmaker)
    with pytest.raises(ValueError):
        async with dbmod.session_scope() as s:
            s.add(Stream(url="u2"))
            raise ValueError("nope")
    async with dbmod.session_scope() as s:
        rows = (await s.execute(select(Stream))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_get_session_dependency(monkeypatch, sessionmaker):
    """The FastAPI dependency yields a working session."""
    monkeypatch.setattr(dbmod, "_sessionmaker", sessionmaker)
    agen = dbmod.get_session()
    s = await agen.__anext__()
    s.add(Stream(url="dep"))
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()


def test_get_engine_and_sessionmaker_singletons(monkeypatch):
    """Engine and sessionmaker are cached singletons."""
    dbmod._engine = None
    dbmod._sessionmaker = None
    monkeypatch.setattr(dbmod.settings, "database_url", "sqlite+aiosqlite://")
    e1 = dbmod.get_engine()
    e2 = dbmod.get_engine()
    assert e1 is e2
    sm1 = dbmod.get_sessionmaker()
    assert dbmod.get_sessionmaker() is sm1


@pytest.mark.asyncio
async def test_dispose_engine_resets(monkeypatch):
    """dispose_engine disposes and clears module state."""
    dbmod._engine = None
    dbmod._sessionmaker = None
    monkeypatch.setattr(dbmod.settings, "database_url", "sqlite+aiosqlite://")
    dbmod.get_sessionmaker()
    await dbmod.dispose_engine()
    assert dbmod._engine is None
    assert dbmod._sessionmaker is None
