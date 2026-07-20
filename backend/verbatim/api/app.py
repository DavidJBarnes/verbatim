"""FastAPI application: console REST API, websocket fan-out, static hosting.

All data the console needs flows through here: the watchlist and its patterns,
detections (history + detail), streams and manual arming, and health
heartbeats. Live updates are pushed over a single ``/ws`` fan-out (see
:mod:`verbatim.api.hub`). If a built frontend exists it is served at ``/``.

The session dependency is overridable so tests bind the in-memory database.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.api.hub import hub
from verbatim.api.schemas import (
    AddPatternIn,
    ArmMarketIn,
    ArmStreamIn,
    DetectionOut,
    HeartbeatOut,
    MarketOut,
    PatternOut,
    SetPatternIn,
    StreamOut,
)
from verbatim.core.config import settings, missing_capabilities
from verbatim.core.db import get_session
from verbatim.core.logging import get_logger
from verbatim.core.models import (
    Detection,
    Market,
    MatchPattern,
    ServiceHeartbeat,
    Stream,
)
from verbatim.scheduler import calendar
from verbatim.watchlist import service as watchlist_service

log = get_logger("verbatim.api")

FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


def create_app() -> FastAPI:
    """Build and return the FastAPI application."""
    app = FastAPI(title="Verbatim Console", version="0.1.0")

    @app.get("/api/health")
    async def health() -> dict:
        """Report liveness and which capabilities are degraded."""
        return {"status": "ok", "degraded": missing_capabilities(settings)}

    @app.get("/api/markets", response_model=list[MarketOut])
    async def list_markets(session: AsyncSession = Depends(get_session)) -> list[Market]:
        """List all watchlist markets (newest first)."""
        rows = (
            await session.execute(select(Market).order_by(Market.created_at.desc()))
        ).scalars().all()
        return list(rows)

    @app.get("/api/markets/{market_id}/patterns", response_model=list[PatternOut])
    async def list_patterns(
        market_id: int, session: AsyncSession = Depends(get_session)
    ) -> list[MatchPattern]:
        """List a market's match-pattern variants."""
        rows = (
            await session.execute(
                select(MatchPattern).where(MatchPattern.market_id == market_id)
            )
        ).scalars().all()
        return list(rows)

    @app.post("/api/markets/{market_id}/patterns", response_model=list[PatternOut])
    async def add_pattern(
        market_id: int, body: AddPatternIn, session: AsyncSession = Depends(get_session)
    ) -> list[MatchPattern]:
        """Add manual variants for a phrase to a market."""
        try:
            created = await watchlist_service.add_manual_pattern(session, market_id, body.phrase)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return created

    @app.patch("/api/patterns/{pattern_id}", response_model=PatternOut)
    async def set_pattern(
        pattern_id: int, body: SetPatternIn, session: AsyncSession = Depends(get_session)
    ) -> MatchPattern:
        """Enable or disable a single pattern."""
        try:
            return await watchlist_service.set_pattern_active(session, pattern_id, body.active)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/markets/{market_id}/arm", response_model=MarketOut)
    async def arm_market(
        market_id: int, body: ArmMarketIn, session: AsyncSession = Depends(get_session)
    ) -> Market:
        """Arm or disarm a market for matching."""
        try:
            return await watchlist_service.set_market_armed(session, market_id, body.armed)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/detections", response_model=list[DetectionOut])
    async def list_detections(
        state: str | None = None,
        market_id: int | None = None,
        limit: int = 100,
        session: AsyncSession = Depends(get_session),
    ) -> list[Detection]:
        """List detections filtered by state/market, newest first."""
        stmt = select(Detection).order_by(Detection.utterance_ts.desc()).limit(limit)
        if state is not None:
            stmt = stmt.where(Detection.state == state)
        if market_id is not None:
            stmt = stmt.where(Detection.market_id == market_id)
        rows = (await session.execute(stmt)).scalars().all()
        return list(rows)

    @app.get("/api/detections/{detection_id}", response_model=DetectionOut)
    async def get_detection(
        detection_id: int, session: AsyncSession = Depends(get_session)
    ) -> Detection:
        """Fetch a single detection for the detail page."""
        det = await session.get(Detection, detection_id)
        if det is None:
            raise HTTPException(status_code=404, detail="detection not found")
        return det

    @app.get("/api/streams", response_model=list[StreamOut])
    async def list_streams(session: AsyncSession = Depends(get_session)) -> list[Stream]:
        """List all ingest streams and their status."""
        rows = (await session.execute(select(Stream))).scalars().all()
        return list(rows)

    @app.post("/api/streams/arm", response_model=StreamOut)
    async def arm_stream(
        body: ArmStreamIn, session: AsyncSession = Depends(get_session)
    ) -> Stream:
        """Arm a stream URL with an optional attached watchlist and end time."""
        return await calendar.arm_stream(
            session, body.url, market_ids=body.market_ids, armed_until=body.armed_until,
            expected_speaker=body.expected_speaker, label=body.label,
        )

    @app.post("/api/streams/{stream_id}/disarm", response_model=StreamOut)
    async def disarm_stream(
        stream_id: int, session: AsyncSession = Depends(get_session)
    ) -> Stream:
        """Disarm a stream."""
        try:
            return await calendar.disarm_stream(session, stream_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/heartbeats", response_model=list[HeartbeatOut])
    async def list_heartbeats(
        limit: int = 50, session: AsyncSession = Depends(get_session)
    ) -> list[ServiceHeartbeat]:
        """List the most recent health heartbeats."""
        rows = (
            await session.execute(
                select(ServiceHeartbeat).order_by(ServiceHeartbeat.ts.desc()).limit(limit)
            )
        ).scalars().all()
        return list(rows)

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        """Register a console websocket and keep it open for fan-out."""
        await ws.accept()
        await hub.connect(ws)
        try:
            while True:
                await ws.receive_text()  # client keepalives / ignored input
        except WebSocketDisconnect:
            await hub.disconnect(ws)

    clips_dir = Path(settings.clips_dir)
    if clips_dir.is_dir():  # pragma: no cover - only when clips exist on disk
        app.mount("/clips", StaticFiles(directory=str(clips_dir)), name="clips")

    if FRONTEND_DIST.is_dir():  # pragma: no cover - only when a build is present
        app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")

    return app


app = create_app()
