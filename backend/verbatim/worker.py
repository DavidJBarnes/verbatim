"""Stream worker: the glue that owns ingest + STT + matcher for one stream.

For each voiced chunk it runs stage-1 transcription, persists the transcript,
scans the rolling window for armed patterns (broadcasting near-miss pulses), and
on a candidate runs stage-2 confirmation over the ring-buffer window, extracts an
evidence clip, records the detection with full latency, and fires an urgent
alert. This mirrors the production GPU worker and is what ``make smoke`` drives
end-to-end with mocked models.

Every external boundary (models, ntfy, db factory, broadcast hub) is injected so
the worker is exercised without a GPU.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker

from verbatim.alerts import service as alert_service
from verbatim.alerts.clip import extract_clip
from verbatim.alerts.ntfy import NtfyClient
from verbatim.api.hub import Hub
from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.core.models import Market, TranscriptChunk
from verbatim.ingest.chunker import AudioChunk
from verbatim.ingest.pipeline import ByteSource, IngestPipeline
from verbatim.matcher import service as match_service
from verbatim.matcher.scanner import PatternRef, scan
from verbatim.stt.engine import STTEngine
from verbatim.stt.latency import LatencyTrace

log = get_logger("verbatim.worker")


@dataclass
class StreamWorker:
    """Drives one armed stream through the full detection pipeline.

    Attributes:
        stream_id: DB id of the stream.
        engine: The (possibly mocked) two-stage STT engine.
        ntfy: ntfy client for alerts.
        sessionmaker: Async session factory.
        source_factory: Byte source for ingest.
        patterns: Armed pattern variants to scan for.
        expected_speaker: Advisory expected speaker for diarization.
        market_titles: market_id → title, for alert composition.
        hub: Optional websocket fan-out hub for live console updates.
        clips_dir: Directory to write evidence WAVs.
    """

    stream_id: int
    engine: STTEngine
    ntfy: NtfyClient
    sessionmaker: async_sessionmaker
    source_factory: ByteSource
    patterns: list[PatternRef]
    expected_speaker: str | None = None
    market_titles: dict[int, str] = field(default_factory=dict)
    hub: Hub | None = None
    clips_dir: str | None = None
    pipeline: IngestPipeline = field(init=False)
    detections: list[int] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Create the ingest pipeline wired to this worker's chunk handler."""
        self.pipeline = IngestPipeline(
            stream_id=self.stream_id,
            source_factory=self.source_factory,
            is_speech=lambda frame: True,  # VAD gating is upstream in production
            on_chunk=self.process_chunk,
        )

    async def run(self, max_restarts: int | None = 1) -> None:
        """Run the underlying ingest pipeline (which pumps process_chunk)."""
        await self.pipeline.run(max_restarts=max_restarts)

    async def _broadcast(self, event_type: str, payload: dict) -> None:
        """Broadcast an event to the console hub if one is attached."""
        if self.hub is not None:
            await self.hub.broadcast(event_type, payload)

    async def process_chunk(self, chunk: AudioChunk) -> None:
        """Handle one voiced chunk: transcribe, scan, and confirm candidates."""
        stage1 = self.engine.stage1(self.stream_id, chunk)
        async with self.sessionmaker() as session:
            session.add(
                TranscriptChunk(
                    stream_id=self.stream_id,
                    capture_wallclock_utc=chunk.capture_wallclock_utc,
                    stream_offset_s=chunk.stream_offset_s,
                    duration_s=chunk.duration_s,
                    text=stage1.text,
                    words=[{"text": w.text, "start": w.start, "end": w.end} for w in stage1.words],
                )
            )
            await session.commit()

        transcript = self.engine.transcript_for(self.stream_id).text
        await self._broadcast(
            "transcript", {"stream_id": self.stream_id, "text": stage1.text}
        )

        hits = scan(
            transcript,
            self.patterns,
            settings.match_near_miss_threshold,
            settings.match_candidate_threshold,
        )
        for hit in hits:
            if hit.kind == "near_miss":
                await self._broadcast(
                    "near_miss",
                    {"market_id": hit.pattern.market_id, "pattern_id": hit.pattern.pattern_id,
                     "score": hit.score, "variant": hit.pattern.variant},
                )

        candidates = [h for h in hits if h.kind == "candidate"]
        if candidates:
            await self._confirm_top(chunk, stage1, candidates[0])

    async def _confirm_top(self, chunk, stage1, hit) -> None:
        """Run stage-2 confirmation for the strongest candidate and alert."""
        center_s = chunk.stream_offset_s + chunk.duration_s / 2.0
        utterance_ts = chunk.capture_wallclock_utc + timedelta(seconds=chunk.duration_s / 2.0)
        latency = LatencyTrace(
            chunk_capture_ts=chunk.capture_wallclock_utc,
            stage1_done_ts=stage1.done_ts,
            candidate_ts=self.engine._now(),
        )

        window = self.pipeline.ring.extract_around(center_s, settings.stt_stage2_context_seconds)
        # window-relative phrase center is the middle of the extracted window
        half = min(center_s, settings.stt_stage2_context_seconds)
        stage2 = self.engine.confirm(window, half, self.expected_speaker)
        latency.stage2_done_ts = stage2.done_ts

        clip_path = None
        if self.clips_dir is not None:
            clip_path = extract_clip(
                self.pipeline.ring, center_s,
                f"{self.clips_dir}/stream{self.stream_id}_{int(utterance_ts.timestamp())}.wav",
            )

        async with self.sessionmaker() as session:
            candidate_rows = await match_service.record_hits(
                session, self.stream_id, [hit], utterance_ts
            )
            candidate = candidate_rows[0]
            detection, created = await match_service.confirm(
                session, candidate,
                stage1_transcript=stage1.text,
                stage2_transcript=stage2.text,
                confirm_threshold=settings.match_confirm_threshold,
                cooldown_seconds=settings.match_dedup_cooldown_seconds,
                latency=latency,
                speaker_label=stage2.speaker_label,
                speaker_is_expected=stage2.speaker_is_expected,
                clip_path=clip_path,
                variant=hit.pattern.variant,
            )
            if detection.state.value == "confirmed" and created:
                market = await session.get(Market, hit.pattern.market_id)
                await alert_service.send_detection_alert(
                    session, self.ntfy, detection,
                    market_title=self.market_titles.get(
                        hit.pattern.market_id, market.title if market else "market"
                    ),
                    phrase=hit.pattern.phrase,
                    transcript_snippet=stage2.text,
                    clip_path=clip_path,
                )
                self.detections.append(detection.id)
                await self._broadcast("detection", {"id": detection.id})
            await session.commit()
