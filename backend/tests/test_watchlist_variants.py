"""Tests for deterministic variant expansion."""

from __future__ import annotations

from verbatim.watchlist.variants import (
    expand_phrase,
    normalize,
    numbers_to_words,
    spell_number,
)


def test_normalize_strips_punct_and_case():
    """Normalization lower-cases, removes punctuation, collapses whitespace."""
    assert normalize("Drill,  Baby!  DRILL?") == "drill baby drill"


def test_spell_number_basic():
    """Integer spelling covers ones, tens, hundreds, thousands, millions."""
    assert spell_number(0) == "zero"
    assert spell_number(5) == "five"
    assert spell_number(21) == "twenty one"
    assert spell_number(100) == "one hundred"
    assert spell_number(305) == "three hundred five"
    assert spell_number(1000) == "one thousand"
    assert spell_number(1_500_000) == "one million five hundred thousand"


def test_numbers_to_words_currency():
    """Dollar amounts are spoken with dollars/cents."""
    assert numbers_to_words("$5") == "five dollars"
    assert numbers_to_words("$1") == "one dollar"
    assert numbers_to_words("$1.50") == "one dollar and fifty cents"
    assert numbers_to_words("$2.01") == "two dollars and one cent"
    assert numbers_to_words("$5.00") == "five dollars"  # zero cents omitted


def test_numbers_to_words_year_style():
    """Four-digit numbers spell year-style; others plainly."""
    assert numbers_to_words("in 2024") == "in twenty twenty four"
    assert numbers_to_words("year 2000") == "year twenty hundred"
    assert numbers_to_words("2005") == "twenty oh five"
    assert numbers_to_words("2011") == "twenty eleven"
    assert numbers_to_words("42 percent") == "forty two percent"


def test_expand_phrase_includes_normalized_first():
    """The canonical normalized form is always the first variant."""
    variants = expand_phrase("Tariff!")
    assert variants[0].text == "tariff"
    assert variants[0].kind == "normalized"


def test_expand_phrase_homophones():
    """Homophone table produces swapped variants."""
    texts = {v.text for v in expand_phrase("buy America")}
    assert "buy america" in texts
    assert "by america" in texts
    assert "bye america" in texts


def test_expand_phrase_numbers_variant():
    """A phrase with a number yields a spoken-number variant."""
    kinds = {v.kind for v in expand_phrase("give me $5")}
    texts = {v.text for v in expand_phrase("give me $5")}
    assert "numbers_to_words" in kinds
    assert "give me five dollars" in texts


def test_expand_phrase_dedups():
    """Variants with no numbers/homophones do not duplicate the normalized form."""
    variants = expand_phrase("hello world")
    assert len(variants) == 1
    assert variants[0].text == "hello world"
