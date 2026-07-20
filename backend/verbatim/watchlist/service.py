"""Watchlist service: discover mention markets, parse rules, manage patterns.

Ties together Kalshi discovery, the Anthropic rules parser, and deterministic
variant expansion, persisting everything to Postgres. Exposes:

* :func:`discover_markets` — page through Kalshi markets, keep mention-type ones.
* :func:`ingest_market` — upsert a market, parse its rules, (re)build patterns.
* :func:`refresh_once` — one full discovery+parse cycle.
* :func:`disarm_passed_deadlines` — auto-disarm markets past their deadline.

Manual pattern editing lives in the API layer, which calls the small helpers
here (:func:`add_manual_pattern`, :func:`set_pattern_active`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from verbatim.core.logging import get_logger
from verbatim.core.models import Market, MatchPattern, ParseStatus
from verbatim.watchlist.parser import AnthropicRulesParser, ParsedRules
from verbatim.watchlist.variants import expand_phrase

log = get_logger("verbatim.watchlist.service")


def is_mention_market(market: dict[str, Any], query: str) -> bool:
    """Heuristic: does a Kalshi market look like a 'say/mention' market?

    Matches the configurable discovery ``query`` (default ``"say"``) or the word
    "mention" against the title/subtitle/rules, case-insensitively.
    """
    haystack = " ".join(
        str(market.get(k, ""))
        for k in ("title", "subtitle", "yes_sub_title", "rules_primary", "rules_secondary")
    ).lower()
    return query.lower() in haystack or "mention" in haystack


async def discover_markets(client: Any, query: str) -> list[dict[str, Any]]:
    """Page through open Kalshi markets and return mention-type candidates.

    Args:
        client: A :class:`~verbatim.core.kalshi.KalshiClient` (or compatible).
        query: Discovery keyword to filter titles/rules.
    """
    found: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        page = await client.get_markets(status="open", limit=100, cursor=cursor)
        for market in page.get("markets", []):
            if is_mention_market(market, query):
                found.append(market)
        cursor = page.get("cursor")
        if not cursor:
            break
    log.info("discovery_complete", candidates=len(found))
    return found


def _raw_rules_text(market: dict[str, Any]) -> str:
    """Concatenate the rules fields Kalshi provides into one text blob."""
    primary = market.get("rules_primary", "") or ""
    secondary = market.get("rules_secondary", "") or ""
    return "\n".join(p for p in (primary, secondary) if p).strip() or market.get("title", "")


async def _rebuild_patterns(
    session: AsyncSession, market: Market, phrases: list[str]
) -> int:
    """Deactivate old auto patterns and insert freshly expanded variants.

    Manual patterns are preserved. Returns the number of variants created.
    Version bumps monotonically so history stays auditable.
    """
    existing = (
        await session.execute(
            select(MatchPattern).where(MatchPattern.market_id == market.id)
        )
    ).scalars().all()
    max_version = max((p.version for p in existing), default=0)
    for p in existing:
        if not p.manual and p.active:
            p.active = False
    new_version = max_version + 1

    created = 0
    for phrase in phrases:
        for variant in expand_phrase(phrase):
            session.add(
                MatchPattern(
                    market_id=market.id,
                    phrase=phrase,
                    variant=variant.text,
                    variant_kind=variant.kind,
                    version=new_version,
                    active=True,
                    manual=False,
                )
            )
            created += 1
    return created


async def ingest_market(
    session: AsyncSession, parser: AnthropicRulesParser, raw: dict[str, Any]
) -> Market:
    """Upsert a discovered market, parse its rules, and rebuild patterns.

    Idempotent per ticker: an existing market's rules and patterns are refreshed.
    """
    ticker = raw["ticker"]
    market = (
        await session.execute(select(Market).where(Market.ticker == ticker))
    ).scalar_one_or_none()
    rules_text = _raw_rules_text(raw)

    if market is None:
        market = Market(ticker=ticker, title=raw.get("title", ticker), raw_rules=rules_text)
        session.add(market)
        await session.flush()
    else:
        market.raw_rules = rules_text
        market.title = raw.get("title", market.title)

    market.event_ticker = raw.get("event_ticker")
    market.series_ticker = raw.get("series_ticker")

    result = parser.parse(rules_text)
    market.parse_status = result.status
    if result.parsed is not None:
        _apply_parsed(market, result.parsed)
        await _rebuild_patterns(session, market, result.parsed.phrases)
    await session.flush()
    log.info("market_ingested", ticker=ticker, status=market.parse_status.value)
    return market


def _apply_parsed(market: Market, parsed: ParsedRules) -> None:
    """Copy parsed fields onto the market row."""
    market.parsed = parsed.model_dump(mode="json")
    market.speaker = parsed.speaker
    market.deadline_utc = parsed.deadline_utc


async def refresh_once(
    session: AsyncSession, client: Any, parser: AnthropicRulesParser, query: str
) -> list[Market]:
    """Run one discovery+parse cycle and return the ingested markets."""
    candidates = await discover_markets(client, query)
    markets = [await ingest_market(session, parser, raw) for raw in candidates]
    await disarm_passed_deadlines(session)
    return markets


async def disarm_passed_deadlines(
    session: AsyncSession, now: datetime | None = None
) -> int:
    """Disarm every armed market whose deadline has passed. Returns count."""
    now = now or datetime.now(tz=timezone.utc)
    rows = (
        await session.execute(select(Market).where(Market.armed.is_(True)))
    ).scalars().all()
    disarmed = 0
    for m in rows:
        if m.deadline_utc is not None and m.deadline_utc <= now:
            m.armed = False
            disarmed += 1
    if disarmed:
        log.info("deadlines_disarmed", count=disarmed)
    return disarmed


async def add_manual_pattern(
    session: AsyncSession, market_id: int, phrase: str
) -> list[MatchPattern]:
    """Add manual (human-authored) variants for a phrase to a market.

    Manual patterns survive automatic rebuilds so operator fixes are sticky.
    """
    market = await session.get(Market, market_id)
    if market is None:
        raise ValueError(f"market {market_id} not found")
    created: list[MatchPattern] = []
    for variant in expand_phrase(phrase):
        pattern = MatchPattern(
            market_id=market_id,
            phrase=phrase,
            variant=variant.text,
            variant_kind=variant.kind,
            version=1,
            active=True,
            manual=True,
        )
        session.add(pattern)
        created.append(pattern)
    await session.flush()
    return created


async def set_pattern_active(
    session: AsyncSession, pattern_id: int, active: bool
) -> MatchPattern:
    """Enable or disable a single pattern (manual console override)."""
    pattern = await session.get(MatchPattern, pattern_id)
    if pattern is None:
        raise ValueError(f"pattern {pattern_id} not found")
    pattern.active = active
    await session.flush()
    return pattern


async def set_market_armed(
    session: AsyncSession, market_id: int, armed: bool
) -> Market:
    """Arm or disarm a market; arming a needs_review market is allowed but logged."""
    market = await session.get(Market, market_id)
    if market is None:
        raise ValueError(f"market {market_id} not found")
    if armed and market.parse_status is ParseStatus.NEEDS_REVIEW:
        log.warning("arming_needs_review_market", ticker=market.ticker)
    market.armed = armed
    await session.flush()
    return market
