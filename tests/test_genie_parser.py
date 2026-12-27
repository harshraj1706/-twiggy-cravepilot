"""Deterministic English + Hinglish parser tests."""

from __future__ import annotations

from app.genie.parser import parse_request


def test_sample_01_parse() -> None:
    p = parse_request("order something spicy under 300 that arrives in 30 minutes, no peanuts, I am vegetarian")
    assert p.intent == "order"
    assert p.min_spice == 4
    assert p.budget == 300
    assert p.budget_strict_lt is True
    assert p.max_eta_minutes == 30
    assert "peanut" in p.exclude_allergens
    assert p.diet == "veg"


def test_hinglish_parsing() -> None:
    p1 = parse_request("teekha, bina moongfali, bina anda")
    assert p1.is_hinglish is True
    assert p1.min_spice == 4
    assert "peanut" in p1.exclude_allergens
    assert "egg" in p1.exclude_allergens

    p2 = parse_request("do kar do")
    assert p2.intent == "modify_qty"
    assert p2.quantity == 2

    p3 = parse_request("kam teekha")
    assert p3.wants_less_spicy is True

    p4 = parse_request("haan")
    assert p4.is_standalone_yes is True

    p5 = parse_request("nahi")
    assert p5.is_standalone_no is True


def test_edit_beats_approval_and_ambiguity() -> None:
    p1 = parse_request("yes, but change it")
    assert p1.is_standalone_yes is False
    assert p1.has_edit_with_yes is True

    p2 = parse_request("something nice")
    assert p2.intent == "clarify"
    assert p2.is_ambiguous is True

    p3 = parse_request("make it two")
    assert p3.intent == "modify_qty"
    assert p3.quantity == 2

    p4 = parse_request("no sesame please")
    assert "sesame" in p4.unknown_safety_terms
