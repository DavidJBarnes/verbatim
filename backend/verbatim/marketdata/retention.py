"""Orderbook retention pruning.

Raw deltas are pruned after ``orderbook_prune_days`` — *except* those flagged for
high-resolution retention (set on confirmed detections) and those falling within
``detection_retention_minutes`` of any detection's utterance, which are kept
forever. Snapshots are always retained (they are sparse and cheap).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.core.models import Detection, OrderbookDelta

log = get_logger("verbatim.marketdata.retention")


async def prune_deltas(session: AsyncSession, now: datetime | None = None) -> int:
    """Delete old, non-protected orderbook deltas. Returns rows deleted.

    A delta is deleted when it is older than the prune horizon AND not flagged
    high-res AND not within the detection-retention window of any detection.
    """
    now = now or datetime.now(tz=timezone.utc)
    horizon = now - timedelta(days=settings.orderbook_prune_days)
    window = timedelta(minutes=settings.detection_retention_minutes)

    detections = (
        await session.execute(select(Detection.utterance_ts))
    ).scalars().all()

    # Build the "near a detection" predicate as an OR of per-detection windows.
    near_conditions = [
        and_(OrderbookDelta.ts >= ut - window, OrderbookDelta.ts <= ut + window)
        for ut in detections
    ]
    protected = OrderbookDelta.high_res_retain.is_(True)
    if near_conditions:
        protected = or_(protected, *near_conditions)

    stmt = delete(OrderbookDelta).where(
        and_(OrderbookDelta.ts < horizon, not_(protected))
    )
    result = await session.execute(stmt)
    await session.commit()
    deleted = result.rowcount or 0
    log.info("deltas_pruned", deleted=deleted, horizon=horizon.isoformat())
    return deleted
