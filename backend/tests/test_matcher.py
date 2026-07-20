"""Tests for the matcher: scanning, chunk-boundary spans, confirm, dedup."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from verbatim.core.models import Candidate, DetectionState, Market, MatchPattern
from verbatim.matcher import service
from verbatim.matcher.scanner import PatternRef, scan, score_variant, token_span_score
from verbatim.stt.latency import LatencyTrace
from verbatim.stt.transcript import RollingTranscript, Word

BASE = datetime(2026, 7, 20, 12, 0, tzinfo=timezone.utc)


def _patterns():
    """Two armed variants for scanning tests."""
    return [
        PatternRef(pattern_id=1, market_id=10, variant="drill baby drill", phrase="Drill baby drill"),
        PatternRef(pattern_id=2, market_id=11, variant="by america", phrase="buy America"),
    ]


def test_score_variant_finds_span():
    """Partial alignment recovers the matched span within a longer window."""
    score, span = score_variant("drill baby drill", "and then he said drill baby drill loudly")
    assert score >= 99
    assert "drill baby drill" in span


def test_score_variant_empty_inputs():
    """Empty variant or window scores zero."""
    assert score_variant("", "abc") == (0.0, "")
    assert score_variant("abc", "") == (0.0, "")


def test_token_span_score():
    """Indel similarity is high for near-identical strings, low otherwise."""
    assert token_span_score("tariff", "tariff") == pytest.approx(100.0)
    assert token_span_score("tariff", "giraffe") < 60
    assert token_span_score("", "x") == 0.0


def test_scan_classifies_candidate_and_near_miss():
    """Scores map to candidate vs near-miss by threshold."""
    hits = scan(
        "he promised to drill baby drill today",
        _patterns(),
        near_threshold=70,
        candidate_threshold=85,
    )
    assert hits
    top = hits[0]
    assert top.pattern.pattern_id == 1
    assert top.kind == "candidate"


def test_scan_below_threshold_returns_nothing():
    """Unrelated text produces no hits."""
    hits = scan("the weather is nice", _patterns(), near_threshold=80, candidate_threshold=90)
    assert hits == []


def test_scan_boundary_spanning_phrase():
    """A phrase split across two chunks is found via the rolling window.

    The overlap + 60s window guarantee the phrase's words sit contiguously in
    the transcript text, so partial scanning matches it even though no single
    chunk contained the whole phrase.
    """
    rt = RollingTranscript(window_seconds=60.0)
    # chunk 1 ends mid-phrase: "... drill baby"
    rt.add_words([Word("we", 0.0, 0.3), Word("will", 0.4, 0.7), Word("drill", 0.8, 1.1), Word("baby", 1.2, 1.5)])
    # chunk 2 begins with the overlap ("baby") + completes the phrase
    rt.add_words([Word("baby", 1.25, 1.5), Word("drill", 1.6, 1.9), Word("today", 2.0, 2.3)])

    hits = scan(rt.text, _patterns(), near_threshold=80, candidate_threshold=90)
    assert hits[0].pattern.pattern_id == 1
    assert hits[0].kind == "candidate"
    assert "drill baby drill" in hits[0].span


@pytest.mark.asyncio
async def test_record_hits_persists_candidates(session):
    """Scan hits are stored as candidate rows with the is_candidate flag."""
    hits = scan("drill baby drill now", _patterns(), near_threshold=70, candidate_threshold=85)
    rows = await service.record_hits(session, stream_id=1, hits=hits, utterance_ts=BASE)
    assert rows
    assert rows[0].is_candidate is True
    assert rows[0].matched_text


async def _seed_candidate(session, *, variant="drill baby drill", score=95.0, ts=BASE):
    """Create a market, pattern, and candidate to confirm against."""
    market = Market(ticker="MK", title="say drill", raw_rules="r")
    session.add(market)
    await session.flush()
    pattern = MatchPattern(
        market_id=market.id, phrase="Drill baby drill", variant=variant,
        variant_kind="normalized",
    )
    session.add(pattern)
    await session.flush()
    candidate = Candidate(
        stream_id=1, market_id=market.id, pattern_id=pattern.id,
        utterance_ts=ts, stage1_score=score, matched_text="drill baby drill",
    )
    session.add(candidate)
    await session.flush()
    return market, pattern, candidate


@pytest.mark.asyncio
async def test_confirm_creates_confirmed_detection(session):
    """A strong stage-2 match confirms and persists latency + span."""
    _, _, cand = await _seed_candidate(session)
    lt = LatencyTrace(
        chunk_capture_ts=BASE,
        stage1_done_ts=BASE + timedelta(milliseconds=700),
        candidate_ts=BASE + timedelta(milliseconds=750),
        stage2_done_ts=BASE + timedelta(milliseconds=1500),
        alert_sent_ts=BASE + timedelta(milliseconds=1650),
    )
    det, created = await service.confirm(
        session, cand,
        stage1_transcript="drill baby drill",
        stage2_transcript="he said drill baby drill clearly",
        confirm_threshold=90, cooldown_seconds=120,
        latency=lt, speaker_label="SPEAKER_00", speaker_is_expected=None,
        clip_path="/clips/x.wav",
    )
    assert created is True
    assert det.state is DetectionState.CONFIRMED
    assert det.stage2_score >= 90
    assert det.clip_path == "/clips/x.wav"
    assert det.alert_sent_ts == lt.alert_sent_ts


@pytest.mark.asyncio
async def test_confirm_rejects_weak_match(session):
    """A weak stage-2 match is persisted as rejected (false-positive dataset)."""
    _, _, cand = await _seed_candidate(session)
    det, created = await service.confirm(
        session, cand,
        stage1_transcript="drill baby drill",
        stage2_transcript="totally unrelated words about the weather",
        confirm_threshold=90, cooldown_seconds=120,
    )
    assert created is True
    assert det.state is DetectionState.REJECTED


@pytest.mark.asyncio
async def test_confirm_dedups_within_cooldown(session):
    """A second confirmation within cooldown attaches to the existing detection."""
    market, pattern, cand1 = await _seed_candidate(session, ts=BASE)
    det1, created1 = await service.confirm(
        session, cand1,
        stage1_transcript="drill baby drill", stage2_transcript="drill baby drill",
        confirm_threshold=90, cooldown_seconds=120,
    )
    assert created1 is True

    # a repeat 30s later, same market
    cand2 = Candidate(
        stream_id=1, market_id=market.id, pattern_id=pattern.id,
        utterance_ts=BASE + timedelta(seconds=30), stage1_score=96, matched_text="drill baby drill",
    )
    session.add(cand2)
    await session.flush()
    det2, created2 = await service.confirm(
        session, cand2,
        stage1_transcript="drill baby drill", stage2_transcript="drill baby drill",
        confirm_threshold=90, cooldown_seconds=120,
    )
    assert created2 is False
    assert det2.id == det1.id


@pytest.mark.asyncio
async def test_confirm_fetches_variant_when_omitted(session):
    """When variant is not passed, it is loaded from the candidate's pattern."""
    _, _, cand = await _seed_candidate(session)
    det, _ = await service.confirm(
        session, cand,
        stage1_transcript="drill baby drill", stage2_transcript="drill baby drill",
        confirm_threshold=90, cooldown_seconds=120, variant=None,
    )
    assert det.state is DetectionState.CONFIRMED


@pytest.mark.asyncio
async def test_confirm_with_explicit_variant(session):
    """Passing an explicit variant skips the pattern lookup."""
    _, _, cand = await _seed_candidate(session)
    det, _ = await service.confirm(
        session, cand,
        stage1_transcript="drill baby drill", stage2_transcript="drill baby drill",
        confirm_threshold=90, cooldown_seconds=120, variant="drill baby drill",
    )
    assert det.state is DetectionState.CONFIRMED


@pytest.mark.asyncio
async def test_confirm_missing_pattern_variant(session):
    """A candidate whose pattern is gone scores against an empty variant."""
    _, _, cand = await _seed_candidate(session)
    cand.pattern_id = 999999  # dangling
    det, _ = await service.confirm(
        session, cand,
        stage1_transcript="x", stage2_transcript="y",
        confirm_threshold=90, cooldown_seconds=120,
    )
    assert det.state is DetectionState.REJECTED
