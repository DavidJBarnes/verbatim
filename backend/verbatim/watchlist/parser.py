"""Rules parser: turn a Kalshi market's raw rules text into structured patterns.

Uses the Anthropic API (``claude-sonnet-4-6``, temperature 0) to extract the
exact qualifying phrases, speaker, venue constraints, and deadline. The model is
prompted for JSON-only output which is validated against :class:`ParsedRules`.
On validation failure the parse is retried once; a second failure marks the
market ``needs_review`` rather than guessing.

If no ``ANTHROPIC_API_KEY`` is configured the parser runs in *raw-rules* mode:
it performs no extraction and returns a ``raw_rules`` status so the market is
surfaced in the console for manual pattern entry.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from verbatim.core.config import settings
from verbatim.core.logging import get_logger
from verbatim.core.models import ParseStatus

log = get_logger("verbatim.watchlist.parser")

SYSTEM_PROMPT = (
    "You extract the settlement criteria of a Kalshi 'mention market' from its "
    "rules text. A mention market resolves YES if a specified speaker says a "
    "specific phrase (or one of several phrases) within a venue/time constraint. "
    "Return ONLY a single JSON object, no prose, no markdown fences, matching:\n"
    '{"phrases": [string, ...],  // exact qualifying strings a human would say\n'
    ' "speaker": string|null,     // who must say it\n'
    ' "venue_constraints": string|null,  // where/context, if any\n'
    ' "deadline_utc": string|null,       // ISO-8601 UTC, if a deadline is stated\n'
    ' "notes": string|null}       // anything ambiguous a reviewer should see\n'
    "Extract phrases verbatim as spoken words; do not invent phrases not implied "
    "by the rules. If you cannot find any qualifying phrase, return an empty "
    "phrases array."
)


class ParsedRules(BaseModel):
    """Strict schema for the parsed rules JSON returned by the model."""

    phrases: list[str] = Field(default_factory=list)
    speaker: str | None = None
    venue_constraints: str | None = None
    deadline_utc: datetime | None = None
    notes: str | None = None


@dataclass
class ParseResult:
    """Outcome of a rules parse.

    Attributes:
        status: The resulting :class:`ParseStatus`.
        parsed: The validated rules, or ``None`` for needs_review/raw_rules.
    """

    status: ParseStatus
    parsed: ParsedRules | None


class AnthropicRulesParser:
    """Parses market rules via an injected Anthropic-style client.

    The ``client`` is expected to expose ``messages.create(...)`` returning an
    object whose ``.content[0].text`` holds the model's reply, matching the
    ``anthropic`` SDK. Injecting it keeps the network fully mockable in tests.
    """

    def __init__(self, client: Any | None = None) -> None:
        """Store the injected client (``None`` selects raw-rules mode)."""
        self._client = client

    @property
    def available(self) -> bool:
        """Whether extraction is possible (a client is configured)."""
        return self._client is not None

    def _call_model(self, rules_text: str) -> str:
        """Call the model once and return the raw text reply."""
        resp = self._client.messages.create(
            model=settings.anthropic_model,
            max_tokens=settings.anthropic_max_tokens,
            temperature=0,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": rules_text}],
        )
        return resp.content[0].text

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        """Pull the first JSON object out of a model reply (tolerates fences)."""
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end < start:
            raise ValueError("no JSON object in model reply")
        return json.loads(text[start : end + 1])

    def parse(self, rules_text: str) -> ParseResult:
        """Parse ``rules_text`` into structured rules.

        Retries once on any parse/validation error, then marks needs_review.
        Returns a raw-rules result when no client is configured.
        """
        if not self.available:
            log.info("parser_raw_mode")
            return ParseResult(ParseStatus.RAW_RULES, None)

        last_error: Exception | None = None
        for attempt in (1, 2):
            try:
                raw = self._call_model(rules_text)
                data = self._extract_json(raw)
                parsed = ParsedRules.model_validate(data)
                return ParseResult(ParseStatus.PARSED, parsed)
            except (ValueError, ValidationError, json.JSONDecodeError) as exc:
                last_error = exc
                log.warning("parser_attempt_failed", attempt=attempt, error=str(exc))
        log.warning("parser_needs_review", error=str(last_error))
        return ParseResult(ParseStatus.NEEDS_REVIEW, None)


def build_parser() -> AnthropicRulesParser:
    """Construct the parser, wiring the real Anthropic client if a key exists."""
    if not settings.anthropic_api_key:
        return AnthropicRulesParser(client=None)
    from anthropic import Anthropic

    return AnthropicRulesParser(client=Anthropic(api_key=settings.anthropic_api_key))
