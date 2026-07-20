"""Full-pipeline smoke integration test (STT mocked, no GPU)."""

from __future__ import annotations

import wave
from pathlib import Path

import pytest
from sqlalchemy import select

from verbatim import smoke
from verbatim.alerts.ntfy import NtfyClient
from verbatim.core.models import Alert, AlertKind, Detection, DetectionState, TranscriptChunk

FIXTURE = Path(__file__).parent / "fixtures" / "smoke_30s.wav"


def test_fixture_exists_and_is_30s():
    """The committed smoke fixture is a 30s 16kHz mono WAV."""
    with wave.open(str(FIXTURE), "rb") as w:
        assert w.getframerate() == 16000
        assert w.getnchannels() == 1
        assert w.getnframes() == 16000 * 30


def test_read_wav_and_source():
    """WAV reader and byte source yield the fixture's PCM."""
    pcm, sr = smoke.read_wav_pcm(FIXTURE)
    assert sr == 16000
    assert pcm.size == 16000 * 30


@pytest.mark.asyncio
async def test_run_smoke_end_to_end(sessionmaker, tmp_path):
    """A detection walks the full pipeline: transcript, confirm, clip, alert."""
    captured = []

    class RecordingNtfy(NtfyClient):
        def __init__(self):
            super().__init__(base_url="http://n", topic="t")

        async def publish(self, **kwargs):
            captured.append(kwargs)
            return True

    detection = await smoke.run_smoke(
        sessionmaker, ntfy=RecordingNtfy(), clips_dir=str(tmp_path)
    )

    assert detection.state is DetectionState.CONFIRMED
    assert detection.stage2_score >= 90
    assert detection.speaker_label == "SPEAKER_00"
    # latency hops populated end-to-end
    assert detection.chunk_capture_ts is not None
    assert detection.stage1_done_ts is not None
    assert detection.candidate_ts is not None
    assert detection.stage2_done_ts is not None
    assert detection.alert_sent_ts is not None
    # a clip was written and exists
    assert detection.clip_path and Path(detection.clip_path).exists()
    # an urgent alert was sent with the phrase
    assert captured and captured[0]["priority"] == "urgent"

    async with sessionmaker() as s:
        chunks = (await s.execute(select(TranscriptChunk))).scalars().all()
        alerts = (await s.execute(select(Alert))).scalars().all()
        dets = (await s.execute(select(Detection))).scalars().all()
    assert len(chunks) >= 1
    assert len(dets) == 1  # dedup keeps it to a single detection
    assert alerts[0].kind is AlertKind.DETECTION


@pytest.mark.asyncio
async def test_run_smoke_degraded_ntfy(sessionmaker):
    """Smoke still confirms a detection with ntfy unconfigured (degraded)."""
    detection = await smoke.run_smoke(sessionmaker)  # no ntfy, no clips dir
    assert detection.state is DetectionState.CONFIRMED
    assert detection.clip_path is None  # clips disabled
    assert detection.alert_sent_ts is None  # not sent in degraded mode


@pytest.mark.asyncio
async def test_run_smoke_raises_without_detection(sessionmaker, monkeypatch):
    """If the mocked STT never emits the phrase, run_smoke raises."""
    from verbatim.stt.engine import SpeakerSegment, STTEngine

    def empty(samples, beam):
        return []

    def diarize(samples):
        return [SpeakerSegment("S", 0, 30)]

    monkeypatch.setattr(
        smoke, "_mock_engine",
        lambda: STTEngine(stage1_transcribe=empty, stage2_transcribe=empty, diarize=diarize),
    )
    with pytest.raises(RuntimeError, match="no detection"):
        await smoke.run_smoke(sessionmaker)
