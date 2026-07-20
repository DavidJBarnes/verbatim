"""Kalshi orderbook websocket logger.

Consumes ``orderbook_snapshot`` / ``orderbook_delta`` messages for armed markets,
maintains an in-memory :class:`OrderBook` per ticker, and persists every delta
plus a full snapshot on (re)subscribe and every ``orderbook_snapshot_seconds``.
On a confirmed detection the involved tickers are flagged for high-resolution
retention so their deltas survive pruning.

The class exposes ``handle`` (the websocket ``on_message`` callback) so it can be
wired straight into :class:`~verbatim.core.kalshi.KalshiWebSocket`, and is tested
by feeding message dicts directly — no live socket required.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.core.models import OrderbookDelta, OrderbookSnapshot
from verbatim.marketdata.book import OrderBook

log = get_logger("verbatim.marketdata.logger")


class OrderbookLogger:
    """Persists Kalshi orderbook messages and keeps live books per ticker."""

    def __init__(self, sessionmaker: async_sessionmaker) -> None:
        """Store the async session factory and init per-ticker state."""
        self._sessionmaker = sessionmaker
        self.books: dict[str, OrderBook] = {}
        self._last_snapshot: dict[str, datetime] = {}
        self._high_res: set[str] = set()

    def _now(self) -> datetime:
        """Return the current UTC time (indirection point for tests)."""
        return datetime.now(tz=timezone.utc)

    def book_for(self, ticker: str) -> OrderBook:
        """Return (creating if needed) the live book for a ticker."""
        if ticker not in self.books:
            self.books[ticker] = OrderBook()
        return self.books[ticker]

    async def handle(self, message: dict[str, Any]) -> None:
        """Dispatch one websocket message to snapshot/delta handling."""
        mtype = message.get("type")
        body = message.get("msg", {})
        if mtype == "orderbook_snapshot":
            await self._on_snapshot(body)
        elif mtype == "orderbook_delta":
            await self._on_delta(body)

    async def _on_snapshot(self, body: dict[str, Any]) -> None:
        """Apply and persist a full snapshot, resetting the book."""
        ticker = body["market_ticker"]
        book = self.book_for(ticker)
        book.apply_snapshot(body.get("yes", []), body.get("no", []))
        await self._persist_snapshot(ticker, reason="subscribe")

    async def _on_delta(self, body: dict[str, Any]) -> None:
        """Apply a delta, persist it, and snapshot on the periodic interval."""
        ticker = body["market_ticker"]
        side = body["side"]
        price = int(body["price"])
        delta = int(body["delta"])
        now = self._now()
        self.book_for(ticker).apply_delta(side, price, delta)
        async with self._sessionmaker() as session:
            session.add(
                OrderbookDelta(
                    ticker=ticker, ts=now, side=side, price=price, delta=delta,
                    high_res_retain=ticker in self._high_res,
                )
            )
            await session.commit()
        last = self._last_snapshot.get(ticker)
        if last is None or (now - last).total_seconds() >= settings.orderbook_snapshot_seconds:
            await self._persist_snapshot(ticker, reason="interval")

    async def _persist_snapshot(self, ticker: str, reason: str) -> None:
        """Persist the current book as a snapshot row."""
        now = self._now()
        yes, no = self.book_for(ticker).snapshot_levels()
        async with self._sessionmaker() as session:
            session.add(
                OrderbookSnapshot(ticker=ticker, ts=now, yes=yes, no=no, reason=reason)
            )
            await session.commit()
        self._last_snapshot[ticker] = now

    async def mark_high_res(self, tickers: list[str]) -> int:
        """Flag tickers for high-res retention and back-flag their recent deltas.

        Returns the number of existing delta rows updated.
        """
        self._high_res.update(tickers)
        if not tickers:
            return 0
        async with self._sessionmaker() as session:
            result = await session.execute(
                update(OrderbookDelta)
                .where(OrderbookDelta.ticker.in_(tickers))
                .values(high_res_retain=True)
            )
            await session.commit()
            return result.rowcount or 0

    async def subscribed_tickers(self) -> list[str]:
        """Return tickers with any persisted snapshot (diagnostic helper)."""
        async with self._sessionmaker() as session:
            rows = (
                await session.execute(select(OrderbookSnapshot.ticker).distinct())
            ).scalars().all()
        return list(rows)
