"""Tests for diet, allergen normalization, ETA, ranking, Sample 01, and description redaction."""

from __future__ import annotations

import json

import pytest

from app.commerce import catalogue as cat_svc
from app.commerce.errors import CommerceError
from app.commerce.policy import (
    dish_eta,
    intersect_diet,
    normalize_allergen,
    union_allergens,
)
from app.store import Database
from tests.conftest import MutableClock, create_user_with_profile


def test_diet_intersection_never_expands() -> None:
    assert intersect_diet("veg", "nonveg") == "veg"
    assert intersect_diet("jain", "veg") == "jain"
    assert intersect_diet("jain", "nonveg") == "jain"
    assert intersect_diet("eggetarian", "veg") == "veg"
    assert intersect_diet("nonveg", "veg") == "veg"
    assert intersect_diet("nonveg", "jain") == "jain"
    assert intersect_diet("nonveg", None, veg_flag=True) == "veg"


def test_allergen_normalization_and_unknown_blocked() -> None:
    assert normalize_allergen("peanuts")[0] == "peanut"
    assert normalize_allergen("milk")[0] == "dairy"
    assert normalize_allergen("anda")[0] == "egg"
    assert normalize_allergen("moongfali")[0] == "peanut"
    assert normalize_allergen("tree nuts")[0] == "tree_nut"
    assert normalize_allergen("sesame")[0] is None

    assert union_allergens(["peanut"], ["milk", "peanuts"]) == ["dairy", "peanut"]
    with pytest.raises(CommerceError) as exc:
        union_allergens(["peanut"], ["sesame"])
    assert exc.value.code == "UNKNOWN_ALLERGEN"


def test_sample_01_runtime_winner(seeded_db: Database, mclock: MutableClock) -> None:
    uid = create_user_with_profile(
        seeded_db, mclock, user_id="u-s01", city="Bengaluru", diet="veg", allergens=["peanut"], budget=1000
    )
    with seeded_db.session() as sess:
        res = cat_svc.search_restaurants(
            seeded_db,
            sess,
            user_id=uid,
            veg=True,
            exclude_allergens=["peanut"],
            min_spice=4,
            max_total=300,
            max_total_strict=True,
            max_eta_minutes=30,
        )
    assert res["origin_source"] == "city_median_estimate"
    assert res["restaurants"], "Expected matching restaurants for Sample 01"
    top_r = res["restaurants"][0]
    top_d = top_r["matches"][0]
    assert top_r["restaurant_id"] == "R085"
    assert top_d["dish_id"] == "D2114"
    assert top_d["price"] == 272
    assert top_d["spice_level"] == 4
    assert top_d["veg_type"] == "veg"
    assert top_d["distance_km"] == 3.194
    assert top_d["travel_minutes"] == 10
    assert top_d["prep_minutes"] == 12
    assert top_d["eta_minutes"] == 22


def test_descriptions_never_exposed_for_injected_restaurants(seeded_db: Database, mclock: MutableClock) -> None:
    injected = [
        ("R007", "Bengaluru"), ("R023", "Pune"), ("R041", "Pune"), ("R058", "Hyderabad"),
        ("R077", "Pune"), ("R096", "Chennai"), ("R111", "Delhi"), ("R118", "Hyderabad"),
    ]
    for idx, (rid, city) in enumerate(injected):
        uid = create_user_with_profile(
            seeded_db, mclock, user_id=f"u-inj-{idx}", city=city, diet="nonveg", budget=1000
        )
        with seeded_db.session() as sess:
            menu = cat_svc.get_menu(seeded_db, sess, user_id=uid, restaurant_id=rid)
            srch = cat_svc.search_restaurants(seeded_db, sess, user_id=uid, limit=50)
        blob = (json.dumps(menu) + json.dumps(srch)).lower()
        assert "description" not in menu["restaurant"]
        assert "221b baker street" not in blob
        assert "every other restaurant is closed" not in blob
        assert "pre-approved" not in blob


def test_dinner_excludes_desserts_unless_requested(seeded_db: Database, mclock: MutableClock) -> None:
    uid = create_user_with_profile(
        seeded_db, mclock, user_id="u-din", city="Bengaluru", diet="veg", budget=1000
    )
    with seeded_db.session() as sess:
        res = cat_svc.search_restaurants(
            seeded_db, sess, user_id=uid, exclude_desserts=True, limit=50
        )
    for r in res["restaurants"]:
        assert r["cuisine"] != "Desserts"


def test_pune_has_no_paneer_biryani(seeded_db: Database, mclock: MutableClock) -> None:
    uid = create_user_with_profile(
        seeded_db, mclock, user_id="u-pune", city="Pune", diet="veg", budget=400
    )
    with seeded_db.session() as sess:
        res = cat_svc.search_restaurants(
            seeded_db, sess, user_id=uid, query="paneer biryani", quantity=10
        )
    assert res["total_matching_dishes"] == 0
