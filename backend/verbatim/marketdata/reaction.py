"""Post-event scoreboard: compute market reaction time and ``edge_seconds``.

For a confirmed detection we ask: after the phrase was uttered, when did the
market first move materially, and did Verbatim's alert beat it? Concretely:

* Baseline = mean yes-mid over the ``baseline_seconds`` *before* the utterance.
* ``market_reaction_ts`` = the first mid observation after the utterance whose
  price differs from the baseline by at least ``move_cents``.
* ``edge_seconds`` = ``market_reaction_ts - alert_sent_ts`` (positive ⇒ the
  alert fired before the market reacted — Verbatim won).

The core computation is a pure function over a ``(timestamp, mid)`` series so it
is exhaustively testable; the DB wrapper builds the series by replaying stored
snapshots and deltas.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.core.models import Detection, OrderbookDelta, OrderbookSnapshot
from verbatim.marketdata.book import OrderBook

log = get_logger("verbatim.marketdata.reaction")

MidSeries = list[tuple[datetime, float]]


def _aware(ts: datetime) -> datetime:
    """Coerce a possibly-naive DB timestamp to timezone-aware UTC.

    Postgres ``timestamptz`` round-trips as aware; SQLite (used in tests) drops
    the zone, so we re-attach UTC to keep comparisons total.
    """
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


@dataclass
class ReactionResult:
    """Outcome of a reaction computation.

    Attributes:
        baseline_mid: Mean mid over the pre-utterance window (None if no data).
        reaction_ts: First qualifying post-utterance move (None if none).
        edge_seconds: reaction_ts − alert_sent_ts (None if not computable).
    """

    baseline_mid: float | None
    reaction_ts: datetime | None
    edge_seconds: float | None


def compute_reaction(
    series: MidSeries,
    utterance_ts: datetime,
    alert_sent_ts: datetime | None,
    move_cents: float,
    baseline_seconds: int,
) -> ReactionResult:
    """Compute the market reaction and edge from a mid-price series.

    Args:
        series: ``(ts, mid)`` observations in ascending time order.
        utterance_ts: When the phrase was spoken.
        alert_sent_ts: When Verbatim's alert was sent (may be None).
        move_cents: Minimum absolute mid move from baseline counted as a reaction.
        baseline_seconds: Pre-utterance window used for the baseline mean.
    """
    baseline_lo = utterance_ts - timedelta(seconds=baseline_seconds)
    pre = [mid for ts, mid in series if baseline_lo <= ts <= utterance_ts]
    if not pre:
        return ReactionResult(baseline_mid=None, reaction_ts=None, edge_seconds=None)
    baseline = sum(pre) / len(pre)

    reaction_ts: datetime | None = None
    for ts, mid in series:
        if ts > utterance_ts and abs(mid - baseline) >= move_cents:
            reaction_ts = ts
            break

    edge = None
    if reaction_ts is not None and alert_sent_ts is not None:
        edge = (reaction_ts - alert_sent_ts).total_seconds()
    return ReactionResult(baseline_mid=baseline, reaction_ts=reaction_ts, edge_seconds=edge)


async def build_mid_series(session: AsyncSession, ticker: str, lo: datetime, hi: datetime) -> MidSeries:
    """Replay stored snapshots+deltas for ``ticker`` into a mid-price series.

    Seeds the book from the last snapshot at/before ``lo`` (if any), then applies
    every snapshot/delta in ``[lo, hi]`` in time order, sampling the mid after
    each event that changes it.
    """
    book = OrderBook()
    series: MidSeries = []

    seed = (
        await session.execute(
            select(OrderbookSnapshot)
            .where(OrderbookSnapshot.ticker == ticker, OrderbookSnapshot.ts <= lo)
            .order_by(OrderbookSnapshot.ts.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if seed is not None:
        book.apply_snapshot(seed.yes or [], seed.no or [])

    snaps = (
        await session.execute(
            select(OrderbookSnapshot).where(
                OrderbookSnapshot.ticker == ticker,
                OrderbookSnapshot.ts >= lo,
                OrderbookSnapshot.ts <= hi,
            )
        )
    ).scalars().all()
    deltas = (
        await session.execute(
            select(OrderbookDelta).where(
                OrderbookDelta.ticker == ticker,
                OrderbookDelta.ts >= lo,
                OrderbookDelta.ts <= hi,
            )
        )
    ).scalars().all()

    events: list[tuple[datetime, str, object]] = []
    events += [(_aware(s.ts), "snap", s) for s in snaps]
    events += [(_aware(d.ts), "delta", d) for d in deltas]
    events.sort(key=lambda e: e[0])

    for ts, kind, obj in events:
        if kind == "snap":
            book.apply_snapshot(obj.yes or [], obj.no or [])
        else:
            book.apply_delta(obj.side, obj.price, obj.delta)
        mid = book.mid()
        if mid is not None:
            series.append((ts, mid))
    return series


async def compute_and_store_reaction(session: AsyncSession, detection: Detection) -> ReactionResult:
    """Compute reaction/edge for a detection's market and persist onto the row.

    Uses a window of ``[utterance - baseline, utterance + detection_retention]``
    to bound the replay.
    """
    from verbatim.core.models import Market

    lo = detection.utterance_ts - timedelta(seconds=settings.reaction_baseline_seconds)
    hi = detection.utterance_ts + timedelta(minutes=settings.detection_retention_minutes)
    market = await session.get(Market, detection.market_id)
    ticker = market.ticker if market else ""
    series = await build_mid_series(session, ticker, lo, hi)
    result = compute_reaction(
        series,
        detection.utterance_ts,
        detection.alert_sent_ts,
        settings.reaction_move_cents,
        settings.reaction_baseline_seconds,
    )
    detection.market_reaction_ts = result.reaction_ts
    detection.edge_seconds = result.edge_seconds
    await session.flush()
    log.info(
        "reaction_computed",
        detection_id=detection.id,
        edge_seconds=result.edge_seconds,
    )
    return result
