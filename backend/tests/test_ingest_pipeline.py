"""Tests for the ingest pipeline loop (fake byte source, no binaries/GPU)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import numpy as np
import pytest

from verbatim.ingest.chunker import AudioChunk
from verbatim.ingest.pipeline import (
    Heartbeat,
    IngestPipeline,
    bytes_to_pcm,
    rms_level,
)


def test_bytes_to_pcm_drops_odd_trailing_byte():
    """An odd trailing byte (split sample) is dropped."""
    raw = np.array([1, 2, 3], dtype="<i2").tobytes() + b"\x01"
    pcm = bytes_to_pcm(raw)
    assert list(pcm) == [1, 2, 3]


def test_rms_level_bounds():
    """RMS level is 0 for silence and near 1 for full-scale."""
    assert rms_level(np.zeros(0, dtype=np.int16)) == 0.0
    assert rms_level(np.zeros(10, dtype=np.int16)) == 0.0
    assert rms_level(np.full(10, 32767, dtype=np.int16)) > 0.99


def _pcm_bytes(n: int, value: int = 2000) -> bytes:
    """Return ``n`` int16 samples of constant ``value`` as bytes."""
    return np.full(n, value, dtype="<i2").tobytes()


@pytest.mark.asyncio
async def test_pipeline_emits_chunks_and_heartbeats(monkeypatch):
    """One pass over a fake source produces chunks, fills the ring, heartbeats."""
    from verbatim.ingest import pipeline as pmod

    # shrink ring + chunk sizes for a fast test
    monkeypatch.setattr(pmod.settings, "ingest_sample_rate", 100)
    monkeypatch.setattr(pmod.settings, "ingest_ring_buffer_seconds", 5)
    monkeypatch.setattr(pmod.settings, "ingest_chunk_seconds", 1.0)
    monkeypatch.setattr(pmod.settings, "ingest_chunk_overlap_seconds", 0.25)

    async def source() -> AsyncIterator[bytes]:
        for _ in range(3):
            yield _pcm_bytes(100)  # 1s each at 100Hz

    chunks: list[AudioChunk] = []
    beats: list[Heartbeat] = []

    async def on_chunk(c):
        chunks.append(c)

    async def on_hb(h):
        beats.append(h)

    pipe = IngestPipeline(
        stream_id=1,
        source_factory=source,
        is_speech=lambda f: True,
        on_chunk=on_chunk,
        on_heartbeat=on_hb,
        heartbeat_seconds=0.0,  # heartbeat every iteration
    )
    await pipe.run(max_restarts=1)

    assert len(chunks) >= 2
    assert pipe.ring.total_written == 300
    assert beats  # heartbeats emitted
    assert beats[-1].audio_level > 0


@pytest.mark.asyncio
async def test_pipeline_restarts_on_error(monkeypatch):
    """A source that raises triggers a backed-off restart."""
    from verbatim.ingest import pipeline as pmod

    monkeypatch.setattr(pmod.settings, "ingest_sample_rate", 100)
    monkeypatch.setattr(pmod.settings, "ingest_ring_buffer_seconds", 2)
    calls = {"n": 0}

    async def flaky_source() -> AsyncIterator[bytes]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("pipe died")
        yield _pcm_bytes(50)

    sleeps: list[float] = []

    pipe = IngestPipeline(
        stream_id=2,
        source_factory=flaky_source,
        is_speech=lambda f: True,
        on_chunk=lambda c: _noop(),
    )

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(pipe, "_sleep", fake_sleep)
    await pipe.run(max_restarts=2)
    assert calls["n"] == 2
    assert pipe.restart_count >= 1
    assert sleeps  # backoff slept


async def _noop():
    """No-op chunk handler."""
    return None


@pytest.mark.asyncio
async def test_pipeline_skips_empty_reads_and_real_sleep(monkeypatch):
    """A single-byte read yields no samples (skipped); _sleep really sleeps."""
    from verbatim.ingest import pipeline as pmod

    monkeypatch.setattr(pmod.settings, "ingest_sample_rate", 100)
    monkeypatch.setattr(pmod.settings, "ingest_ring_buffer_seconds", 2)

    async def source() -> AsyncIterator[bytes]:
        yield b"\x01"  # odd single byte -> empty PCM, hits the continue path

    pipe = IngestPipeline(
        stream_id=9,
        source_factory=source,
        is_speech=lambda f: True,
        on_chunk=lambda c: _noop(),
    )
    await pipe.run(max_restarts=1)
    assert pipe.ring.total_written == 0
    # exercise the real (fast) sleep body for coverage
    await pipe._sleep(0)


@pytest.mark.asyncio
async def test_pipeline_stop_breaks_mid_stream(monkeypatch):
    """stop() during consumption halts without processing further bytes."""
    from verbatim.ingest import pipeline as pmod

    monkeypatch.setattr(pmod.settings, "ingest_sample_rate", 100)
    monkeypatch.setattr(pmod.settings, "ingest_ring_buffer_seconds", 2)

    pipe = None

    async def source() -> AsyncIterator[bytes]:
        yield _pcm_bytes(50)
        pipe.stop()  # request stop after first read
        yield _pcm_bytes(50)  # should be skipped

    seen = {"n": 0}

    async def on_chunk(c):
        seen["n"] += 1

    pipe = IngestPipeline(
        stream_id=3,
        source_factory=source,
        is_speech=lambda f: True,
        on_chunk=on_chunk,
    )
    await pipe.run(max_restarts=1)
    # only the first 50 samples were appended before stop took effect
    assert pipe.ring.total_written == 50
