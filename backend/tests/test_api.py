"""Tests for the FastAPI console API and the websocket fan-out hub."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from starlette.testclient import TestClient

from verbatim.api.app import create_app
from verbatim.api.hub import Hub
from verbatim.core.db import get_session
from verbatim.core.models import (
    Detection,
    DetectionState,
    Market,
    ParseStatus,
    ServiceHeartbeat,
)
from verbatim.watchlist import service as watchlist_service
from verbatim.watchlist.parser import AnthropicRulesParser, ParsedRules, ParseResult

BASE = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def client(sessionmaker):
    """A sync TestClient bound to the app with the test DB session injected."""
    app = create_app()

    async def override():
        async with sessionmaker() as s:
            yield s
            await s.commit()

    app.dependency_overrides[get_session] = override
    with TestClient(app) as tc:
        yield tc


class StubParser(AnthropicRulesParser):
    """Parser returning a fixed parse result."""

    def __init__(self, result):
        super().__init__(client=object())
        self._result = result

    def parse(self, rules_text):
        return self._result


def _run(coro):
    """Run an async coroutine to completion in a fresh event loop."""
    return asyncio.get_event_loop().run_until_complete(coro)


async def _seed_market(sessionmaker, ticker="MK", armed=False):
    """Seed a parsed market with patterns."""
    async with sessionmaker() as s:
        parser = StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["drill baby drill"])))
        m = await watchlist_service.ingest_market(
            s, parser, {"ticker": ticker, "title": "Will he say drill", "rules_primary": "rules"}
        )
        m.armed = armed
        await s.commit()
        return m.id


def test_health(client):
    """Health reports ok and lists degraded capabilities."""
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert isinstance(r.json()["degraded"], list)


def test_markets_and_patterns_flow(client, sessionmaker):
    """List markets, list/add patterns, toggle a pattern, arm the market."""
    market_id = _run(_seed_market(sessionmaker))

    r = client.get("/api/markets")
    assert r.status_code == 200
    assert any(m["id"] == market_id for m in r.json())

    r = client.get(f"/api/markets/{market_id}/patterns")
    patterns = r.json()
    assert patterns and any(p["variant"] == "drill baby drill" for p in patterns)

    r = client.post(f"/api/markets/{market_id}/patterns", json={"phrase": "tariff"})
    assert r.status_code == 200
    assert any(p["manual"] for p in r.json())

    pid = patterns[0]["id"]
    r = client.patch(f"/api/patterns/{pid}", json={"active": False})
    assert r.status_code == 200
    assert r.json()["active"] is False

    r = client.post(f"/api/markets/{market_id}/arm", json={"armed": True})
    assert r.status_code == 200
    assert r.json()["armed"] is True


def test_pattern_and_market_404s(client):
    """Missing pattern/market operations return 404."""
    assert client.post("/api/markets/999/patterns", json={"phrase": "x"}).status_code == 404
    assert client.patch("/api/patterns/999", json={"active": True}).status_code == 404
    assert client.post("/api/markets/999/arm", json={"armed": True}).status_code == 404


def test_detections_list_and_detail(client, sessionmaker):
    """Detections list filters by state/market; detail returns one or 404."""
    async def seed():
        async with sessionmaker() as s:
            s.add(Market(ticker="MK2", title="t", raw_rules="r"))
            det = Detection(
                stream_id=1, market_id=1, pattern_id=1, state=DetectionState.CONFIRMED,
                utterance_ts=BASE, stage1_transcript="drill baby drill", stage1_score=95.0,
                edge_seconds=8.0,
            )
            s.add(det)
            await s.commit()
            return det.id

    det_id = _run(seed())

    r = client.get("/api/detections", params={"state": "confirmed", "market_id": 1})
    assert r.status_code == 200
    assert r.json()[0]["edge_seconds"] == 8.0

    # unfiltered list (both optional filters None) still returns the row
    r = client.get("/api/detections")
    assert r.status_code == 200
    assert any(d["id"] == det_id for d in r.json())

    r = client.get(f"/api/detections/{det_id}")
    assert r.status_code == 200
    assert r.json()["stage1_transcript"] == "drill baby drill"

    assert client.get("/api/detections/99999").status_code == 404


def test_streams_arm_disarm(client):
    """Arm a stream via the manual form, list it, then disarm."""
    r = client.post("/api/streams/arm", json={"url": "https://youtu.be/live", "label": "L1"})
    assert r.status_code == 200
    stream_id = r.json()["id"]
    assert r.json()["status"] == "armed"

    r = client.get("/api/streams")
    assert any(s["id"] == stream_id for s in r.json())

    r = client.post(f"/api/streams/{stream_id}/disarm")
    assert r.json()["status"] == "idle"

    assert client.post("/api/streams/999/disarm").status_code == 404


def test_heartbeats(client, sessionmaker):
    """Heartbeats endpoint returns recent samples newest-first."""
    async def seed():
        async with sessionmaker() as s:
            s.add(ServiceHeartbeat(service="ingest", stream_id=None, ts=BASE, audio_level=0.5, chunk_rate=2.0))
            await s.commit()

    _run(seed())
    r = client.get("/api/heartbeats")
    assert r.status_code == 200
    assert r.json()[0]["service"] == "ingest"


def test_ws_endpoint_connect_and_disconnect(client):
    """The /ws endpoint accepts a socket, registers it, and cleans up on close."""
    from verbatim.api.hub import hub

    before = hub.client_count
    with client.websocket_connect("/ws") as ws:
        ws.send_text("hello")  # accepted and ignored by the server loop
    assert hub.client_count == before


# --------------------------------------------------------------------------- hub


class FakeWS:
    """A fake websocket recording sent messages; can be flagged to fail."""

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_json(self, data):
        if self.fail:
            raise RuntimeError("broken socket")
        self.sent.append(data)


@pytest.mark.asyncio
async def test_hub_broadcast_and_drop_dead():
    """Broadcast reaches healthy clients and drops failing ones."""
    h = Hub()
    good = FakeWS()
    bad = FakeWS(fail=True)
    await h.connect(good)
    await h.connect(bad)
    assert h.client_count == 2

    await h.broadcast("detection", {"id": 1})
    assert good.sent == [{"type": "detection", "data": {"id": 1}}]
    assert h.client_count == 1

    await h.disconnect(good)
    assert h.client_count == 0


@pytest.mark.asyncio
async def test_hub_broadcast_no_clients():
    """Broadcasting with no clients is a no-op."""
    h = Hub()
    await h.broadcast("noop", {})
    assert h.client_count == 0
