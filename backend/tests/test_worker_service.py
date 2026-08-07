"""Tests for the GPU worker service.

Everything external is faked: no GPU, no ffmpeg, no network. These cover the
layer the standalone project was missing entirely — nothing here existed to be
tested before, because nothing polled for armed streams or supervised a runner.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from verbatim.matcher.scanner import PatternRef
from verbatim.worker_service.engine_holder import EngineHolder
from verbatim.worker_service.supervisor import Supervisor


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
@dataclass
class FakeClient:
    work: dict = field(default_factory=lambda: {"streams": [], "patterns": [],
                                                "market_titles": {},
                                                "patterns_fingerprint": "fp0"})
    heartbeats: list = field(default_factory=list)
    statuses: list = field(default_factory=list)
    transcripts: list = field(default_factory=list)
    near_misses: list = field(default_factory=list)
    detections: list = field(default_factory=list)
    clips: list = field(default_factory=list)
    clip_key: str | None = "clips/x.wav"

    async def fetch_work(self):
        return self.work

    async def push_heartbeat(self, payload):
        self.heartbeats.append(payload)

    async def push_stream_status(self, stream_id, status, restart_count=None):
        self.statuses.append((stream_id, status, restart_count))

    async def push_transcripts(self, chunks):
        self.transcripts.extend(chunks)

    async def push_near_miss(self, payload):
        self.near_misses.append(payload)

    async def push_detection(self, payload):
        self.detections.append(payload)
        return {"id": len(self.detections), "state": payload["state"]}

    async def upload_clip(self, stream_id, data):
        self.clips.append((stream_id, len(data)))
        return self.clip_key


class FakeRunner:
    """Stands in for StreamRunner so supervisor tests need no audio pipeline."""

    def __init__(self, *, fail: bool = False) -> None:
        self.patterns: list = []
        self.market_titles: dict = {}
        self.stopped = False
        self.started = 0
        self._fail = fail

    async def run(self):
        self.started += 1
        if self._fail:
            raise RuntimeError("ingest exploded")
        await asyncio.Event().wait()  # block until cancelled

    def stop(self):
        self.stopped = True

    def update_patterns(self, patterns):
        self.patterns = list(patterns)

    async def flush_transcripts(self):
        pass


def _supervisor(client, *, ready=True, runner=None):
    holder = EngineHolder(loader=lambda: (object(), 5.5))
    if ready:
        holder.state, holder.engine, holder.vram_gb = "ready", object(), 5.5
    sup = Supervisor(
        client=client, engine_holder=holder,
        source_factory_builder=lambda url: url, poll_seconds=0.01,
    )
    if runner is not None:
        sup._start = lambda sid, spec, patterns, titles: sup.running.__setitem__(
            sid,
            type(sup.running.get(sid, None) or object)  # placeholder replaced below
        )
    return sup


# ---------------------------------------------------------------------------
# EngineHolder
# ---------------------------------------------------------------------------
async def test_engine_holder_loads_off_the_event_loop():
    holder = EngineHolder(loader=lambda: ("ENGINE", 5.5))
    await holder.run()
    assert holder.state == "ready"
    assert holder.engine == "ENGINE" and holder.vram_gb == 5.5
    assert holder.snapshot() == {"state": "ready", "vram_gb": 5.5, "error": None}


async def test_engine_holder_does_not_retry_a_config_error():
    """A missing HF token or blown VRAM budget fails identically forever —
    retrying it produces log noise and hides the real cause."""
    calls = []

    def loader():
        calls.append(1)
        raise RuntimeError("HF_TOKEN missing: accept the pyannote license")

    holder = EngineHolder(loader=loader)
    await asyncio.wait_for(holder.run(), timeout=2)
    assert holder.state == "failed"
    assert calls == [1]  # exactly once, no retry loop
    assert "hf_token" in (holder.error or "").lower()


async def test_engine_holder_retries_a_transient_error():
    attempts = []

    def loader():
        attempts.append(1)
        if len(attempts) < 2:
            raise OSError("connection reset")
        return ("ENGINE", 4.0)

    holder = EngineHolder(loader=loader, retry_max_s=0.01)
    await asyncio.wait_for(holder.run(), timeout=5)
    assert holder.state == "ready" and len(attempts) == 2


async def test_vram_error_is_terminal():
    holder = EngineHolder(loader=lambda: (_ for _ in ()).throw(RuntimeError("VRAM budget exceeded")))
    await asyncio.wait_for(holder.run(), timeout=2)
    assert holder.state == "failed"


# ---------------------------------------------------------------------------
# Supervisor
# ---------------------------------------------------------------------------
async def test_supervisor_heartbeats_engine_state_while_loading():
    """The console must be able to say 'waiting for GPU' rather than show a dead
    worker for the two minutes models take to load."""
    client = FakeClient()
    holder = EngineHolder(loader=lambda: (object(), 5.0))
    holder.state = "loading"
    sup = Supervisor(client=client, engine_holder=holder,
                     source_factory_builder=lambda url: url)
    await sup.tick()
    hb = client.heartbeats[-1]
    assert hb["service"] == "supervisor"
    assert hb["detail"]["engine"]["state"] == "loading"


async def test_supervisor_does_not_start_streams_before_the_engine_is_ready():
    """Consuming a live stream we cannot transcribe just burns bandwidth and
    loses the audio."""
    client = FakeClient(work={
        "streams": [{"id": 1, "url": "https://x/live", "expected_speaker": None,
                     "armed_until": None}],
        "patterns": [], "market_titles": {}, "patterns_fingerprint": "fp1",
    })
    holder = EngineHolder(loader=lambda: (object(), 5.0))
    holder.state = "loading"
    sup = Supervisor(client=client, engine_holder=holder,
                     source_factory_builder=lambda url: url)
    await sup.tick()
    assert sup.running == {}


async def test_supervisor_hot_swaps_patterns_without_restarting(monkeypatch):
    client = FakeClient()
    sup = _supervisor(client)
    runner = FakeRunner()
    sup.running[1] = type(
        "R", (), {"runner": runner, "task": asyncio.create_task(asyncio.sleep(0)), "failures": 0}
    )()
    client.work = {
        "streams": [], "patterns": [
            {"id": 9, "market_id": 3, "variant": "say it", "phrase": "say it"}
        ],
        "market_titles": {"3": "Market"}, "patterns_fingerprint": "fp-new",
    }
    await sup.tick()
    assert [p.pattern_id for p in runner.patterns] == [9]
    assert runner.started == 0  # never restarted


async def test_supervisor_stops_runners_for_disarmed_streams():
    client = FakeClient()
    sup = _supervisor(client)
    runner = FakeRunner()
    task = asyncio.create_task(runner.run())
    await asyncio.sleep(0)
    sup.running[1] = type("R", (), {"runner": runner, "task": task, "failures": 0})()
    client.work = {"streams": [], "patterns": [], "market_titles": {},
                   "patterns_fingerprint": "fp0"}
    await sup.tick()
    assert 1 not in sup.running
    assert runner.stopped
    assert (1, "idle", None) in client.statuses


async def test_supervisor_survives_a_failing_poll():
    """One bad fetch must not end the supervision loop."""
    class Boom(FakeClient):
        async def fetch_work(self):
            raise RuntimeError("api down")

    sup = _supervisor(Boom())
    task = asyncio.create_task(sup.run_forever())
    await asyncio.sleep(0.05)
    assert not task.done()
    await sup.shutdown()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# StreamRunner — the re-composed glue
# ---------------------------------------------------------------------------
@dataclass
class FakeWords:
    text: str
    start: float
    end: float


@dataclass
class FakeStage1:
    text: str
    words: list = field(default_factory=list)
    done_ts: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class FakeStage2:
    text: str
    done_ts: datetime = field(default_factory=lambda: datetime.now(UTC))
    speaker_label: str | None = "SPEAKER_00"
    speaker_is_expected: bool | None = True


class FakeEngine:
    def __init__(self, stage1_text: str, stage2_text: str) -> None:
        self._s1 = stage1_text
        self._s2 = stage2_text

    def stage1(self, stream_id, chunk):
        return FakeStage1(text=self._s1, words=[FakeWords("hello", 0.0, 0.4)])

    def transcript_for(self, stream_id):
        return type("T", (), {"text": self._s1})()

    def confirm(self, window, half, expected_speaker):
        return FakeStage2(text=self._s2)

    def _now(self):
        return datetime.now(UTC)


def _chunk():
    import numpy as np

    from verbatim.ingest.chunker import AudioChunk

    return AudioChunk(
        samples=np.zeros(16000, dtype=np.int16),
        stream_offset_s=10.0, duration_s=4.0,
        capture_wallclock_utc=datetime.now(UTC),
    )


def _runner(client, engine, patterns, **kw):
    from verbatim.worker_service.runner import StreamRunner

    return StreamRunner(
        stream_id=1, engine=engine, client=client,
        source_factory=lambda: iter(()), patterns=patterns, **kw,
    )


async def test_runner_pushes_a_confirmed_detection_with_latency_and_clip(monkeypatch):
    client = FakeClient()
    engine = FakeEngine("we will build the wall", "we will build the wall today")
    pattern = PatternRef(pattern_id=7, market_id=3, variant="build the wall",
                         phrase="build the wall")
    runner = _runner(client, engine, [pattern])
    monkeypatch.setattr(
        "verbatim.worker_service.runner.extract_clip", lambda ring, c, path: path
    )
    monkeypatch.setattr("builtins.open", __import__("builtins").open)

    await runner.process_chunk(_chunk())
    await runner.flush_transcripts()

    assert client.detections, "a confirmed detection should have been pushed"
    det = client.detections[0]
    assert det["state"] == "confirmed"
    assert det["market_id"] == 3 and det["pattern_id"] == 7
    # Every latency hop must be populated — edge_seconds is only auditable if so.
    for key in ("chunk_capture_ts", "stage1_done_ts", "candidate_ts", "stage2_done_ts"):
        assert det[key] is not None, key
    assert client.transcripts, "transcript should be flushed before the detection"


async def test_runner_rejects_when_stage2_disagrees():
    """Stage-1 may over-fire; stage-2 is the arbiter and a rejection must still
    be recorded rather than silently dropped."""
    client = FakeClient()
    engine = FakeEngine("we will build the wall", "completely unrelated words here")
    pattern = PatternRef(pattern_id=7, market_id=3, variant="build the wall",
                         phrase="build the wall")
    runner = _runner(client, engine, [pattern], clips_enabled=False)
    await runner.process_chunk(_chunk())
    assert client.detections and client.detections[0]["state"] == "rejected"
    assert client.detections[0]["clip_path"] is None  # no clip for a rejection


async def test_runner_batches_transcripts():
    """One POST per 4s chunk per stream is needless chatter."""
    client = FakeClient()
    runner = _runner(client, FakeEngine("nothing matches", "x"), [])
    for _ in range(2):
        await runner.process_chunk(_chunk())
    assert client.transcripts == []      # still batching
    await runner.process_chunk(_chunk())
    assert len(client.transcripts) == 3  # flushed at the batch size


async def test_runner_hot_swap_takes_effect_next_chunk():
    client = FakeClient()
    engine = FakeEngine("we will build the wall", "we will build the wall")
    runner = _runner(client, engine, [], clips_enabled=False)
    await runner.process_chunk(_chunk())
    assert not client.detections
    runner.update_patterns([
        PatternRef(pattern_id=7, market_id=3, variant="build the wall",
                   phrase="build the wall")
    ])
    await runner.process_chunk(_chunk())
    assert client.detections


async def test_runner_survives_a_clip_failure():
    """Evidence audio is nice to have; losing it must not lose the detection."""
    client = FakeClient()
    engine = FakeEngine("we will build the wall", "we will build the wall")
    pattern = PatternRef(pattern_id=7, market_id=3, variant="build the wall",
                         phrase="build the wall")
    runner = _runner(client, engine, [pattern])
    client.clip_key = None
    await runner.process_chunk(_chunk())
    assert client.detections and client.detections[0]["state"] == "confirmed"
    assert client.detections[0]["clip_path"] is None
