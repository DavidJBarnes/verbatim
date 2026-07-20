"""Pure fuzzy phrase scanning over a rolling transcript window.

Uses rapidfuzz partial-alignment scoring: each armed variant is aligned against
the (normalized) transcript window, yielding a 0-100 score and the character
span of the best-matching region. Two thresholds classify a hit:

* ``near_miss`` — a console pulse, no stage 2.
* ``candidate`` — triggers stage-2 confirmation.

Because scoring is *partial*, a variant is found even when embedded in a longer
window; because the matcher scans the whole rolling window (not a single chunk),
a phrase split across a chunk boundary is still detected — see the boundary test.
"""

from __future__ import annotations

from dataclasses import dataclass

from rapidfuzz import fuzz
from rapidfuzz.distance import Indel

from verbatim.watchlist.variants import normalize


@dataclass(frozen=True)
class PatternRef:
    """A lightweight reference to an armed match pattern (no ORM dependency)."""

    pattern_id: int
    market_id: int
    variant: str
    phrase: str


@dataclass(frozen=True)
class ScanHit:
    """A single scan result above the near-miss threshold.

    Attributes:
        pattern: The pattern that matched.
        score: rapidfuzz partial-alignment score in ``[0, 100]``.
        span: The matched substring of the (normalized) window text.
        kind: ``"candidate"`` if at/above the candidate threshold, else
            ``"near_miss"``.
    """

    pattern: PatternRef
    score: float
    span: str
    kind: str


def score_variant(variant: str, window_text: str) -> tuple[float, str]:
    """Score ``variant`` against ``window_text`` and return ``(score, span)``.

    Both inputs are assumed already normalized. The span is the region of
    ``window_text`` that best aligns to the variant, recovered via
    ``partial_ratio_alignment``.
    """
    if not variant or not window_text:
        return 0.0, ""
    score = fuzz.partial_ratio(variant, window_text)
    alignment = fuzz.partial_ratio_alignment(variant, window_text)
    span = window_text[alignment.dest_start : alignment.dest_end] if alignment else ""
    return float(score), span


def token_span_score(variant: str, span: str) -> float:
    """Return an Indel-normalized similarity of ``variant`` to a matched ``span``.

    Used at confirmation time to be robust to the span including a few extra
    boundary tokens from partial alignment.
    """
    if not variant or not span:
        return 0.0
    return Indel.normalized_similarity(variant, span) * 100.0


def scan(
    window_text: str,
    patterns: list[PatternRef],
    near_threshold: float,
    candidate_threshold: float,
) -> list[ScanHit]:
    """Scan ``window_text`` against all ``patterns``, returning hits >= near.

    Results are sorted by descending score so the strongest candidate is first.
    """
    norm_window = normalize(window_text)
    hits: list[ScanHit] = []
    for pattern in patterns:
        score, span = score_variant(pattern.variant, norm_window)
        if score >= near_threshold:
            kind = "candidate" if score >= candidate_threshold else "near_miss"
            hits.append(ScanHit(pattern=pattern, score=score, span=span, kind=kind))
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits
