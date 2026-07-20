"""Pydantic response/request models for the console API.

These are read models over the ORM (``from_attributes=True``) plus a couple of
request bodies for manual operations (arming a stream, adding a pattern).
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class PatternOut(BaseModel):
    """A match-pattern variant as shown in the console."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    phrase: str
    variant: str
    variant_kind: str
    version: int
    active: bool
    manual: bool


class MarketOut(BaseModel):
    """A watchlist market with parse status and armed flag."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    ticker: str
    title: str
    raw_rules: str
    parse_status: str
    speaker: str | None
    deadline_utc: datetime | None
    armed: bool


class StreamOut(BaseModel):
    """An ingest stream's current state."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    label: str | None
    status: str
    expected_speaker: str | None
    armed_until: datetime | None
    restart_count: int


class DetectionOut(BaseModel):
    """A detection row with scores, latency, speaker, and edge_seconds."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    market_id: int
    state: str
    utterance_ts: datetime
    stage1_transcript: str
    stage2_transcript: str | None
    matched_span: str | None
    stage1_score: float
    stage2_score: float | None
    speaker_label: str | None
    speaker_is_expected: bool | None
    clip_path: str | None
    chunk_capture_ts: datetime | None
    stage1_done_ts: datetime | None
    candidate_ts: datetime | None
    stage2_done_ts: datetime | None
    alert_sent_ts: datetime | None
    market_reaction_ts: datetime | None
    edge_seconds: float | None


class HeartbeatOut(BaseModel):
    """A service/stream heartbeat sample."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    service: str
    stream_id: int | None
    ts: datetime
    audio_level: float | None
    chunk_rate: float | None
    restart_count: int | None


class ArmStreamIn(BaseModel):
    """Request body for the manual arm form."""

    url: str
    market_ids: list[int] = []
    armed_until: datetime | None = None
    expected_speaker: str | None = None
    label: str | None = None


class AddPatternIn(BaseModel):
    """Request body for adding a manual pattern to a market."""

    phrase: str


class ArmMarketIn(BaseModel):
    """Request body for arming/disarming a market."""

    armed: bool


class SetPatternIn(BaseModel):
    """Request body for enabling/disabling a pattern."""

    active: bool
