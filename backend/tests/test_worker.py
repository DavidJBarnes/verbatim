"""Targeted StreamWorker tests: hub broadcasts and the near-miss path."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from verbatim.alerts.ntfy import NtfyClient
from verbatim.api.hub import Hub
from verbatim.core.models import Market
from verbatim.ingest.chunker import AudioChunk
from verbatim.matcher.scanner import PatternRef
from verbatim.stt.engine import SpeakerSegment, STTEngine
from verbatim.stt.transcript import Word
from verbatim.worker import StreamWorker

BASE = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)


def _chunk() -> AudioChunk:
    """A small voiced chunk for direct process_chunk calls."""
    return AudioChunk(
        samples=np.zeros(1600, dtype=np.int16), stream_offset_s=0.0,
        duration_s=4.0, capture_wallclock_utc=BASE,
    )


def _engine(stage1_text: str) -> STTEngine:
    """Engine whose stage1 returns a given text and stage2 confirms the phrase."""
    def s1(samples, beam):
        return [Word(t, i * 0.5, i * 0.5 + 0.4) for i, t in enumerate(stage1_text.split())]

    def s2(samples, beam):
        return [Word(t, i * 0.5, i * 0.5 + 0.4) for i, t in enumerate("drill baby drill".split())]

    def dia(samples):
        return [SpeakerSegment("SPEAKER_00", 0.0, 30.0)]

    return STTEngine(stage1_transcribe=s1, stage2_transcribe=s2, diarize=dia)


class OkNtfy(NtfyClient):
    """Configured ntfy stub recording publishes."""

    def __init__(self):
        super().__init__(base_url="http://n", topic="t")
        self.published = []

    async def publish(self, **kwargs):
        self.published.append(kwargs)
        return True


def _worker(sessionmaker, engine, hub=None, ntfy=None):
    """Construct a StreamWorker with a no-op source (process_chunk tested directly)."""
    async def source():
        if False:
            yield b""

    return StreamWorker(
        stream_id=1, engine=engine, ntfy=ntfy or OkNtfy(), sessionmaker=sessionmaker,
        source_factory=source,
        patterns=[PatternRef(1, 1, "drill baby drill", "drill baby drill")],
        market_titles={1: "Will he say drill"}, hub=hub,
    )


@pytest.mark.asyncio
async def test_worker_confirm_broadcasts_via_hub(sessionmaker):
    """A candidate confirms, alerts, and broadcasts transcript + detection."""
    async with sessionmaker() as s:
        s.add(Market(ticker="MK", title="Will he say drill", raw_rules="r"))
        await s.commit()

    events: list[tuple[str, dict]] = []

    class RecordingHub(Hub):
        async def broadcast(self, event_type, payload):
            events.append((event_type, payload))

    worker = _worker(sessionmaker, _engine("drill baby drill"), hub=RecordingHub())
    await worker.process_chunk(_chunk())

    types = [e[0] for e in events]
    assert "transcript" in types
    assert "detection" in types
    assert worker.detections  # a detection was recorded
    assert worker.ntfy.published[0]["priority"] == "urgent"


@pytest.mark.asyncio
async def test_worker_near_miss_broadcast(sessionmaker, monkeypatch):
    """A partial match below the candidate threshold pulses a near-miss."""
    from verbatim import worker as wmod

    monkeypatch.setattr(wmod.settings, "match_candidate_threshold", 99.5)
    monkeypatch.setattr(wmod.settings, "match_near_miss_threshold", 50.0)

    events: list[tuple[str, dict]] = []

    class RecordingHub(Hub):
        async def broadcast(self, event_type, payload):
            events.append((event_type, payload))

    # stage1 text has typos (not a substring) -> near-miss, below candidate
    worker = _worker(sessionmaker, _engine("drell babby drell"), hub=RecordingHub())
    await worker.process_chunk(_chunk())

    near = [e for e in events if e[0] == "near_miss"]
    assert near and near[0][1]["market_id"] == 1
    assert not worker.detections  # no confirmation


@pytest.mark.asyncio
async def test_worker_no_hit_no_detection(sessionmaker):
    """Unrelated speech yields neither near-miss nor detection."""
    worker = _worker(sessionmaker, _engine("the weather today is pleasant"))
    await worker.process_chunk(_chunk())
    assert worker.detections == []
