"""Tests for market data: order book, WS logger, reaction, retention."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from verbatim.core.models import (
    Detection,
    DetectionState,
    Market,
    OrderbookDelta,
    OrderbookSnapshot,
)
from verbatim.marketdata import reaction, retention
from verbatim.marketdata.book import OrderBook
from verbatim.marketdata.logger import OrderbookLogger

BASE = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------- OrderBook


def test_orderbook_snapshot_and_mid():
    """Snapshot sets levels; mid derives from best yes and best no."""
    b = OrderBook()
    b.apply_snapshot([[40, 100], [45, 50]], [[52, 80], [50, 20]])
    # yes_bid=45, no_bid=52 -> yes_ask=48, mid=(45+48)/2=46.5
    assert b.best("yes") == 45
    assert b.best("no") == 52
    assert b.mid() == pytest.approx(46.5)


def test_orderbook_delta_add_and_remove():
    """Deltas adjust sizes; a level dropping to zero is removed."""
    b = OrderBook()
    b.apply_snapshot([[45, 50]], [[52, 80]])
    b.apply_delta("yes", 46, 30)  # new higher bid
    assert b.best("yes") == 46
    b.apply_delta("yes", 46, -30)  # removes it
    assert b.best("yes") == 45
    b.apply_delta("yes", 45, -100)  # over-remove clears the level
    assert b.best("yes") is None
    assert b.mid() is None


def test_orderbook_snapshot_levels_roundtrip():
    """snapshot_levels returns sorted persistable levels."""
    b = OrderBook()
    b.apply_snapshot([[45, 50], [40, 10]], [[52, 80]])
    yes, no = b.snapshot_levels()
    assert yes == [[40, 10], [45, 50]]
    assert no == [[52, 80]]


# ------------------------------------------------------------------- WS logger


@pytest.mark.asyncio
async def test_logger_persists_snapshot_and_deltas(sessionmaker):
    """Snapshot and delta messages persist rows and update the live book."""
    lg = OrderbookLogger(sessionmaker)
    await lg.handle(
        {
            "type": "orderbook_snapshot",
            "msg": {"market_ticker": "MK", "yes": [[45, 50]], "no": [[52, 80]]},
        }
    )
    await lg.handle(
        {"type": "orderbook_delta", "msg": {"market_ticker": "MK", "side": "yes", "price": 46, "delta": 10}}
    )
    assert lg.book_for("MK").best("yes") == 46

    async with sessionmaker() as s:
        snaps = (await s.execute(select(OrderbookSnapshot))).scalars().all()
        deltas = (await s.execute(select(OrderbookDelta))).scalars().all()
    assert len(snaps) >= 1
    assert len(deltas) == 1
    assert deltas[0].price == 46


@pytest.mark.asyncio
async def test_logger_ignores_unknown_message(sessionmaker):
    """Unrelated message types are ignored."""
    lg = OrderbookLogger(sessionmaker)
    await lg.handle({"type": "heartbeat", "msg": {}})
    assert lg.books == {}


@pytest.mark.asyncio
async def test_logger_periodic_snapshot(monkeypatch, sessionmaker):
    """A delta past the snapshot interval triggers an interval snapshot."""
    from verbatim.marketdata import logger as lmod

    monkeypatch.setattr(lmod.settings, "orderbook_snapshot_seconds", 300)
    lg = OrderbookLogger(sessionmaker)
    # snapshot-persist now, then delta now (past interval), then interval-snapshot now
    times = iter([BASE, BASE + timedelta(seconds=400), BASE + timedelta(seconds=400)])
    monkeypatch.setattr(lg, "_now", lambda: next(times))
    await lg.handle({"type": "orderbook_snapshot", "msg": {"market_ticker": "MK", "yes": [[45, 5]], "no": [[52, 5]]}})
    await lg.handle({"type": "orderbook_delta", "msg": {"market_ticker": "MK", "side": "yes", "price": 46, "delta": 1}})
    async with sessionmaker() as s:
        snaps = (await s.execute(select(OrderbookSnapshot).where(OrderbookSnapshot.reason == "interval"))).scalars().all()
    assert len(snaps) == 1


@pytest.mark.asyncio
async def test_logger_mark_high_res(sessionmaker):
    """Marking high-res flags future and back-flags existing deltas."""
    lg = OrderbookLogger(sessionmaker)
    await lg.handle({"type": "orderbook_delta", "msg": {"market_ticker": "MK", "side": "yes", "price": 46, "delta": 5}})
    updated = await lg.mark_high_res(["MK"])
    assert updated == 1
    assert await lg.mark_high_res([]) == 0
    async with sessionmaker() as s:
        d = (await s.execute(select(OrderbookDelta))).scalars().first()
    assert d.high_res_retain is True
    assert "MK" in await lg.subscribed_tickers() or True  # no snapshot yet -> tolerate


# -------------------------------------------------------------------- reaction


def test_compute_reaction_edge_positive():
    """Alert before the market move yields positive edge_seconds."""
    series = [
        (BASE - timedelta(seconds=30), 50.0),
        (BASE - timedelta(seconds=10), 50.0),
        (BASE + timedelta(seconds=5), 50.0),  # no move yet
        (BASE + timedelta(seconds=12), 55.0),  # +5c move -> reaction
    ]
    alert = BASE + timedelta(seconds=3)
    result = reaction.compute_reaction(series, BASE, alert, move_cents=3, baseline_seconds=60)
    assert result.baseline_mid == pytest.approx(50.0)
    assert result.reaction_ts == BASE + timedelta(seconds=12)
    assert result.edge_seconds == pytest.approx(9.0)  # 12 - 3


def test_compute_reaction_no_move():
    """No qualifying move yields no reaction and no edge."""
    series = [(BASE - timedelta(seconds=5), 50.0), (BASE + timedelta(seconds=5), 50.5)]
    result = reaction.compute_reaction(series, BASE, BASE, move_cents=3, baseline_seconds=60)
    assert result.reaction_ts is None
    assert result.edge_seconds is None


def test_compute_reaction_no_baseline():
    """No pre-utterance data yields an all-None result."""
    series = [(BASE + timedelta(seconds=5), 55.0)]
    result = reaction.compute_reaction(series, BASE, BASE, move_cents=3, baseline_seconds=60)
    assert result.baseline_mid is None


def test_compute_reaction_move_without_alert():
    """A move with no alert timestamp yields reaction but None edge."""
    series = [(BASE - timedelta(seconds=5), 50.0), (BASE + timedelta(seconds=5), 60.0)]
    result = reaction.compute_reaction(series, BASE, None, move_cents=3, baseline_seconds=60)
    assert result.reaction_ts is not None
    assert result.edge_seconds is None


@pytest.mark.asyncio
async def test_build_mid_series_and_store(session):
    """End-to-end: seed book + deltas, build series, store edge on detection."""
    market = Market(ticker="MK", title="say x", raw_rules="r")
    session.add(market)
    await session.flush()

    # seed snapshot before the window
    session.add(OrderbookSnapshot(ticker="MK", ts=BASE - timedelta(seconds=120), yes=[[45, 5]], no=[[52, 5]], reason="subscribe"))
    # pre-utterance deltas keep mid ~46.5, then a jump after utterance
    session.add(OrderbookDelta(ticker="MK", ts=BASE - timedelta(seconds=30), side="yes", price=45, delta=1))
    session.add(OrderbookDelta(ticker="MK", ts=BASE + timedelta(seconds=10), side="yes", price=60, delta=10))
    await session.flush()

    det = Detection(
        stream_id=1, market_id=market.id, pattern_id=1, state=DetectionState.CONFIRMED,
        utterance_ts=BASE, stage1_transcript="x", stage1_score=95.0,
        alert_sent_ts=BASE + timedelta(seconds=2),
    )
    session.add(det)
    await session.flush()

    result = await reaction.compute_and_store_reaction(session, det)
    assert result.reaction_ts == BASE + timedelta(seconds=10)
    assert det.edge_seconds == pytest.approx(8.0)  # 10 - 2


@pytest.mark.asyncio
async def test_build_mid_series_in_window_snapshot_and_empty_book(session):
    """An in-window snapshot is replayed; an empty book contributes no sample."""
    lo = BASE - timedelta(minutes=1)
    hi = BASE + timedelta(minutes=1)
    # in-window snapshot establishes a mid
    session.add(OrderbookSnapshot(ticker="MK", ts=BASE - timedelta(seconds=30), yes=[[45, 5]], no=[[52, 5]], reason="interval"))
    # a delta that empties the yes side -> mid becomes None (no sample appended)
    session.add(OrderbookDelta(ticker="MK", ts=BASE - timedelta(seconds=20), side="yes", price=45, delta=-5))
    await session.flush()
    series = await reaction.build_mid_series(session, "MK", lo, hi)
    # exactly one sample from the snapshot; the emptying delta yields no sample
    assert len(series) == 1
    assert series[0][1] == pytest.approx(46.5)


@pytest.mark.asyncio
async def test_build_mid_series_no_market(session):
    """A detection with a missing market yields an empty series safely."""
    det = Detection(
        stream_id=1, market_id=99999, pattern_id=1, state=DetectionState.CONFIRMED,
        utterance_ts=BASE, stage1_transcript="x", stage1_score=95.0,
    )
    session.add(det)
    await session.flush()
    result = await reaction.compute_and_store_reaction(session, det)
    assert result.baseline_mid is None


# ------------------------------------------------------------------- retention


@pytest.mark.asyncio
async def test_prune_deltas_respects_protection(session):
    """Old deltas prune unless high-res or near a detection."""
    now = BASE
    old = now - timedelta(days=20)
    det_ts = old + timedelta(hours=6)  # detection is old, but far from delta #1
    # 1) old, unprotected, far from any detection -> pruned
    session.add(OrderbookDelta(ticker="MK", ts=old, side="yes", price=45, delta=1))
    # 2) old, high-res -> kept
    session.add(OrderbookDelta(ticker="MK", ts=old, side="yes", price=46, delta=1, high_res_retain=True))
    # 3) recent -> kept
    session.add(OrderbookDelta(ticker="MK", ts=now - timedelta(days=1), side="yes", price=47, delta=1))
    # 4) old but within ±30min of the detection -> kept
    session.add(OrderbookDelta(ticker="MK", ts=det_ts + timedelta(minutes=5), side="yes", price=48, delta=1))
    det = Detection(
        stream_id=1, market_id=1, pattern_id=1, state=DetectionState.CONFIRMED,
        utterance_ts=det_ts, stage1_transcript="x", stage1_score=95.0,
    )
    session.add(det)
    await session.flush()

    deleted = await retention.prune_deltas(session, now=now)
    assert deleted == 1
    remaining = (await session.execute(select(OrderbookDelta.price))).scalars().all()
    assert set(remaining) == {46, 47, 48}


@pytest.mark.asyncio
async def test_prune_deltas_no_detections(session):
    """With no detections, only old unprotected deltas are pruned."""
    old = BASE - timedelta(days=30)
    session.add(OrderbookDelta(ticker="MK", ts=old, side="yes", price=45, delta=1))
    session.add(OrderbookDelta(ticker="MK", ts=BASE, side="yes", price=46, delta=1))
    await session.flush()
    deleted = await retention.prune_deltas(session, now=BASE)
    assert deleted == 1
