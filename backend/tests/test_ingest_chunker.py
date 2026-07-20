"""Tests for the VAD chunker."""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pytest

from verbatim.ingest.chunker import VadChunker


def always_speech(frame: np.ndarray) -> bool:
    """VAD stub: everything is speech."""
    return True


def energy_gate(frame: np.ndarray) -> bool:
    """VAD stub: speech if the frame has non-trivial energy."""
    return bool(np.abs(frame).mean() > 100)


BASE = datetime(2026, 7, 20, 12, 0, 0, tzinfo=timezone.utc)


def make_chunker(is_speech, chunk_s=1.0, overlap_s=0.25, sr=100):
    """Build a chunker with small sizes for fast, exact tests."""
    return VadChunker(sr, chunk_s, overlap_s, is_speech, BASE, frame_size=10)


def test_overlap_must_be_shorter_than_chunk():
    """An overlap >= chunk length is rejected."""
    with pytest.raises(ValueError):
        VadChunker(100, 1.0, 1.0, always_speech, BASE)


def test_emits_overlapping_chunks_with_timing():
    """Chunks advance by the hop and carry correct stream offsets."""
    ch = make_chunker(always_speech)  # chunk=100 samples, overlap=25, hop=75
    chunks = ch.push(np.ones(250, dtype=np.int16) * 1000)
    # positions: 0, 75, 150 -> three chunks fit within 250 with 100-wide window
    assert [round(c.stream_offset_s, 3) for c in chunks] == [0.0, 0.75, 1.5]
    assert all(c.duration_s == 1.0 for c in chunks)
    assert chunks[0].capture_wallclock_utc == BASE
    assert chunks[1].capture_wallclock_utc.timestamp() == BASE.timestamp() + 0.75


def test_silence_is_dropped():
    """Chunks with no voiced frame are not emitted, but time still advances."""
    ch = make_chunker(energy_gate)
    chunks = ch.push(np.zeros(250, dtype=np.int16))  # silent
    assert chunks == []


def test_partial_push_accumulates_across_calls():
    """Audio spanning two pushes still forms a chunk (boundary safety)."""
    ch = make_chunker(always_speech)
    first = ch.push(np.ones(60, dtype=np.int16) * 1000)  # < one chunk
    assert first == []
    second = ch.push(np.ones(60, dtype=np.int16) * 1000)  # now 120 >= 100
    assert len(second) == 1
    assert second[0].stream_offset_s == 0.0


def test_short_final_frame_speech_check():
    """A chunk shorter than a frame still gets a whole-chunk VAD check path."""
    # frame_size larger than chunk to force the < frame_size branch
    ch = VadChunker(100, 0.05, 0.0, always_speech, BASE, frame_size=100)
    chunks = ch.push(np.ones(5, dtype=np.int16) * 1000)  # chunk_samples=5 < frame 100
    assert len(chunks) == 1
