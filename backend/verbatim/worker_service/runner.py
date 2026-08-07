"""Per-stream detection pipeline, pushing results over HTTP instead of to a DB.

This is `verbatim.worker.StreamWorker` re-composed for the DeepOdds split. The
ordering and the latency trace are copied from it deliberately — that file remains
the reference for *what* happens; this one changes only *where the results go*:

    ingest -> stage-1 STT -> scan -> (candidate) -> stage-2 confirm -> clip -> push

What moved server-side: persistence, alerting, and **dedup**. Dedup needs to see
detection history, which lives in RDS, so the worker sends its confirm/reject
decision and DeepOdds decides whether it collapses into an existing detection.

What stayed here: everything that needs the GPU or the audio ring buffer.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from verbatim.alerts.clip import extract_clip
from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.ingest.chunker import AudioChunk
from verbatim.ingest.pipeline import IngestPipeline
from verbatim.matcher.scanner import PatternRef, scan, score_variant
from verbatim.stt.latency import LatencyTrace
from verbatim.watchlist.variants import normalize
from verbatim.worker_service.client import DeepOddsClient, iso

log = get_logger("verbatim.worker.runner")

# Transcript lines are batched before pushing: one POST per 4s chunk per stream is
# needless chatter, and the console renders from the WebSocket anyway.
_TRANSCRIPT_BATCH = 3


@dataclass
class StreamRunner:
    """Drives one armed stream end-to-end and pushes results to DeepOdds."""

    stream_id: int
    engine: Any
    client: DeepOddsClient
    source_factory: Any
    patterns: list[PatternRef]
    expected_speaker: str | None = None
    market_titles: dict[int, str] = field(default_factory=dict)
    clips_enabled: bool = True

    pipeline: IngestPipeline = field(init=False)
    _pending: list[dict] = field(default_factory=list, init=False)
    detections: list[int] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self.pipeline = IngestPipeline(
            stream_id=self.stream_id,
            source_factory=self.source_factory,
            # KNOWN GAP, inherited from StreamWorker: there is no VAD gate here, so
            # silence is transcribed too. On one stream that is ~10% duty cycle on a
            # 2070 and acceptable; wiring silero-VAD is the follow-up.
            is_speech=lambda frame: True,
            on_chunk=self.process_chunk,
            on_heartbeat=self._on_heartbeat,
        )

    # -- lifecycle --------------------------------------------------------
    async def run(self) -> None:
        """Run ingest until stopped. IngestPipeline restarts a dead ffmpeg itself."""
        await self.pipeline.run(max_restarts=None)

    def stop(self) -> None:
        self.pipeline.stop()

    def update_patterns(self, patterns: list[PatternRef]) -> None:
        """Hot-swap the scan set in place — `process_chunk` reads it per chunk, so
        a watchlist edit takes effect on the next chunk without restarting ingest."""
        self.patterns[:] = patterns

    async def _on_heartbeat(self, hb: Any) -> None:
        await self.client.push_heartbeat(
            {
                "service": "ingest",
                "stream_id": self.stream_id,
                "audio_level": getattr(hb, "audio_level", None),
                "chunk_rate": getattr(hb, "chunk_rate", None),
                "restart_count": getattr(hb, "restart_count", None),
            }
        )

    # -- pipeline ---------------------------------------------------------
    async def process_chunk(self, chunk: AudioChunk) -> None:
        """Stage-1 transcribe, scan the rolling window, confirm the best candidate."""
        stage1 = self.engine.stage1(self.stream_id, chunk)

        self._pending.append(
            {
                "stream_id": self.stream_id,
                "capture_wallclock_utc": iso(chunk.capture_wallclock_utc),
                "stream_offset_s": chunk.stream_offset_s,
                "duration_s": chunk.duration_s,
                "text": stage1.text,
                "words": [
                    {"text": w.text, "start": w.start, "end": w.end} for w in stage1.words
                ],
            }
        )
        if len(self._pending) >= _TRANSCRIPT_BATCH:
            await self.flush_transcripts()

        transcript = self.engine.transcript_for(self.stream_id).text
        hits = scan(
            transcript,
            self.patterns,
            settings.match_near_miss_threshold,
            settings.match_candidate_threshold,
        )
        for hit in hits:
            if hit.kind == "near_miss":
                await self.client.push_near_miss(
                    {
                        "stream_id": self.stream_id,
                        "market_id": hit.pattern.market_id,
                        "pattern_id": hit.pattern.pattern_id,
                        "score": hit.score,
                        "matched_text": hit.pattern.variant,
                        "utterance_ts": iso(chunk.capture_wallclock_utc),
                    }
                )

        candidates = [h for h in hits if h.kind == "candidate"]
        if candidates:
            # Flush first so the console shows the words that triggered the
            # detection *before* the detection lands on top of them.
            await self.flush_transcripts()
            await self._confirm_top(chunk, stage1, candidates[0])

    async def flush_transcripts(self) -> None:
        if self._pending:
            batch, self._pending = self._pending, []
            await self.client.push_transcripts(batch)

    async def _confirm_top(self, chunk: AudioChunk, stage1: Any, hit: Any) -> None:
        """Stage-2 confirm the strongest candidate, clip it, and push the result."""
        center_s = chunk.stream_offset_s + chunk.duration_s / 2.0
        utterance_ts = chunk.capture_wallclock_utc + timedelta(seconds=chunk.duration_s / 2.0)
        latency = LatencyTrace(
            chunk_capture_ts=chunk.capture_wallclock_utc,
            stage1_done_ts=stage1.done_ts,
            candidate_ts=self.engine._now(),
        )

        window = self.pipeline.ring.extract_around(
            center_s, settings.stt_stage2_context_seconds
        )
        half = min(center_s, settings.stt_stage2_context_seconds)
        stage2 = self.engine.confirm(window, half, self.expected_speaker)
        latency.stage2_done_ts = stage2.done_ts

        # Re-score against the high-accuracy transcript — same pure functions the
        # DB-backed confirm() used, so the decision is identical to upstream.
        stage2_score, span = score_variant(
            normalize(hit.pattern.variant), normalize(stage2.text)
        )
        confirmed = stage2_score >= settings.match_confirm_threshold

        clip_key = None
        if confirmed and self.clips_enabled:
            clip_key = await self._upload_clip(center_s)

        result = await self.client.push_detection(
            {
                "stream_id": self.stream_id,
                "market_id": hit.pattern.market_id,
                "pattern_id": hit.pattern.pattern_id,
                "state": "confirmed" if confirmed else "rejected",
                "utterance_ts": iso(utterance_ts),
                "stage1_transcript": stage1.text,
                "stage2_transcript": stage2.text,
                "matched_span": span,
                "stage1_score": hit.score,
                "stage2_score": stage2_score,
                "speaker_label": stage2.speaker_label,
                "speaker_is_expected": stage2.speaker_is_expected,
                "clip_path": clip_key,
                "chunk_capture_ts": iso(latency.chunk_capture_ts),
                "stage1_done_ts": iso(latency.stage1_done_ts),
                "candidate_ts": iso(latency.candidate_ts),
                "stage2_done_ts": iso(latency.stage2_done_ts),
            }
        )
        if result and result.get("id"):
            self.detections.append(result["id"])
            log.info(
                "detection_pushed",
                detection_id=result["id"],
                state=result.get("state"),
                score=stage2_score,
            )

    async def _upload_clip(self, center_s: float) -> str | None:
        """Extract the evidence WAV and upload it straight to S3."""
        import os
        import tempfile

        path = None
        try:
            fd, path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            written = await asyncio.to_thread(
                extract_clip, self.pipeline.ring, center_s, path
            )
            if not written:
                return None
            with open(path, "rb") as fh:
                data = fh.read()
            return await self.client.upload_clip(self.stream_id, data)
        except Exception as exc:  # noqa: BLE001 — evidence is nice to have, not
            # worth losing the detection over.
            log.warning("clip_failed", error=str(exc))
            return None
        finally:
            if path and os.path.exists(path):
                os.unlink(path)
