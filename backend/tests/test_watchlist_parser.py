"""Tests for the Anthropic rules parser (network fully mocked)."""

from __future__ import annotations

from types import SimpleNamespace

from verbatim.core.models import ParseStatus
from verbatim.watchlist.parser import AnthropicRulesParser


class FakeAnthropic:
    """Fake Anthropic client returning queued text replies in order."""

    def __init__(self, replies: list[str]):
        """Store queued replies and expose a ``messages.create`` surface."""
        self._replies = replies
        self.calls: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        """Return the next queued reply wrapped like the real SDK."""
        self.calls.append(kwargs)
        text = self._replies.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(text=text)])


def test_parse_success():
    """A well-formed JSON reply validates into ParsedRules."""
    reply = (
        '{"phrases": ["drill baby drill", "tariff"], "speaker": "President", '
        '"venue_constraints": null, "deadline_utc": "2026-12-31T23:59:59Z", '
        '"notes": null}'
    )
    parser = AnthropicRulesParser(FakeAnthropic([reply]))
    result = parser.parse("Resolves yes if the President says ...")
    assert result.status is ParseStatus.PARSED
    assert result.parsed.phrases == ["drill baby drill", "tariff"]
    assert result.parsed.speaker == "President"
    assert result.parsed.deadline_utc.year == 2026


def test_parse_tolerates_markdown_fences():
    """JSON wrapped in prose/fences is still extracted."""
    reply = 'Sure!\n```json\n{"phrases": ["hello"], "speaker": null}\n```\n'
    parser = AnthropicRulesParser(FakeAnthropic([reply]))
    result = parser.parse("rules")
    assert result.status is ParseStatus.PARSED
    assert result.parsed.phrases == ["hello"]


def test_parse_retries_once_then_succeeds():
    """A first bad reply triggers exactly one retry."""
    parser = AnthropicRulesParser(FakeAnthropic(["not json at all", '{"phrases": ["x"]}']))
    result = parser.parse("rules")
    assert result.status is ParseStatus.PARSED
    assert result.parsed.phrases == ["x"]
    assert len(parser._client.calls) == 2


def test_parse_two_failures_needs_review():
    """Two invalid replies mark the market needs_review, not a guess."""
    parser = AnthropicRulesParser(FakeAnthropic(["garbage", "still {bad json"]))
    result = parser.parse("rules")
    assert result.status is ParseStatus.NEEDS_REVIEW
    assert result.parsed is None


def test_parse_schema_violation_needs_review():
    """Valid JSON that violates the schema also lands in needs_review."""
    parser = AnthropicRulesParser(
        FakeAnthropic(['{"phrases": "notalist"}', '{"phrases": 5}'])
    )
    result = parser.parse("rules")
    assert result.status is ParseStatus.NEEDS_REVIEW


def test_parse_raw_mode_without_client():
    """No client → raw-rules mode, no extraction."""
    parser = AnthropicRulesParser(client=None)
    assert parser.available is False
    result = parser.parse("rules")
    assert result.status is ParseStatus.RAW_RULES
    assert result.parsed is None


def test_build_parser_no_key(monkeypatch):
    """Without an API key, build_parser returns a raw-mode parser."""
    from verbatim.watchlist import parser as pmod

    monkeypatch.setattr(pmod.settings, "anthropic_api_key", None)
    assert pmod.build_parser().available is False


def test_build_parser_with_key(monkeypatch):
    """With a key, build_parser wires a real Anthropic client (import mocked)."""
    import sys

    from verbatim.watchlist import parser as pmod

    fake_module = SimpleNamespace(Anthropic=lambda api_key: SimpleNamespace(key=api_key))
    monkeypatch.setitem(sys.modules, "anthropic", fake_module)
    monkeypatch.setattr(pmod.settings, "anthropic_api_key", "sk-test")
    built = pmod.build_parser()
    assert built.available is True
