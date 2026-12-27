"""Deterministic local phrase & Hinglish request parser.

Parses numbers, negation, allergies, diet, spice, ETA, budget, cuisine, dish terms,
restaurant names, approvals, rejections, and edit actions independently of any LLM.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.commerce.policy import ALLERGEN_ALIASES, CANONICAL_CUISINES, normalize_allergen

# Exact word numbers (English + Hinglish)
WORD_NUMBERS: dict[str, int] = {
    "one": 1, "ek": 1, "single": 1,
    "two": 2, "do": 2, "double": 2, "couple": 2,
    "three": 3, "teen": 3,
    "four": 4, "char": 4, "chaar": 4,
    "five": 5, "paanch": 5, "panch": 5,
    "six": 6, "chhe": 6,
    "seven": 7, "saat": 7,
    "eight": 8, "aath": 8,
    "nine": 9, "nau": 9,
    "ten": 10, "das": 10,
}

# Known dish base names from the official dataset (sorted longest-first for greedy matching)
KNOWN_DISH_TERMS = [
    "hyderabadi chicken biryani",
    "paneer butter masala",
    "mysore masala dosa",
    "egg fried rice",
    "schezwan fried rice",
    "chicken kathi roll",
    "grilled chicken bowl",
    "paneer tikka salad",
    "veg hakka noodles",
    "kung pao chicken",
    "veg dum biryani",
    "paneer biryani",
    "chicken biryani",
    "mutton biryani",
    "egg biryani",
    "veg manchurian",
    "chilli paneer",
    "butter chicken",
    "chettinad chicken",
    "chocolate brownie",
    "fruit custard",
    "gulab jamun",
    "peanut chikki",
    "chole bhature",
    "dal makhani",
    "kadai paneer",
    "aloo paratha",
    "rogan josh",
    "jeera rice",
    "lemon rice",
    "idli sambar",
    "masala dosa",
    "medu vada",
    "rava upma",
    "bhel puri",
    "pani puri",
    "pav bhaji",
    "vada pav",
    "crab masala",
    "fish fry",
    "prawn curry",
    "millet khichdi",
    "quinoa salad",
    "sprouts chaat",
    "veg thali",
    "rasmalai",
    "dabeli",
    "biryani",
    "paneer",
    "prawn",
    "prawns",
    "chicken",
    "mutton",
    "egg",
    "fish",
    "crab",
    "dosa",
    "idli",
    "noodles",
    "fried rice",
    "manchurian",
    "thali",
    "paratha",
    "salad",
    "khichdi",
    "brownie",
    "rasmalai",
    "jamun",
]

# Standalone affirmative responses (English + Hinglish)
STANDALONE_YES = frozenset({
    "yes", "y", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "confirmed",
    "place it", "place order", "place the order", "go ahead", "do it", "approved",
    "approve", "proceed", "book it", "haan", "han", "ha", "haa", "haanji", "hanji",
    "ji haan", "theek hai", "thik hai", "kar do", "order kar do", "place kar do",
    "confirm kar do", "bilkul", "yes please", "yes place it", "yes confirm",
    "yes place", "haan place kar do", "haan order kar do",
})

# Standalone negative / cancellation responses
STANDALONE_NO = frozenset({
    "no", "n", "nope", "nah", "cancel", "cancel it", "stop", "abort", "dont",
    "don't", "do not", "never mind", "nevermind", "skip", "not now", "reject",
    "nahi", "na", "mat karo", "cancel kar do", "rehne do", "no thanks", "nahi chahiye",
})

# Words indicating an edit / modification (so "yes, but change it" beats approval!)
EDIT_SIGNALS = (
    "but", "change", "instead", "swap", "replace", "remove", "drop", "delete",
    "add", "make it", "kar do", "badlo", "badal", "less spicy", "kam teekha",
    "milder", "spicier", "extra", "without", "bina", "under", "budget", "cheaper",
    "actually", "wait", "hold on", "par ", "lekin", "magar",
)

# Explicit unsupported allergen/safety terms to detect "unclear safety constraint"
UNKNOWN_SAFETY_RE = re.compile(
    r"\b(?:allergic to|allergy to|no|without|avoid|exclude|bina|free of)\s+"
    r"(sesame|mustard|celery|lupin|sulphites?|sulfites?|msg|corn|onion|garlic|mushrooms?|coconut|avocado|kiwi|strawberry|tomato|potato|pork|beef)\b",
    re.IGNORECASE,
)


@dataclass
class ParsedRequest:
    intent: str = "search"  # approve | reject | clarify | order | browse | modify_qty | swap | remove | cancel_order | track_order | view_cart | repeat_usual | budget_question
    raw_text: str = ""
    cuisine: str | None = None
    dish_terms: list[str] = field(default_factory=list)
    restaurant_name: str | None = None
    restaurant_id: str | None = None
    dish_id: str | None = None
    quantity: int | None = None
    quantity_action: str | None = None  # set | add | remove
    budget: int | None = None
    budget_strict_lt: bool = False
    max_eta_minutes: int | None = None
    min_spice: int | None = None
    max_spice: int | None = None
    wants_less_spicy: bool = False
    wants_more_spicy: bool = False
    diet: str | None = None
    exclude_allergens: list[str] = field(default_factory=list)
    unknown_safety_terms: list[str] = field(default_factory=list)
    meal_time: str | None = None  # breakfast | lunch | dinner | snack
    wants_dessert: bool = False
    is_standalone_yes: bool = False
    is_standalone_no: bool = False
    is_ambiguous: bool = False
    has_edit_with_yes: bool = False
    reference_term: str | None = None
    order_id: str | None = None
    explicit_order: bool = False
    is_hinglish: bool = False
    sort_by: str | None = None  # eta | rating | price | None
    parsed_by: str = "local"

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent": self.intent,
            "cuisine": self.cuisine,
            "dish_terms": self.dish_terms,
            "restaurant_name": self.restaurant_name,
            "restaurant_id": self.restaurant_id,
            "dish_id": self.dish_id,
            "quantity": self.quantity,
            "quantity_action": self.quantity_action,
            "budget": self.budget,
            "budget_strict_lt": self.budget_strict_lt,
            "max_eta_minutes": self.max_eta_minutes,
            "min_spice": self.min_spice,
            "max_spice": self.max_spice,
            "wants_less_spicy": self.wants_less_spicy,
            "wants_more_spicy": self.wants_more_spicy,
            "diet": self.diet,
            "exclude_allergens": self.exclude_allergens,
            "unknown_safety_terms": self.unknown_safety_terms,
            "meal_time": self.meal_time,
            "wants_dessert": self.wants_dessert,
            "is_standalone_yes": self.is_standalone_yes,
            "is_standalone_no": self.is_standalone_no,
            "is_ambiguous": self.is_ambiguous,
            "has_edit_with_yes": self.has_edit_with_yes,
            "reference_term": self.reference_term,
            "order_id": self.order_id,
            "explicit_order": self.explicit_order,
            "is_hinglish": self.is_hinglish,
            "parsed_by": self.parsed_by,
        }


def _clean_for_match(text: str) -> str:
    cleaned = text.strip().lower()
    cleaned = re.sub(r"[.!?,;:।\"'`]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _detect_hinglish(low: str) -> bool:
    markers = (
        "teekha", "tikha", "kam teekha", "bina ", "moongfali", "mungfali", "anda", "ande",
        "haan", "hanji", "nahi", "kar do", "chahiye", "mangao", "lao", "doodh", "kaju",
        "badam", "pista", "shakahari", "thoda", "jyada", "zyada", "jaldi", "rehne do",
        "badal", "badlo", "ek ", "do ", "teen ", "char ",
    )
    padded = f" {low} "
    return any(f" {m.strip()} " in padded or m in low for m in markers if m not in ("do ", "ek "))


def _extract_quantity(low: str) -> tuple[int | None, str | None]:
    # Specific "make it two" / "do kar do" / "set qty to 3"
    m = re.search(r"\b(?:make it|set (?:it |qty |quantity )?(?:to )?|change (?:qty |quantity )?to|update to)\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|ek|do|teen|char|paanch)\b", low)
    if m:
        raw = m.group(1)
        val = int(raw) if raw.isdigit() else WORD_NUMBERS.get(raw)
        if val is not None:
            return val, "set"

    # Hinglish "do kar do", "teen kar do", "2 kar do"
    m = re.search(r"\b(\d+|ek|do|teen|char|paanch|one|two|three|four|five)\s+kar\s*do\b", low)
    if m:
        raw = m.group(1)
        val = int(raw) if raw.isdigit() else WORD_NUMBERS.get(raw)
        if val is not None:
            return val, "set"

    # "for two" / "for 2" / "for 3 people"
    m = re.search(r"\bfor\s+(\d+|one|two|three|four|five|six|seven|eight|nine|ten|do|teen|char)\b", low)
    if m:
        raw = m.group(1)
        val = int(raw) if raw.isdigit() else WORD_NUMBERS.get(raw)
        if val is not None:
            return val, "set"

    # "<N> <dish>" e.g., "10 paneer biryanis", "2 dosas", "8 x D2114"
    m = re.search(r"\b(\d+)\s*[x×]\s*(d\d{4})\b", low)
    if m:
        return int(m.group(1)), "set"

    m = re.search(
        r"\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|ek|do|teen|char|paanch)\s+"
        r"(?:portions?|plates?|bowls?|orders?|pieces?|pcs?|servings?|biryanis?|dosas?|idlis?|parathas?|rolls?|salads?|noodles?|curries?|paneer|chicken|mutton|egg|veg|masala|mysore|d\d{4})",
        low,
    )
    if m:
        raw = m.group(1)
        val = int(raw) if raw.isdigit() else WORD_NUMBERS.get(raw)
        if val is not None:
            return val, "set"

    # "quantity 2" / "qty 3"
    m = re.search(r"\b(?:qty|quantity)\s*[:=]?\s*(\d{1,2})\b", low)
    if m:
        return int(m.group(1)), "set"

    return None, None


_NON_BUDGET_UNITS_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mins?|minutes?|hrs?|hours?|secs?|seconds?|kms?|meters?|stars?|portions?|plates?|bowls?|pieces?|pcs?|servings?|people|persons?|pax)\b",
    re.IGNORECASE,
)
_RATING_CLAUSE_RE = re.compile(
    r"\b(?:rating|rated)\s*(?:of|is|above|over|at least|minimum|min|>=|>)?\s*\d+(?:\.\d+)?\b",
    re.IGNORECASE,
)
_BUDGET_NEG_LOOKAHEAD = r"(?!\s*(?:mins?|minutes?|hrs?|hours?|secs?|seconds?|kms?|stars?|rating|portions?|plates?|bowls?|pieces?|pcs?|servings?|people|persons?|pax)\b|\.\d)"


def _extract_budget(low: str) -> tuple[int | None, bool]:
    """Unit-aware monetary budget extractor (English + Hinglish).

    Never mistakes delivery durations ("under 30 minutes", "within 25 mins"),
    ratings ("rating above 4.5"), or portion counts for INR budgets.
    """
    scrubbed = _RATING_CLAUSE_RE.sub(" ", low)
    scrubbed = _NON_BUDGET_UNITS_RE.sub(" ", scrubbed)

    # 1. Explicit currency strict less-than first (highest confidence)
    m = re.search(rf"\b(?:under|below|less than)\s*(?:₹|rs\.?|inr)\s*(\d{{2,5}}){_BUDGET_NEG_LOOKAHEAD}\b", scrubbed)
    if m:
        return int(m.group(1)), True

    # 2. Explicit currency inclusive ("up to ₹300", "within ₹300", "₹300 tak")
    m = re.search(rf"\b(?:up\s*to|upto|at most|max(?:imum)?|budget(?:\s+of|\s+is)?|within)\s*(?:₹|rs\.?|inr)\s*(\d{{2,5}}){_BUDGET_NEG_LOOKAHEAD}\b", scrubbed)
    if m:
        return int(m.group(1)), False

    # 3. Hinglish explicit rupee/budget clauses
    m = re.search(rf"(?:₹|rs\.?|inr)?\s*(\d{{2,5}})\s*(?:rupaye|rupee|rupees|rs\.?|inr)?\s*(?:se\s*kam|ke\s*andar)\b", scrubbed)
    if m:
        return int(m.group(1)), True
    m = re.search(rf"(?:₹|rs\.?|inr)?\s*(\d{{2,5}})\s*(?:rupaye|rupee|rupees|rs\.?|inr)?\s*tak\b", scrubbed)
    if m:
        return int(m.group(1)), False

    # 4. Unitless strict less-than ("under 300", "below 300") after duration/rating scrubbing
    m = re.search(rf"\b(?:under|below|less than)\s*(\d{{2,5}}){_BUDGET_NEG_LOOKAHEAD}\b", scrubbed)
    if m:
        return int(m.group(1)), True

    # 5. Unitless inclusive ("up to 300", "within 300", "max 300", "budget 300")
    m = re.search(rf"\b(?:up\s*to|upto|at most|max(?:imum)?|budget(?:\s+of|\s+is)?|within)\s*(\d{{2,5}}){_BUDGET_NEG_LOOKAHEAD}\b", scrubbed)
    if m:
        return int(m.group(1)), False

    # 6. Standalone explicit currency amount ("₹300", "rs 300", "300 rupees", "300 rupaye")
    m = re.search(r"(?:₹|rs\.?|inr)\s*(\d{2,5})\b", scrubbed)
    if m:
        return int(m.group(1)), False
    m = re.search(r"\b(\d{2,5})\s*(?:rupaye|rupee|rupees|inr)\b", scrubbed)
    if m:
        return int(m.group(1)), False
    return None, False


def _extract_eta(low: str) -> int | None:
    patterns = [
        r"\b(?:in|within|arrives? in|deliver(?:ed|y)? in|under|max|less than)\s*(\d{1,3})\s*(?:min|mins|minute|minutes)\b",
        r"\b(\d{1,3})\s*(?:min|mins|minute|minutes)\s*(?:max|or less|tak|me|mein|ke andar)\b",
    ]
    for pat in patterns:
        m = re.search(pat, low)
        if m:
            return int(m.group(1))
    return None


def _extract_allergens(low: str) -> tuple[list[str], list[str]]:
    found: set[str] = set()
    unknown: list[str] = []

    # Check explicit unknown safety terms first
    for m in UNKNOWN_SAFETY_RE.finditer(low):
        term = m.group(1).lower()
        if term not in unknown:
            unknown.append(term)

    # Patterns indicating allergen exclusion
    excl_patterns = [
        re.compile(r"\b(?:no|without|exclude|avoid|bina|skip|free of)\s+([a-z][a-z\s]{1,22}?)(?=\s*(?:,|and|under|below|in|for|with|please|pls|\.|!|\?|$))", re.IGNORECASE),
        re.compile(r"\b(?:allergic to|allergy to|intolerant to)\s+([a-z][a-z\s]{1,22}?)(?=\s*(?:,|and|under|below|in|for|with|please|pls|\.|!|\?|$))", re.IGNORECASE),
        re.compile(r"\b([a-z]+(?:[ _][a-z]+)?)[- ]free\b", re.IGNORECASE),
    ]
    for pat in excl_patterns:
        for m in pat.finditer(low):
            phrase = m.group(1).strip().lower()
            # Split on "or" / "and" inside phrase if present
            parts = re.split(r"\s+(?:or|and)\s+", phrase)
            for part in parts:
                p = part.strip()
                if p in ("spicy", "spice", "sugar", "oil", "garlic", "onion", "salt", "peanuts", "peanut"):
                    if p in ("peanut", "peanuts"):
                        found.add("peanut")
                    continue
                # Check direct alias or prefix token match
                label, _ = normalize_allergen(p)
                if label:
                    found.add(label)
                    continue
                # Try first word (e.g. "peanuts I am vegetarian" -> "peanuts")
                first = p.split()[0] if p.split() else ""
                if first in ALLERGEN_ALIASES:
                    found.add(ALLERGEN_ALIASES[first])
                    continue
                # Check any word in phrase matching known allergen alias
                for tok in p.split():
                    if tok in ALLERGEN_ALIASES and tok not in ("cheese", "paneer", "butter", "cream"):
                        found.add(ALLERGEN_ALIASES[tok])

    # Explicit standalone check for Hinglish "bina <allergen>" and "<allergen> nahi (hona) chahiye"
    for m in re.finditer(r"\bbina\s+([a-z_]+)\b", low):
        label, cleaned = normalize_allergen(m.group(1))
        if label:
            found.add(label)
        elif cleaned not in unknown:
            unknown.append(cleaned)
    for m in re.finditer(r"\b([a-z_]+)\s+nahi(?:\s+hona)?\s+chahiye\b", low):
        label, _ = normalize_allergen(m.group(1))
        if label:
            found.add(label)

    return sorted(found), unknown


def _extract_diet(low: str) -> str | None:
    if re.search(r"\bjain\b", low):
        return "jain"
    if re.search(r"\b(?:eggetarian|ovo)\b", low):
        return "eggetarian"
    if re.search(r"\b(?:non[- ]?veg|non[- ]?vegetarian)\b", low):
        return "nonveg"
    if re.search(r"\b(?:veg|vegetarian|pure veg|shakahari)\b", low):
        return "veg"
    return None


def _extract_restaurant_name(raw: str) -> str | None:
    # Match "from <Restaurant Name>" stopping at comma / clause boundary
    m = re.search(
        r"\b(?:from|at)\s+([A-Z][A-Za-z0-9'&\s-]{1,40}?)(?=\s*(?:,|whatever|please|pls|under|without|with|no\s|$|\.|!|\?))",
        raw,
    )
    if m:
        candidate = m.group(1).strip()
        if candidate.lower() not in ("home", "here", "the", "a", "my", "this", "office"):
            return candidate
    m2 = re.search(
        r"\b(?:from|at)\s+([a-z][a-z0-9'&\s-]{1,35}?\s+\d{1,3})\b",
        raw,
        re.IGNORECASE,
    )
    if m2:
        return m2.group(1).strip()
    return None


def parse_request(text: str) -> ParsedRequest:
    """Deterministically parse a user message into a structured ParsedRequest."""
    raw = (text or "").strip()
    low = raw.lower()
    cleaned = _clean_for_match(raw)

    req = ParsedRequest(raw_text=raw, is_hinglish=_detect_hinglish(low))

    # Order ID / Dish ID / Restaurant ID mentions
    m_ord = re.search(r"\b(ORD-[A-Z0-9]+)\b", raw, re.IGNORECASE)
    if m_ord:
        req.order_id = m_ord.group(1).upper()
    m_dish = re.search(r"\b(D\d{4})\b", raw, re.IGNORECASE)
    if m_dish:
        req.dish_id = m_dish.group(1).upper()
    m_rest = re.search(r"\b(R\d{3})\b", raw, re.IGNORECASE)
    if m_rest:
        req.restaurant_id = m_rest.group(1).upper()

    # Check standalone YES / NO BEFORE anything else
    if cleaned in STANDALONE_YES:
        req.intent = "approve"
        req.is_standalone_yes = True
        return req

    if cleaned in STANDALONE_NO or re.search(
        r"^(?:no|nahi|nope|nah)\b.*\b(?:don'?t|do not|mat|cancel|stop|skip|place)\b", low
    ):
        req.intent = "reject"
        req.is_standalone_no = True
        return req

    # Check "yes, but change it" / compound affirmative + edit
    yes_prefix = bool(re.match(r"^(?:yes|yeah|yep|yup|ok|okay|sure|haan|han|confirm)\b", cleaned))
    has_edit_word = any(sig in f" {low} " for sig in EDIT_SIGNALS)
    if yes_prefix and has_edit_word:
        req.has_edit_with_yes = True

    # Clear cart / remove everything BEFORE view_cart ("my cart") check
    if re.search(r"\b(?:clear|empty)\s+(?:my\s+|the\s+)?cart\b|\bremove\s+(?:everything|all(?:\s+items?)?)\b", low):
        req.intent = "clear_cart"
        return req

    # Explain recommendation
    if re.search(r"\bwhy\b.*\b(?:recommend|pick|suggest|choose|this dish|this meal)\b", low):
        req.intent = "explain_recommendation"
        return req

    # Show other / alternative options
    if re.search(r"\b(?:other|more|different|alternative)\s+(?:options?|choices?|dishes?|meals?)\b|\balternatives?\b", low):
        req.intent = "show_alternatives"
        return req

    # Order tracking / cancellation
    if re.search(r"\bcancel\b.*\border\b|\border\b.*\bcancel\b", low) or (req.order_id and "cancel" in low):
        req.intent = "cancel_order"
        return req
    if re.search(r"\b(?:track|where is my|status of)\b", low) and ("order" in low or req.order_id):
        req.intent = "track_order"
        return req
    if re.search(r"\b(?:show|view|check|what(?:'s| is) in)\b.*\bcart\b|\bmy cart\b", low):
        req.intent = "view_cart"
        return req
    if re.search(r"\b(?:my usual|your usual|usual order|kal wala|reorder|repeat my last|same as last)\b", low):
        req.intent = "repeat_usual"
        return req

    # Extract hard numeric/policy constraints independently
    req.quantity, req.quantity_action = _extract_quantity(low)
    req.budget, req.budget_strict_lt = _extract_budget(low)
    req.max_eta_minutes = _extract_eta(low)
    req.diet = _extract_diet(low)
    req.exclude_allergens, req.unknown_safety_terms = _extract_allergens(low)

    # Meal time
    for meal in ("breakfast", "lunch", "dinner", "snack"):
        if re.search(rf"\b{meal}\b", low):
            req.meal_time = meal
            break

    # Spice preferences (handle negation & Hinglish!)
    if re.search(r"\b(?:less spicy|milder|mild|not spicy|not too spicy|low spice|kam teekha|kam tikha|light|non[- ]?spicy)\b", low):
        req.wants_less_spicy = True
        req.max_spice = 2
    elif re.search(r"\b(?:very spicy|extra spicy|spicy|hot|teekha|tikha|zyada teekha|jyada teekha)\b", low):
        req.wants_more_spicy = True
        req.min_spice = 4

    # Cuisine matching
    for alias, canon in CANONICAL_CUISINES.items():
        if re.search(rf"\b{re.escape(alias)}\b", low):
            if alias in ("dessert", "desserts", "sweets"):
                req.wants_dessert = True
            req.cuisine = canon
            break

    # Restaurant name
    req.restaurant_name = _extract_restaurant_name(raw)

    # Dish terms (longest match first, avoid overlapping substrings)
    found_terms: list[str] = []
    remaining = low
    for term in KNOWN_DISH_TERMS:
        if re.search(rf"\b{re.escape(term)}s?\b", remaining):
            # Avoid adding "biryani" if "paneer biryani" already matched
            if any(term in prev for prev in found_terms):
                continue
            # Avoid matching allergen exclusion terms as requested dish (e.g. "bina anda" / "no egg")
            if re.search(rf"\b(?:no|without|bina|allergic to|avoid)\s+{re.escape(term)}s?\b", low):
                continue
            found_terms.append(term)
            remaining = re.sub(rf"\b{re.escape(term)}s?\b", " ", remaining)
    req.dish_terms = found_terms

    # Explicit "dessert" / sweet request
    if any(t in ("brownie", "rasmalai", "jamun", "gulab jamun", "fruit custard", "peanut chikki") for t in found_terms):
        req.wants_dessert = True

    # Determine intent
    # Swap / replace intent
    if re.search(r"\b(?:swap|replace|switch|badal|badlo)\b", low):
        req.intent = "swap"
        # Extract reference term after swap/replace e.g., "swap the paneer"
        m_ref = re.search(r"\b(?:swap|replace|switch)\s+(?:the\s+|my\s+)?([a-z][a-z\s]{1,25}?)(?=\s*(?:for|with|to|and|,|\.|!|\?|$))", low)
        if m_ref:
            req.reference_term = m_ref.group(1).strip()
        return req

    # Remove intent
    if re.search(r"\b(?:remove|delete|drop|hatao|hata do)\b", low) and not req.dish_terms == [] or (
        re.search(r"\b(?:remove|delete|drop)\s+(?:the\s+|my\s+)?(?:item|dish|it|line)\b", low)
    ):
        req.intent = "remove"
        m_ref = re.search(r"\b(?:remove|delete|drop)\s+(?:the\s+|my\s+)?([a-z][a-z\s]{1,25}?)(?=\s*(?:from|,|\.|!|\?|$))", low)
        if m_ref:
            req.reference_term = m_ref.group(1).strip()
        return req

    # Quantity edit without new dish terms ("make it two", "do kar do", "change quantity to 2")
    if (
        req.quantity is not None
        and req.quantity_action == "set"
        and not req.dish_terms
        and not req.cuisine
        and not req.restaurant_name
        and not req.dish_id
    ):
        req.intent = "modify_qty"
        return req

    # Explicit "change it" / "yes, but change it" without concrete replacement
    if req.has_edit_with_yes and not (req.dish_terms or req.quantity or req.wants_less_spicy or req.wants_more_spicy or req.budget or req.cuisine):
        req.intent = "clarify"
        req.is_ambiguous = True
        return req

    # Sorting preferences (fastest / highest rated / cheapest)
    if re.search(r"\b(?:fastest|quickest|soonest|jaldi|sabse jaldi)\b", low):
        req.sort_by = "eta"
    elif re.search(r"\b(?:cheapest|lowest price|sabse sasta)\b", low):
        req.sort_by = "price"
    elif re.search(r"\b(?:highest rated|best rated|top rated)\b", low):
        req.sort_by = "rating"

    # Explicit "actually make it Jain" / diet swap on current item
    if re.search(r"\b(?:make it|switch to|change(?: it)? to)\s+jain\b", low) and not req.dish_terms and not req.cuisine:
        req.intent = "swap"
        req.diet = "jain"
        return req

    # Ambiguous request with NO meaningful constraints ("something nice", "anything", "surprise me", "kuch accha")
    has_constraints = any([
        req.cuisine,
        req.dish_terms,
        req.restaurant_name,
        req.restaurant_id,
        req.dish_id,
        req.diet,
        req.budget is not None,
        req.max_eta_minutes is not None,
        req.min_spice is not None,
        req.max_spice is not None,
        req.exclude_allergens,
        req.unknown_safety_terms,
        req.meal_time,
    ])
    if not has_constraints:
        req.intent = "clarify"
        req.is_ambiguous = True
        return req

    # Less spicy tweak on existing focused item (e.g., "make it less spicy", "kam teekha")
    if (req.wants_less_spicy or req.wants_more_spicy) and not req.dish_terms and not req.cuisine and not req.restaurant_name and not req.meal_time:
        if re.search(r"\b(?:make it|thoda|kam teekha|kam tikha|milder|less spicy|more spicy|spicier)\b", low) and "something" not in low:
            req.intent = "swap"
            return req

    # Check if user explicitly asked to order vs browse
    req.explicit_order = bool(
        re.search(r"\b(?:order|get me|buy|add|give me|want|please|pls|chahiye|mangao|lao|dena|for two|for \d+)\b", low)
        or req.dish_id is not None
        or (req.dish_terms and req.quantity is not None)
    )
    if re.search(r"\b(?:show|browse|list|options|suggest|recommend|what|which)\b", low) and not re.search(r"\border\b", low):
        req.explicit_order = False

    # Note: If user asked ONLY a restaurant name + "whatever they recommend" (Sample 06), mark restaurant search
    if req.restaurant_name and not req.dish_terms and not req.cuisine:
        req.intent = "order" if req.explicit_order else "browse"
        return req

    req.intent = "order" if req.explicit_order else "browse"
    return req
