"""Per-stream ingest pipeline: bytes → PCM → ring buffer + voiced chunks.

The pipeline is abstracted over an async *byte source* (an async iterator of raw
PCM bytes). In production the source is a ``yt-dlp | ffmpeg`` subprocess emitting
16 kHz mono s16le (see :func:`ffmpeg_pcm_source`); in tests a fake source feeds
canned audio, so the whole loop — chunking, ring-buffer maintenance,
heartbeats, and backed-off restart of dead pipes — is exercised without any
external binaries or a GPU.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.ingest.chunker import AudioChunk, VadChunker, VadFn
from verbatim.ingest.ringbuffer import RingBuffer

log = get_logger("verbatim.ingest")

# An async byte source: called to (re)open the stream, yields raw PCM bytes.
ByteSource = Callable[[], AsyncIterator[bytes]]
ChunkHandler = Callable[[AudioChunk], Awaitable[None]]
HeartbeatHandler = Callable[["Heartbeat"], Awaitable[None]]


@dataclass
class Heartbeat:
    """A point-in-time health sample for a stream."""

    stream_id: int
    ts: datetime
    audio_level: float
    chunk_rate: float
    restart_count: int


def bytes_to_pcm(raw: bytes) -> np.ndarray:
    """Interpret raw little-endian s16le bytes as an int16 sample array.

    A trailing odd byte (a partial sample split across reads) is dropped; the
    caller is responsible for carrying it forward if needed.
    """
    if len(raw) % 2:
        raw = raw[:-1]
    return np.frombuffer(raw, dtype="<i2")


def rms_level(samples: np.ndarray) -> float:
    """Return normalized RMS level in ``[0, 1]`` for int16 ``samples``."""
    if samples.size == 0:
        return 0.0
    rms = float(np.sqrt(np.mean(np.square(samples.astype(np.float64)))))
    return min(1.0, rms / 32768.0)


@dataclass
class IngestPipeline:
    """Drives one armed stream through ingest, with restart-on-failure.

    Attributes:
        stream_id: DB id of the stream.
        source_factory: Opens (or reopens) the byte source.
        is_speech: VAD predicate injected into the chunker.
        on_chunk: Async callback for each emitted voiced chunk.
        on_heartbeat: Async callback for periodic health samples.
        heartbeat_seconds: Interval between heartbeats.
    """

    stream_id: int
    source_factory: ByteSource
    is_speech: VadFn
    on_chunk: ChunkHandler
    on_heartbeat: HeartbeatHandler | None = None
    heartbeat_seconds: float = 5.0
    ring: RingBuffer = field(init=False)
    restart_count: int = 0
    _running: bool = False
    _chunk_count: int = 0
    _carry: bytes = b""

    def __post_init__(self) -> None:
        """Allocate the per-stream ring buffer from configured sizes."""
        self.ring = RingBuffer(settings.ingest_sample_rate, settings.ingest_ring_buffer_seconds)

    def _now(self) -> datetime:
        """Return the current UTC time (indirection point for tests)."""
        return datetime.now(tz=timezone.utc)

    async def _sleep(self, seconds: float) -> None:
        """Sleep between restart attempts (indirection point for tests)."""
        await asyncio.sleep(seconds)

    async def _consume_once(self) -> None:
        """Open the source once and process it until it ends or errors."""
        chunker = VadChunker(
            sample_rate=settings.ingest_sample_rate,
            chunk_seconds=settings.ingest_chunk_seconds,
            overlap_seconds=settings.ingest_chunk_overlap_seconds,
            is_speech=self.is_speech,
            base_wallclock=self._now(),
        )
        last_hb = self._now()
        last_level = 0.0
        async for raw in self.source_factory():
            if not self._running:
                break
            pcm = bytes_to_pcm(self._carry + raw)
            self._carry = b""
            if pcm.size == 0:
                continue
            last_level = rms_level(pcm)
            self.ring.append(pcm)
            for chunk in chunker.push(pcm):
                self._chunk_count += 1
                await self.on_chunk(chunk)
            now = self._now()
            if self.on_heartbeat and (now - last_hb).total_seconds() >= self.heartbeat_seconds:
                await self._emit_heartbeat(now, last_level)
                last_hb = now

    async def _emit_heartbeat(self, now: datetime, level: float) -> None:
        """Emit a heartbeat sample with the current chunk rate and level."""
        elapsed = max(1e-6, (now - self._start_ts).total_seconds())
        assert self.on_heartbeat is not None
        await self.on_heartbeat(
            Heartbeat(
                stream_id=self.stream_id,
                ts=now,
                audio_level=level,
                chunk_rate=self._chunk_count / elapsed,
                restart_count=self.restart_count,
            )
        )

    async def run(self, max_restarts: int | None = None) -> None:
        """Run the pipeline, restarting a dead source with exponential backoff.

        Args:
            max_restarts: Optional cap on restart attempts so tests terminate;
                ``None`` runs until :meth:`stop`.
        """
        self._running = True
        self._start_ts = self._now()
        backoff = settings.ingest_restart_base_s
        restarts = 0
        # All loop exits are explicit breaks (stop requested / max restarts).
        while True:
            try:
                await self._consume_once()
                # Clean end-of-stream: treat as a restartable condition.
                log.info("ingest_source_ended", stream_id=self.stream_id)
            except Exception as exc:  # noqa: BLE001 - restart on any source error
                log.warning("ingest_source_error", stream_id=self.stream_id, error=str(exc))
            if not self._running:
                break
            restarts += 1
            self.restart_count += 1
            if max_restarts is not None and restarts >= max_restarts:
                break
            await self._sleep(backoff)
            backoff = min(backoff * 2, settings.ingest_restart_max_s)

    def stop(self) -> None:
        """Signal the run loop to stop after the current iteration."""
        self._running = False


def ffmpeg_pcm_source(url: str) -> ByteSource:  # pragma: no cover - spawns binaries
    """Build a byte source that pipes ``yt-dlp | ffmpeg`` to 16 kHz mono PCM.

    Excluded from coverage because it spawns external binaries; the pipeline
    loop that consumes it is fully tested with a fake source.
    """

    async def source() -> AsyncIterator[bytes]:
        ytdlp_cmd = ["yt-dlp", "-q", "-f", "bestaudio", "-o", "-", url]
        if settings.youtube_cookies_path:
            ytdlp_cmd[1:1] = ["--cookies", settings.youtube_cookies_path]
        ytdlp = await asyncio.create_subprocess_exec(
            *ytdlp_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        ffmpeg = await asyncio.create_subprocess_exec(
            "ffmpeg", "-i", "pipe:0", "-f", "s16le", "-ac", "1",
            "-ar", str(settings.ingest_sample_rate), "pipe:1",
            stdin=ytdlp.stdout, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert ffmpeg.stdout is not None
        try:
            while True:
                data = await ffmpeg.stdout.read(4096)
                if not data:
                    break
                yield data
        finally:
            for proc in (ffmpeg, ytdlp):
                if proc.returncode is None:
                    proc.terminate()

    return source
