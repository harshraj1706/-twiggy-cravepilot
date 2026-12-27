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


def test_phase6_conversation_regressions() -> None:
    p_jain = parse_request("Actually make it Jain.")
    assert p_jain.intent == "swap" and p_jain.diet == "jain"

    p_hi = parse_request("Mujhe 300 rupaye ke andar kuch spicy veg khana chahiye, peanut nahi hona chahiye.")
    assert p_hi.budget == 300 and p_hi.budget_strict_lt is True
    assert p_hi.diet == "veg" and p_hi.min_spice == 4
    assert "peanut" in p_hi.exclude_allergens

    p_usual = parse_request("Kal wala usual order kar do.")
    assert p_usual.intent == "repeat_usual"

    p_fast = parse_request("Show me the fastest available Jain meal.")
    assert p_fast.diet == "jain" and p_fast.sort_by == "eta" and not p_fast.is_ambiguous

    p_qty = parse_request("Order eight portions.")
    assert p_qty.quantity == 8 and p_qty.intent == "modify_qty"

    p_clear = parse_request("Remove everything from my cart.")
    assert p_clear.intent == "clear_cart"

    p_alt = parse_request("Show me other options.")
    assert p_alt.intent == "show_alternatives"

    p_why = parse_request("Why did you recommend this dish?")
    assert p_why.intent == "explain_recommendation"

    p_no = parse_request("No, don't place the order.")
    assert p_no.is_standalone_no is True and p_no.intent == "reject"


def test_budget_vs_duration_unit_aware_parsing() -> None:
    p1 = parse_request("under 30 minutes")
    assert p1.budget is None and p1.max_eta_minutes == 30

    p2 = parse_request("within 25 mins")
    assert p2.budget is None and p2.max_eta_minutes == 25

    p3 = parse_request("under ₹300 in 30 minutes")
    assert p3.budget == 300 and p3.budget_strict_lt is True and p3.max_eta_minutes == 30

    p4 = parse_request("under 30 minutes and under ₹300")
    assert p4.budget == 300 and p4.budget_strict_lt is True and p4.max_eta_minutes == 30

    p5 = parse_request("30 minute ke andar 300 rupaye tak")
    assert p5.budget == 300 and p5.budget_strict_lt is False and p5.max_eta_minutes == 30

    p6 = parse_request("Order 2 portions under ₹500")
    assert p6.quantity == 2 and p6.budget == 500 and p6.budget_strict_lt is True

    p7 = parse_request("Rating above 4.5 under ₹300")
    assert p7.budget == 300 and p7.budget_strict_lt is True

    p8 = parse_request("under ₹300")
    p9 = parse_request("up to ₹300")
    assert p8.budget == 300 and p8.budget_strict_lt is True
    assert p9.budget == 300 and p9.budget_strict_lt is False
