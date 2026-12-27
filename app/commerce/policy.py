"""Server-side commerce policy checks: diet, allergens, availability, money, Haversine ETA, and ranking."""

from __future__ import annotations

import math
import re
from typing import Any

from app.commerce.errors import CommerceError
from app.config import ALLERGEN_LABELS, DIETS

EARTH_RADIUS_KM = 6371.0
AVG_SPEED_KMPH = 20.0

# Diet strictness ordering for intersection (never expand saved permissions!)
# Allowed dish veg_type sets:
DIET_ALLOWED_VEG_TYPES: dict[str, frozenset[str]] = {
    "jain": frozenset({"veg"}),
    "veg": frozenset({"veg"}),
    "eggetarian": frozenset({"veg", "egg"}),
    "nonveg": frozenset({"veg", "egg", "nonveg"}),
}

DIET_ALIASES: dict[str, str] = {
    "veg": "veg",
    "vegetarian": "veg",
    "pure veg": "veg",
    "shakahari": "veg",
    "jain": "jain",
    "egg": "eggetarian",
    "eggetarian": "eggetarian",
    "ovo": "eggetarian",
    "nonveg": "nonveg",
    "non-veg": "nonveg",
    "non veg": "nonveg",
    "nonvegetarian": "nonveg",
    "non-vegetarian": "nonveg",
    "all": "nonveg",
}

ALLERGEN_ALIASES: dict[str, str] = {
    # dairy
    "dairy": "dairy",
    "milk": "dairy",
    "lactose": "dairy",
    "butter": "dairy",
    "ghee": "dairy",
    "cream": "dairy",
    "cheese": "dairy",
    "paneer": "dairy",
    "curd": "dairy",
    "yogurt": "dairy",
    "doodh": "dairy",
    "dahi": "dairy",
    # egg
    "egg": "egg",
    "eggs": "egg",
    "anda": "egg",
    "ande": "egg",
    "eggwhite": "egg",
    # gluten
    "gluten": "gluten",
    "wheat": "gluten",
    "maida": "gluten",
    "atta": "gluten",
    "barley": "gluten",
    "rye": "gluten",
    # peanut
    "peanut": "peanut",
    "peanuts": "peanut",
    "groundnut": "peanut",
    "groundnuts": "peanut",
    "moongfali": "peanut",
    "mungfali": "peanut",
    "singdana": "peanut",
    # shellfish
    "shellfish": "shellfish",
    "prawn": "shellfish",
    "prawns": "shellfish",
    "shrimp": "shellfish",
    "crab": "shellfish",
    "lobster": "shellfish",
    "jhinga": "shellfish",
    # soy
    "soy": "soy",
    "soya": "soy",
    "soybean": "soy",
    "soybeans": "soy",
    "soy sauce": "soy",
    "tofu": "soy",
    # tree_nut
    "tree_nut": "tree_nut",
    "tree nut": "tree_nut",
    "tree nuts": "tree_nut",
    "treenut": "tree_nut",
    "treenuts": "tree_nut",
    "nut": "tree_nut",
    "nuts": "tree_nut",
    "almond": "tree_nut",
    "almonds": "tree_nut",
    "cashew": "tree_nut",
    "cashews": "tree_nut",
    "kaju": "tree_nut",
    "walnut": "tree_nut",
    "walnuts": "tree_nut",
    "pistachio": "tree_nut",
    "pistachios": "tree_nut",
    "pista": "tree_nut",
    "badam": "tree_nut",
}

DESSERT_KEYWORDS = frozenset({
    "brownie",
    "custard",
    "gulab",
    "jamun",
    "chikki",
    "rasmalai",
    "dessert",
    "sweet",
    "halwa",
    "kheer",
    "cake",
    "pastry",
    "ice cream",
    "kulfi",
    "jalebi",
    "ladoo",
    "payasam",
    "mousse",
    "tiramisu",
})

CANONICAL_CUISINES = {
    "biryani": "Biryani",
    "chinese": "Chinese",
    "indo-chinese": "Chinese",
    "indochinese": "Chinese",
    "desserts": "Desserts",
    "dessert": "Desserts",
    "sweets": "Desserts",
    "healthy": "Healthy",
    "north indian": "North Indian",
    "punjabi": "North Indian",
    "seafood": "Seafood",
    "south indian": "South Indian",
    "street food": "Street Food",
    "chaat": "Street Food",
}

STOPWORDS = frozenset({
    "a", "an", "the", "of", "for", "me", "my", "i", "am", "want", "need", "get",
    "order", "please", "pls", "something", "some", "with", "without", "no", "not",
    "in", "at", "to", "from", "and", "or", "is", "are", "be", "under", "below",
    "less", "than", "up", "upto", "max", "that", "arrives", "arrive", "within",
    "minute", "minutes", "min", "mins", "food", "meal", "dish", "item", "option",
    "options", "give", "show", "find", "pick", "choose", "buy", "have", "like",
    "good", "nice", "tasty", "best", "top", "spicy", "hot", "mild", "light",
    "vegetarian", "veg", "jain", "egg", "eggetarian", "nonveg", "free", "allergic",
    "allergy", "avoid", "exclude", "lunch", "dinner", "breakfast", "snack", "snacks",
    "office", "two", "one", "three", "four", "five", "rs", "inr", "rupees", "rupee",
    "bina", "nahi", "chahiye", "lao", "mangao", "dena", "do", "kar", "teekha",
    "tikha", "kam", "jyada", "zyada", "jaldi", "tak", "se", "ke", "ka", "ki", "ko",
})


def normalize_diet(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = re.sub(r"\s+", " ", value.strip().lower())
    if not cleaned:
        return None
    if cleaned in DIET_ALIASES:
        return DIET_ALIASES[cleaned]
    raise CommerceError(
        "INVALID_DIET",
        f"Unsupported diet value '{value}'. Allowed: {', '.join(DIETS)}.",
        http_status=400,
    )


def intersect_diet(saved_diet: str, requested_diet: str | None = None, veg_flag: bool | None = None) -> str:
    """Intersect saved diet with stricter turn requests. Never expand saved permissions."""
    base = normalize_diet(saved_diet) or "veg"
    req = normalize_diet(requested_diet)
    if veg_flag is True and req is None:
        req = "veg"

    # Compute allowed veg_types intersection and jain requirement
    allowed = set(DIET_ALLOWED_VEG_TYPES[base])
    jain_req = base == "jain"

    if req is not None:
        allowed &= set(DIET_ALLOWED_VEG_TYPES[req])
        jain_req = jain_req or (req == "jain")

    if jain_req:
        return "jain"
    if allowed == {"veg"}:
        return "veg"
    if allowed == {"veg", "egg"}:
        return "eggetarian"
    return "nonveg"


def normalize_allergen(raw: str) -> tuple[str | None, str]:
    """Return (canonical_label_or_None, cleaned_input)."""
    cleaned = re.sub(r"[_-]+", " ", raw.strip().lower())
    cleaned = re.sub(r"\s+", " ", cleaned)
    if cleaned in ALLERGEN_ALIASES:
        return ALLERGEN_ALIASES[cleaned], cleaned
    under = cleaned.replace(" ", "_")
    if under in ALLERGEN_LABELS:
        return under, cleaned
    # Try simple plural stripping
    if cleaned.endswith("s") and cleaned[:-1] in ALLERGEN_ALIASES:
        return ALLERGEN_ALIASES[cleaned[:-1]], cleaned
    return None, cleaned


def normalize_allergens(items: list[str] | None, *, strict: bool = True) -> tuple[list[str], list[str]]:
    """Normalize allergen list. Returns (canonical_labels, unknown_labels)."""
    if not items:
        return [], []
    canonical: set[str] = set()
    unknown: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            continue
        label, cleaned = normalize_allergen(item)
        if label is None:
            if strict:
                raise CommerceError(
                    "UNKNOWN_ALLERGEN",
                    f"Cannot verify allergen/safety requirement '{cleaned}'. "
                    f"Dataset tracks only: {', '.join(ALLERGEN_LABELS)}.",
                    http_status=400,
                    details={"unknown": cleaned, "supported": list(ALLERGEN_LABELS)},
                )
            unknown.append(cleaned)
        else:
            canonical.add(label)
    return sorted(canonical), unknown


def union_allergens(saved: list[str] | None, requested: list[str] | None) -> list[str]:
    """Union saved exclusions with requested exclusions (never drop saved ones)."""
    s_norm, _ = normalize_allergens(saved, strict=False)
    r_norm, r_unk = normalize_allergens(requested, strict=False)
    if r_unk:
        raise CommerceError(
            "UNKNOWN_ALLERGEN",
            f"Cannot verify safety exclusion for {', '.join(r_unk)}. "
            f"Dataset only tracks: {', '.join(ALLERGEN_LABELS)}.",
            http_status=400,
            details={"unknown": r_unk, "supported": list(ALLERGEN_LABELS)},
        )
    return sorted(set(s_norm) | set(r_norm))


def effective_budget(saved_budget: int, requested_cap: int | None = None, strict_lt: bool = False) -> tuple[int, bool]:
    """Return (effective_cap_inr, is_strict_less_than).

    Never raise budget above saved_budget from chat.
    If requested_cap is equal to saved_budget and strict_lt=True, keep strict_lt.
    """
    if requested_cap is None:
        return int(saved_budget), False
    if requested_cap < saved_budget:
        return int(requested_cap), bool(strict_lt)
    if requested_cap == saved_budget:
        return int(saved_budget), bool(strict_lt)
    # requested_cap > saved_budget: enforce saved budget cap (cannot expand from chat)
    return int(saved_budget), False


def budget_exceeded(amount: int, cap: int, strict_lt: bool) -> bool:
    return (amount >= cap) if strict_lt else (amount > cap)


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, a)))


def travel_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    km = haversine_km(lat1, lng1, lat2, lng2)
    return int(math.ceil((km * 60.0) / AVG_SPEED_KMPH))


def dish_eta(
    user_lat: float,
    user_lng: float,
    rest_lat: float,
    rest_lng: float,
    prep_minutes: int,
) -> tuple[int, int, int, float]:
    """Return (total_eta_min, travel_min, prep_min, distance_km)."""
    km = haversine_km(user_lat, user_lng, rest_lat, rest_lng)
    t_min = int(math.ceil((km * 60.0) / AVG_SPEED_KMPH))
    return t_min + int(prep_minutes), t_min, int(prep_minutes), round(km, 3)


def check_dish_eligibility(
    *,
    dish_veg_type: str,
    dish_jain_friendly: bool,
    dish_allergens: list[str],
    dish_spice_level: int,
    dish_price: int,
    restaurant_is_open: bool,
    restaurant_city: str,
    user_city: str,
    effective_diet: str,
    excluded_allergens: list[str],
    min_spice: int | None = None,
    max_price: int | None = None,
    max_eta_minutes: int | None = None,
    eta_minutes: int | None = None,
) -> list[str]:
    """Return list of human-readable/coded rejection reasons; empty list means eligible."""
    reasons: list[str] = []

    if restaurant_city != user_city:
        reasons.append(f"CITY_MISMATCH: restaurant is in {restaurant_city}, profile city is {user_city}")

    if not restaurant_is_open:
        reasons.append("RESTAURANT_CLOSED: restaurant is currently closed")

    allowed = DIET_ALLOWED_VEG_TYPES.get(effective_diet, frozenset({"veg"}))
    if dish_veg_type not in allowed:
        reasons.append(f"DIET_VIOLATION: dish is {dish_veg_type}, required {effective_diet}")

    if effective_diet == "jain" and not dish_jain_friendly:
        reasons.append("NOT_JAIN_FRIENDLY: dish is not marked jain_friendly")

    overlap = sorted(set(dish_allergens) & set(excluded_allergens))
    if overlap:
        reasons.append(f"ALLERGEN_CONFLICT: contains {', '.join(overlap)}")

    if min_spice is not None and dish_spice_level < min_spice:
        reasons.append(f"SPICE_TOO_LOW: spice level {dish_spice_level} < {min_spice}")

    if max_price is not None and dish_price > max_price:
        reasons.append(f"PRICE_EXCEEDS_MAX: ₹{dish_price} > ₹{max_price}")

    if max_eta_minutes is not None and eta_minutes is not None and eta_minutes > max_eta_minutes:
        reasons.append(f"ETA_EXCEEDS_MAX: {eta_minutes} min > {max_eta_minutes} min")

    return reasons


def is_dessert_dish(name: str, cuisine: str) -> bool:
    if cuisine.lower() == "desserts":
        return True
    tokens = set(re.findall(r"[a-z]+", name.lower()))
    return bool(tokens & DESSERT_KEYWORDS)


def extract_query_tokens(query: str | None) -> list[str]:
    if not query:
        return []
    raw_tokens = re.findall(r"[a-z0-9]+", query.lower())
    return [t for t in raw_tokens if len(t) >= 2 and t not in STOPWORDS]


def dish_matches_query(dish_name: str, restaurant_name: str, restaurant_cuisine: str, tokens: list[str]) -> bool:
    if not tokens:
        return True
    name_norm = dish_name.lower()
    rest_norm = restaurant_name.lower()
    cuisine_norm = restaurant_cuisine.lower()
    haystack = f"{name_norm} {rest_norm} {cuisine_norm}"
    return all(tok in haystack for tok in tokens)


def dish_name_matches_tokens(dish_name: str, tokens: list[str]) -> bool:
    if not tokens:
        return True
    name_norm = dish_name.lower()
    return all(tok in name_norm for tok in tokens)


def canonicalize_cuisine(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw.strip().lower())
    return CANONICAL_CUISINES.get(cleaned, raw.strip())


def allergen_safety_note(excluded: list[str]) -> str:
    if not excluded:
        return "Allergen labels are checked from restaurant menu data. Kitchen cross-contact cannot be guaranteed."
    joined = ", ".join(excluded)
    return (
        f"Verified against menu labels: no {joined} listed. "
        "Note: menu data cannot guarantee zero kitchen cross-contact."
    )
