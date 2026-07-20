"""Matcher service: persist scan hits, confirm candidates, dedup detections.

Sits between the scanner (pure) and the database. It records every scan hit as a
:class:`Candidate` (near-misses included, for tuning), and on stage-2 turns a
candidate into a :class:`Detection` — confirmed or rejected — persisting the full
decision (both transcripts, scores, matched span, speaker label, latency, clip).
Confirmed detections are de-duplicated per market within a cooldown so a repeated
utterance attaches to the existing event instead of spawning a new one.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.core.logging import get_logger
from verbatim.core.models import Candidate, Detection, DetectionState, MatchPattern
from verbatim.matcher.scanner import ScanHit, score_variant
from verbatim.stt.latency import LatencyTrace
from verbatim.watchlist.variants import normalize

log = get_logger("verbatim.matcher")


async def record_hits(
    session: AsyncSession,
    stream_id: int,
    hits: list[ScanHit],
    utterance_ts: datetime,
) -> list[Candidate]:
    """Persist scan hits as candidate rows and return them.

    Both near-misses and candidates are stored; ``is_candidate`` distinguishes
    the ones that should trigger stage-2 confirmation.
    """
    rows: list[Candidate] = []
    for hit in hits:
        candidate = Candidate(
            stream_id=stream_id,
            market_id=hit.pattern.market_id,
            pattern_id=hit.pattern.pattern_id,
            utterance_ts=utterance_ts,
            stage1_score=hit.score,
            matched_text=hit.span,
            is_candidate=(hit.kind == "candidate"),
        )
        session.add(candidate)
        rows.append(candidate)
    await session.flush()
    return rows


async def _find_dedup(
    session: AsyncSession, market_id: int, utterance_ts: datetime, cooldown_seconds: int
) -> Detection | None:
    """Return an existing confirmed detection for the same market in-cooldown."""
    lo = utterance_ts - timedelta(seconds=cooldown_seconds)
    hi = utterance_ts + timedelta(seconds=cooldown_seconds)
    return (
        await session.execute(
            select(Detection).where(
                Detection.market_id == market_id,
                Detection.state == DetectionState.CONFIRMED,
                Detection.utterance_ts >= lo,
                Detection.utterance_ts <= hi,
            )
        )
    ).scalars().first()


async def confirm(
    session: AsyncSession,
    candidate: Candidate,
    *,
    stage1_transcript: str,
    stage2_transcript: str,
    confirm_threshold: float,
    cooldown_seconds: int,
    latency: LatencyTrace | None = None,
    speaker_label: str | None = None,
    speaker_is_expected: bool | None = None,
    clip_path: str | None = None,
    variant: str | None = None,
) -> tuple[Detection, bool]:
    """Confirm or reject a candidate against the stage-2 transcript.

    Re-scores the pattern variant against the high-accuracy transcript; a score
    at/above ``confirm_threshold`` confirms. Confirmed detections within the
    cooldown of an existing one attach to it instead of creating a new row.

    Returns:
        ``(detection, created)`` — ``created`` is False when the confirmation
        attached to a pre-existing detection (dedup) or was a rejection reusing
        no prior row.
    """
    if variant is None:
        pattern = await session.get(MatchPattern, candidate.pattern_id)
        variant = pattern.variant if pattern else ""

    stage2_score, span = score_variant(normalize(variant), normalize(stage2_transcript))
    confirmed = stage2_score >= confirm_threshold

    if confirmed:
        existing = await _find_dedup(
            session, candidate.market_id, candidate.utterance_ts, cooldown_seconds
        )
        if existing is not None:
            log.info("detection_deduped", market_id=candidate.market_id, existing=existing.id)
            return existing, False

    lt = latency or LatencyTrace()
    detection = Detection(
        candidate_id=candidate.id,
        stream_id=candidate.stream_id,
        market_id=candidate.market_id,
        pattern_id=candidate.pattern_id,
        state=DetectionState.CONFIRMED if confirmed else DetectionState.REJECTED,
        utterance_ts=candidate.utterance_ts,
        stage1_transcript=stage1_transcript,
        stage2_transcript=stage2_transcript,
        matched_span=span,
        stage1_score=candidate.stage1_score,
        stage2_score=stage2_score,
        speaker_label=speaker_label,
        speaker_is_expected=speaker_is_expected,
        clip_path=clip_path,
        chunk_capture_ts=lt.chunk_capture_ts,
        stage1_done_ts=lt.stage1_done_ts,
        candidate_ts=lt.candidate_ts,
        stage2_done_ts=lt.stage2_done_ts,
        alert_sent_ts=lt.alert_sent_ts,
    )
    session.add(detection)
    await session.flush()
    log.info(
        "detection_recorded",
        market_id=candidate.market_id,
        state=detection.state.value,
        stage2_score=round(stage2_score, 1),
    )
    return detection, True
