"""Tests for the watchlist service: discovery, ingest, patterns, arming."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from verbatim.core.models import Market, MatchPattern, ParseStatus
from verbatim.watchlist import service
from verbatim.watchlist.parser import AnthropicRulesParser, ParsedRules, ParseResult


class FakeKalshi:
    """Fake Kalshi client returning paginated market pages."""

    def __init__(self, pages: list[dict]):
        """Store queued pages returned from successive get_markets calls."""
        self._pages = pages

    async def get_markets(self, status="open", limit=100, cursor=None):
        """Return the next queued page."""
        return self._pages.pop(0)


class StubParser(AnthropicRulesParser):
    """Parser stub returning a fixed ParseResult without any network."""

    def __init__(self, result: ParseResult):
        """Store the canned result and mark the parser available."""
        super().__init__(client=object())
        self._result = result

    def parse(self, rules_text: str) -> ParseResult:
        """Return the canned result."""
        return self._result


def test_is_mention_market():
    """The heuristic matches say/mention markets and rejects others."""
    assert service.is_mention_market({"title": "Will he say tariff?"}, "say")
    assert service.is_mention_market({"rules_primary": "counts each mention"}, "say")
    assert not service.is_mention_market({"title": "Who wins the election?"}, "say")


@pytest.mark.asyncio
async def test_discover_markets_paginates():
    """Discovery follows cursors and filters to mention markets."""
    client = FakeKalshi(
        [
            {"markets": [{"ticker": "A", "title": "Will he say X"}], "cursor": "c1"},
            {"markets": [{"ticker": "B", "title": "election winner"}], "cursor": None},
        ]
    )
    found = await service.discover_markets(client, "say")
    assert [m["ticker"] for m in found] == ["A"]


@pytest.mark.asyncio
async def test_ingest_market_creates_and_expands_patterns(session):
    """Ingest creates a market, applies parsed rules, and builds variants."""
    parsed = ParsedRules(
        phrases=["drill baby drill", "buy America"],
        speaker="President",
        deadline_utc=datetime(2026, 12, 31, tzinfo=timezone.utc),
    )
    parser = StubParser(ParseResult(ParseStatus.PARSED, parsed))
    raw = {"ticker": "PREZ-DRILL", "title": "Will he say drill?", "rules_primary": "..."}

    market = await service.ingest_market(session, parser, raw)
    await session.commit()

    assert market.parse_status is ParseStatus.PARSED
    assert market.speaker == "President"
    patterns = (
        await session.execute(select(MatchPattern).where(MatchPattern.market_id == market.id))
    ).scalars().all()
    variant_texts = {p.variant for p in patterns}
    assert "drill baby drill" in variant_texts
    assert "by america" in variant_texts  # homophone expansion


@pytest.mark.asyncio
async def test_ingest_market_idempotent_rebuilds(session):
    """Re-ingesting deactivates old auto patterns and bumps version."""
    parser = StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["one phrase"])))
    raw = {"ticker": "T1", "title": "say one phrase", "rules_primary": "r"}
    m1 = await service.ingest_market(session, parser, raw)
    await session.flush()
    v1 = (await session.execute(select(MatchPattern).where(MatchPattern.market_id == m1.id))).scalars().all()
    assert all(p.active for p in v1)

    # second ingest with a different phrase set
    parser2 = StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["different"])))
    await service.ingest_market(session, parser2, raw)
    await session.flush()
    all_patterns = (await session.execute(select(MatchPattern).where(MatchPattern.market_id == m1.id))).scalars().all()
    active = [p for p in all_patterns if p.active]
    assert {p.variant for p in active} == {"different"}
    assert max(p.version for p in all_patterns) == 2


@pytest.mark.asyncio
async def test_ingest_needs_review_no_patterns(session):
    """A needs_review parse stores the market without patterns."""
    parser = StubParser(ParseResult(ParseStatus.NEEDS_REVIEW, None))
    raw = {"ticker": "NR", "title": "confusing say market", "rules_primary": "?"}
    market = await service.ingest_market(session, parser, raw)
    await session.flush()
    patterns = (await session.execute(select(MatchPattern).where(MatchPattern.market_id == market.id))).scalars().all()
    assert market.parse_status is ParseStatus.NEEDS_REVIEW
    assert patterns == []


@pytest.mark.asyncio
async def test_disarm_passed_deadlines(session):
    """Armed markets past deadline are disarmed; future ones stay armed."""
    past = Market(ticker="P", title="t", raw_rules="r", armed=True,
                  deadline_utc=datetime.now(tz=timezone.utc) - timedelta(hours=1))
    future = Market(ticker="F", title="t", raw_rules="r", armed=True,
                    deadline_utc=datetime.now(tz=timezone.utc) + timedelta(hours=1))
    session.add_all([past, future])
    await session.flush()
    n = await service.disarm_passed_deadlines(session)
    assert n == 1
    assert past.armed is False
    assert future.armed is True


@pytest.mark.asyncio
async def test_manual_pattern_survives_rebuild(session):
    """Manual patterns are preserved when auto patterns are rebuilt."""
    parser = StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["auto phrase"])))
    m = await service.ingest_market(session, parser, {"ticker": "M", "title": "say", "rules_primary": "r"})
    await session.flush()
    await service.add_manual_pattern(session, m.id, "manual phrase")
    await session.flush()

    # rebuild
    await service.ingest_market(session, StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["new auto"]))), {"ticker": "M", "title": "say", "rules_primary": "r"})
    await session.flush()
    active = (await session.execute(select(MatchPattern).where(MatchPattern.market_id == m.id, MatchPattern.active.is_(True)))).scalars().all()
    texts = {p.variant for p in active}
    assert "manual phrase" in texts
    assert "new auto" in texts
    assert "auto phrase" not in texts


@pytest.mark.asyncio
async def test_set_pattern_active_and_missing(session):
    """Toggling a pattern works; missing ids raise."""
    parser = StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["x"])))
    m = await service.ingest_market(session, parser, {"ticker": "S", "title": "say", "rules_primary": "r"})
    await session.flush()
    p = (await session.execute(select(MatchPattern).where(MatchPattern.market_id == m.id))).scalars().first()
    updated = await service.set_pattern_active(session, p.id, False)
    assert updated.active is False
    with pytest.raises(ValueError):
        await service.set_pattern_active(session, 999999, True)


@pytest.mark.asyncio
async def test_set_market_armed_and_missing(session):
    """Arming toggles the flag; needs_review arming is allowed but logged."""
    m = Market(ticker="A1", title="t", raw_rules="r", parse_status=ParseStatus.NEEDS_REVIEW)
    session.add(m)
    await session.flush()
    armed = await service.set_market_armed(session, m.id, True)
    assert armed.armed is True
    # disarming (condition False branch) works without warning
    disarmed = await service.set_market_armed(session, m.id, False)
    assert disarmed.armed is False
    with pytest.raises(ValueError):
        await service.set_market_armed(session, 424242, True)


@pytest.mark.asyncio
async def test_add_manual_pattern_missing_market(session):
    """Adding a manual pattern to a missing market raises."""
    with pytest.raises(ValueError):
        await service.add_manual_pattern(session, 999, "x")


@pytest.mark.asyncio
async def test_refresh_once_end_to_end(session):
    """refresh_once discovers, ingests, and returns markets."""
    client = FakeKalshi([{"markets": [{"ticker": "R1", "title": "will he say hi", "rules_primary": "say hi"}], "cursor": None}])
    parser = StubParser(ParseResult(ParseStatus.PARSED, ParsedRules(phrases=["hi"])))
    markets = await service.refresh_once(session, client, parser, "say")
    assert len(markets) == 1
    assert markets[0].ticker == "R1"
