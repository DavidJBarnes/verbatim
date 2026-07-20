"""Tests for alerts: WAV clip, ntfy client, and the alert service."""

from __future__ import annotations

import wave

import httpx
import numpy as np
import pytest
from sqlalchemy import select

from verbatim.alerts import service
from verbatim.alerts.clip import extract_clip, write_wav
from verbatim.alerts.ntfy import NtfyClient
from verbatim.core.models import Alert, AlertKind, Detection, DetectionState
from verbatim.ingest.ringbuffer import RingBuffer

from datetime import datetime, timezone

BASE = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------------- clip


def test_write_wav_roundtrip(tmp_path):
    """A written WAV reads back with the same samples and rate."""
    samples = np.arange(-100, 100, dtype=np.int16)
    path = write_wav(tmp_path / "a" / "clip.wav", samples, 16000)
    with wave.open(path, "rb") as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == 16000
        frames = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    assert np.array_equal(frames, samples)


def test_extract_clip_from_ring(tmp_path):
    """extract_clip pulls the window around a time and writes a WAV."""
    ring = RingBuffer(sample_rate=100, seconds=10)
    ring.append(np.arange(1000, dtype=np.int16))
    path = extract_clip(ring, center_s=5.0, out_path=tmp_path / "c.wav", half_width_s=1.0)
    with wave.open(path, "rb") as w:
        frames = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    assert frames.size == 200  # 2s at 100Hz


# ------------------------------------------------------------------------- ntfy


def test_ntfy_configured_flag():
    """configured reflects presence of base URL and topic."""
    assert NtfyClient(base_url="http://n", topic="t").configured
    assert not NtfyClient(base_url="", topic="t").configured
    assert not NtfyClient(base_url="http://n", topic="").configured


@pytest.mark.asyncio
async def test_ntfy_publish_message():
    """A plain message posts body with title/priority headers."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["title"] = request.headers.get("Title")
        seen["priority"] = request.headers.get("Priority")
        seen["body"] = request.content.decode()
        return httpx.Response(200)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = NtfyClient(http=http, base_url="https://ntfy.sh", topic="verbatim")
    ok = await client.publish("Title", "Hello", priority="urgent", click_url="http://c", tags=["x"])
    assert ok
    assert seen["url"] == "https://ntfy.sh/verbatim"
    assert seen["title"] == "Title"
    assert seen["priority"] == "urgent"
    assert seen["body"] == "Hello"


@pytest.mark.asyncio
async def test_ntfy_publish_attachment(tmp_path):
    """With an attachment, the file is the body and message moves to a header."""
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"RIFFfake")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["message"] = request.headers.get("Message")
        seen["filename"] = request.headers.get("Filename")
        seen["content"] = request.content
        return httpx.Response(200)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = NtfyClient(http=http, base_url="https://ntfy.sh", topic="v")
    ok = await client.publish("T", "the body", attach_path=wav)
    assert ok
    assert seen["message"] == "the body"
    assert seen["filename"] == "clip.wav"
    assert seen["content"] == b"RIFFfake"


@pytest.mark.asyncio
async def test_ntfy_publish_unconfigured_raises():
    """Publishing without config raises (caller handles degraded mode)."""
    client = NtfyClient(base_url="", topic="")
    with pytest.raises(RuntimeError):
        await client.publish("t", "b")


@pytest.mark.asyncio
async def test_ntfy_aclose_owned():
    """aclose closes an owned client without error."""
    client = NtfyClient(base_url="http://n", topic="t")
    await client.aclose()


@pytest.mark.asyncio
async def test_ntfy_aclose_injected_is_noop():
    """aclose does not close an injected (borrowed) http client."""
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    client = NtfyClient(http=http, base_url="http://n", topic="t")
    await client.aclose()
    assert not http.is_closed  # borrowed client left open
    await http.aclose()


# ---------------------------------------------------------------------- service


def test_build_detection_body():
    """The body includes snippet, bid/ask, and deadline when present."""
    body = service.build_detection_body("drill baby drill", 45, 48, 3600)
    assert "drill baby drill" in body
    assert "45¢ / 48¢" in body
    assert "3600s" in body
    # missing fields degrade gracefully
    minimal = service.build_detection_body("hi", None, None, None)
    assert minimal == "“hi”"


async def _make_detection(session):
    """Persist a confirmed detection to alert on."""
    det = Detection(
        stream_id=1, market_id=1, pattern_id=1, state=DetectionState.CONFIRMED,
        utterance_ts=BASE, stage1_transcript="drill baby drill", stage1_score=95.0,
    )
    session.add(det)
    await session.flush()
    return det


class OkNtfy(NtfyClient):
    """NtfyClient stub that records publishes and reports success."""

    def __init__(self):
        super().__init__(base_url="http://n", topic="t")
        self.published = []

    async def publish(self, **kwargs):
        self.published.append(kwargs)
        return True


@pytest.mark.asyncio
async def test_send_detection_alert_success(session):
    """A successful send records an urgent alert and sets alert_sent_ts."""
    det = await _make_detection(session)
    ntfy = OkNtfy()
    alert = await service.send_detection_alert(
        session, ntfy, det,
        market_title="Will he say drill", phrase="drill baby drill",
        transcript_snippet="he said drill baby drill", yes_bid=45, yes_ask=48,
        seconds_to_deadline=120, clip_path="/clips/x.wav", console_base_url="http://console",
    )
    assert alert.kind is AlertKind.DETECTION
    assert alert.priority == "urgent"
    assert alert.sent_ok is True
    assert alert.send_latency_ms is not None
    assert alert.click_url == f"http://console/detections/{det.id}"
    assert det.alert_sent_ts is not None
    assert ntfy.published[0]["priority"] == "urgent"


class FailNtfy(NtfyClient):
    """Configured NtfyClient stub whose publish reports failure."""

    def __init__(self):
        super().__init__(base_url="http://n", topic="t")

    async def publish(self, **kwargs):
        return False


@pytest.mark.asyncio
async def test_send_detection_alert_send_failure(session):
    """A configured send that fails records not-sent and leaves alert_sent_ts unset."""
    det = await _make_detection(session)
    alert = await service.send_detection_alert(
        session, FailNtfy(), det, market_title="M", phrase="p", transcript_snippet="s",
    )
    assert alert.sent_ok is False
    assert alert.send_latency_ms is not None  # timing still recorded
    assert det.alert_sent_ts is None


@pytest.mark.asyncio
async def test_send_detection_alert_degraded(session):
    """Without ntfy config, the alert is recorded but not sent."""
    det = await _make_detection(session)
    ntfy = NtfyClient(base_url="", topic="")  # unconfigured
    alert = await service.send_detection_alert(
        session, ntfy, det, market_title="M", phrase="p", transcript_snippet="s",
    )
    assert alert.sent_ok is False
    assert det.alert_sent_ts is None


@pytest.mark.asyncio
async def test_send_operational_alert(session):
    """Operational alerts record with the given kind and priority."""
    ntfy = OkNtfy()
    alert = await service.send_operational_alert(
        session, ntfy, AlertKind.STREAM_DIED, "Stream died", "pipe restarted", priority="low",
    )
    assert alert.kind is AlertKind.STREAM_DIED
    assert alert.sent_ok is True
    rows = (await session.execute(select(Alert))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_send_operational_alert_degraded(session):
    """Operational alert without ntfy is recorded as not sent."""
    ntfy = NtfyClient(base_url="", topic="")
    alert = await service.send_operational_alert(
        session, ntfy, AlertKind.GPU_RESTART, "GPU restart", "worker bounced",
    )
    assert alert.sent_ok is False
