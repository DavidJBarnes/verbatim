"""Shared pytest fixtures.

The whole suite runs against an in-memory SQLite database with SQLAlchemy async
support, so tests need neither Postgres nor a GPU. External services (Kalshi,
Anthropic, ntfy, streams, model inference) are mocked in the individual tests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from verbatim.core import models  # noqa: F401  (register models on metadata)
from verbatim.core.db import Base


@pytest_asyncio.fixture
async def engine():
    """Provide a fresh in-memory async SQLite engine with all tables created."""
    eng = create_async_engine("sqlite+aiosqlite://", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def sessionmaker(engine) -> async_sessionmaker[AsyncSession]:
    """Provide an async session factory bound to the test engine."""
    return async_sessionmaker(bind=engine, expire_on_commit=False, class_=AsyncSession)


@pytest_asyncio.fixture
async def session(sessionmaker) -> AsyncIterator[AsyncSession]:
    """Provide a single async session for a test, rolled back on teardown."""
    async with sessionmaker() as s:
        yield s


@pytest.fixture
def rsa_key():
    """Generate a deterministic-size RSA-2048 key for signing tests."""
    from cryptography.hazmat.primitives.asymmetric import rsa

    return rsa.generate_private_key(public_exponent=65537, key_size=2048)
