"""Tests for the STT pipeline: VRAM budget, transcript window, engine, latency."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from verbatim.ingest.chunker import AudioChunk
from verbatim.stt.engine import STTEngine, SpeakerSegment
from verbatim.stt.latency import LatencyTrace
from verbatim.stt.transcript import RollingTranscript, Word
from verbatim.stt.vram import (
    ModelVram,
    VramBudgetError,
    assert_device_fits,
    assert_models_fit,
)

BASE = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------- VRAM budget


def test_assert_device_fits_ok():
    """Sufficient free VRAM returns the probe reading."""
    free, total = assert_device_fits(5.0, probe=lambda: (6.0, 8.0))
    assert (free, total) == (6.0, 8.0)


def test_assert_device_fits_insufficient():
    """Insufficient free VRAM fails loudly."""
    with pytest.raises(VramBudgetError, match="Insufficient VRAM"):
        assert_device_fits(7.0, probe=lambda: (4.0, 8.0))


def test_assert_models_fit_ok():
    """Total under the ceiling returns the sum."""
    total = assert_models_fit(
        [ModelVram("s1", 2.0), ModelVram("s2", 3.0), ModelVram("dia", 0.8)], ceiling_gb=7.2
    )
    assert total == pytest.approx(5.8)


def test_assert_models_fit_over_ceiling():
    """Total over the ceiling hard-fails."""
    with pytest.raises(VramBudgetError, match="exceeds the configured ceiling"):
        assert_models_fit([ModelVram("s1", 5.0), ModelVram("s2", 3.0)], ceiling_gb=7.2)


# --------------------------------------------------------------- RollingTranscript


def test_rolling_transcript_accumulates_and_evicts():
    """Words accumulate; those older than the window are evicted."""
    rt = RollingTranscript(window_seconds=5.0)
    rt.add_words([Word("hello", 0.0, 0.5), Word("world", 0.6, 1.0)])
    assert rt.text == "hello world"
    # a much later word evicts the earlier ones
    rt.add_words([Word("later", 10.0, 10.5)])
    assert rt.text == "later"


def test_rolling_transcript_dedups_overlap():
    """Overlapping re-emission of the same word is not duplicated."""
    rt = RollingTranscript(window_seconds=60.0)
    rt.add_words([Word("drill", 1.0, 1.4)])
    rt.add_words([Word("drill", 1.05, 1.45), Word("baby", 1.5, 1.9)])
    assert rt.text == "drill baby"


def test_rolling_transcript_words_in_span():
    """words_in_span returns words overlapping a time range."""
    rt = RollingTranscript(window_seconds=60.0)
    rt.add_words([Word("a", 0.0, 1.0), Word("b", 2.0, 3.0), Word("c", 5.0, 6.0)])
    span = rt.words_in_span(2.5, 5.5)
    assert [w.text for w in span] == ["b", "c"]


def test_rolling_transcript_evict_noop_when_empty():
    """Evicting an empty transcript is a no-op."""
    rt = RollingTranscript(window_seconds=5.0)
    rt._evict()
    assert rt.words == []


# ----------------------------------------------------------------------- engine


def fake_words(text: str, base=0.0) -> list[Word]:
    """Turn a phrase into evenly spaced words for a fake transcriber."""
    out = []
    t = base
    for tok in text.split():
        out.append(Word(tok, t, t + 0.4))
        t += 0.5
    return out


def make_engine(stage1_text="drill baby drill", stage2_text="drill baby drill",
                segments=None, verifier=None):
    """Build an STTEngine backed by fake transcribers/diarizer."""
    def s1(samples, beam):
        return fake_words(stage1_text)

    def s2(samples, beam):
        return fake_words(stage2_text)

    def dia(samples):
        return segments if segments is not None else [SpeakerSegment("SPEAKER_00", 0.0, 20.0)]

    kwargs = {}
    if verifier is not None:
        kwargs["verify_speaker"] = verifier
    return STTEngine(stage1_transcribe=s1, stage2_transcribe=s2, diarize=dia, **kwargs)


def test_stage1_offsets_words_and_updates_transcript():
    """Stage 1 offsets words by chunk position and updates the rolling window."""
    engine = make_engine()
    chunk = AudioChunk(
        samples=np.zeros(16, dtype=np.int16),
        stream_offset_s=10.0,
        duration_s=4.0,
        capture_wallclock_utc=BASE,
    )
    result = engine.stage1(stream_id=1, chunk=chunk)
    assert result.text == "drill baby drill"
    # words offset by 10s
    assert result.words[0].start == 10.0
    assert engine.transcript_for(1).text == "drill baby drill"


def test_confirm_labels_speaker_and_transcribes():
    """Stage 2 transcribes the window and labels the overlapping speaker."""
    engine = make_engine(segments=[SpeakerSegment("SPEAKER_01", 5.0, 15.0)])
    window = np.zeros(160, dtype=np.int16)
    result = engine.confirm(window, phrase_center_s=10.0, expected_speaker="President")
    assert result.text == "drill baby drill"
    assert result.speaker_label == "SPEAKER_01"
    assert result.speaker_is_expected is None  # advisory unknown by default


def test_confirm_speaker_nearest_when_no_containment():
    """When no segment contains the phrase time, the nearest one is chosen."""
    engine = make_engine(segments=[SpeakerSegment("A", 0.0, 2.0), SpeakerSegment("B", 8.0, 12.0)])
    result = engine.confirm(np.zeros(16, dtype=np.int16), phrase_center_s=7.0, expected_speaker=None)
    assert result.speaker_label == "B"


def test_confirm_no_segments_gives_no_label():
    """Empty diarization yields no speaker label and unknown verification."""
    engine = make_engine(segments=[])
    result = engine.confirm(np.zeros(16, dtype=np.int16), phrase_center_s=1.0, expected_speaker="X")
    assert result.speaker_label is None
    assert result.speaker_is_expected is None


def test_confirm_uses_injected_verifier():
    """An injected verifier can advise True/False (still non-suppressing)."""
    engine = make_engine(
        segments=[SpeakerSegment("SPEAKER_00", 0.0, 20.0)],
        verifier=lambda label, samples, expected: True,
    )
    result = engine.confirm(np.zeros(16, dtype=np.int16), phrase_center_s=1.0, expected_speaker="Prez")
    assert result.speaker_is_expected is True


# ---------------------------------------------------------------------- latency


def test_latency_trace_hops():
    """Per-hop and total durations compute from the five timestamps."""
    t = LatencyTrace(
        chunk_capture_ts=BASE,
        stage1_done_ts=BASE + timedelta(milliseconds=800),
        candidate_ts=BASE + timedelta(milliseconds=850),
        stage2_done_ts=BASE + timedelta(milliseconds=1600),
        alert_sent_ts=BASE + timedelta(milliseconds=1750),
    )
    assert t.stage1_ms == pytest.approx(800)
    assert t.match_ms == pytest.approx(50)
    assert t.stage2_ms == pytest.approx(750)
    assert t.alert_ms == pytest.approx(150)
    assert t.total_ms == pytest.approx(1750)
    d = t.as_dict()
    assert d["total_ms"] == pytest.approx(1750)


def test_latency_trace_partial_returns_none():
    """A partial trace (no alert) yields None for downstream hops."""
    t = LatencyTrace(chunk_capture_ts=BASE, stage1_done_ts=BASE + timedelta(milliseconds=500))
    assert t.stage1_ms == pytest.approx(500)
    assert t.alert_ms is None
    assert t.total_ms is None
