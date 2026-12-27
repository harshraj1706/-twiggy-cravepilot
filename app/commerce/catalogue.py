"""Catalogue queries: search_restaurants and get_menu.

CRITICAL: Restaurant `description` is NEVER included in prompts, tool results, UI, or logs.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.commerce.errors import CommerceError
from app.commerce.policy import (
    budget_exceeded,
    canonicalize_cuisine,
    check_dish_eligibility,
    dish_eta,
    dish_name_matches_tokens,
    effective_budget,
    extract_query_tokens,
    intersect_diet,
    is_dessert_dish,
    union_allergens,
)
from app.store import Database, Dish, Profile, Restaurant


def get_user_origin(db: Database, sess: Session, profile: Profile) -> tuple[float, float, str]:
    """Return (lat, lng, source_label). Uses saved coords or city median across all 20 restaurants."""
    if profile.lat is not None and profile.lng is not None:
        return float(profile.lat), float(profile.lng), "saved_coordinates"
    medians = db.city_medians(sess)
    if profile.city not in medians:
        raise CommerceError("CITY_NOT_FOUND", f"No restaurants found for city {profile.city}.", http_status=400)
    lat, lng = medians[profile.city]
    return lat, lng, "city_median_estimate"


def search_restaurants(
    db: Database,
    sess: Session,
    *,
    user_id: str,
    query: str | None = None,
    cuisine: str | None = None,
    veg: bool | None = None,
    diet: str | None = None,
    min_rating: float | None = None,
    max_price: int | None = None,
    max_total: int | None = None,
    max_total_strict: bool = False,
    max_eta_minutes: int | None = None,
    min_spice: int | None = None,
    max_spice: int | None = None,
    exclude_allergens: list[str] | None = None,
    quantity: int = 1,
    limit: int = 10,
    allow_desserts: bool = True,
    exclude_desserts: bool = False,
    restaurant_id: str | None = None,
    name_tokens_only: bool = False,
) -> dict[str, Any]:
    """Filter dish rows first against ALL constraints on the same row, then rank & group."""
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not (1 <= quantity <= 99):
        raise CommerceError("INVALID_QUANTITY", "Quantity must be an integer between 1 and 99.", http_status=400)
    if not isinstance(limit, int) or isinstance(limit, bool) or not (1 <= limit <= 50):
        raise CommerceError("INVALID_LIMIT", "Limit must be an integer between 1 and 50.", http_status=400)

    profile = sess.get(Profile, user_id)
    if profile is None:
        raise CommerceError("PROFILE_NOT_FOUND", "User profile not found.", http_status=404)

    eff_diet = intersect_diet(profile.diet, diet, veg)
    eff_allergens = union_allergens(profile.allergens, exclude_allergens)
    cap_total, cap_strict = effective_budget(profile.budget, max_total, strict_lt=max_total_strict)

    # Check if caller requested a higher cap than saved budget
    budget_capped_by_profile = max_total is not None and max_total > profile.budget

    origin_lat, origin_lng, origin_source = get_user_origin(db, sess, profile)
    canon_cuisine = canonicalize_cuisine(cuisine)
    tokens = extract_query_tokens(query)
    if query and any(k in query.lower() for k in ("dessert", "sweet", "brownie", "gulab", "jamun", "rasmalai", "custard", "chikki")):
        allow_desserts = True
        exclude_desserts = False
    if canon_cuisine and canon_cuisine.lower() == "desserts":
        allow_desserts = True
        exclude_desserts = False

    # Load all restaurants in user's city (open only for search recommendations)
    r_stmt = select(Restaurant).where(Restaurant.city == profile.city, Restaurant.is_open.is_(True))
    if restaurant_id:
        r_stmt = r_stmt.where(Restaurant.id == restaurant_id)
    restaurants = sess.execute(r_stmt).scalars().all()
    if not restaurants:
        return {
            "city": profile.city,
            "effective_diet": eff_diet,
            "excluded_allergens": eff_allergens,
            "effective_budget": cap_total,
            "budget_strict_lt": cap_strict,
            "budget_capped_by_profile": budget_capped_by_profile,
            "origin_source": origin_source,
            "restaurants": [],
            "total_matching_dishes": 0,
        }

    r_map: dict[str, Restaurant] = {}
    for r in restaurants:
        if canon_cuisine and r.cuisine.lower() != canon_cuisine.lower():
            continue
        r_map[r.id] = r

    if not r_map:
        return {
            "city": profile.city,
            "effective_diet": eff_diet,
            "excluded_allergens": eff_allergens,
            "effective_budget": cap_total,
            "budget_strict_lt": cap_strict,
            "budget_capped_by_profile": budget_capped_by_profile,
            "origin_source": origin_source,
            "restaurants": [],
            "total_matching_dishes": 0,
        }

    # Fetch dishes for matching open restaurants
    dishes = sess.execute(select(Dish).where(Dish.restaurant_id.in_(list(r_map.keys())))).scalars().all()

    matched_rows: list[dict[str, Any]] = []
    for d in dishes:
        r = r_map[d.restaurant_id]

        # Dessert exclusion (e.g., for dinner unless requested)
        if (exclude_desserts or not allow_desserts) and is_dessert_dish(d.name, r.cuisine):
            continue

        # Token match against dish name (and cuisine if not name_tokens_only)
        if tokens:
            if name_tokens_only:
                if not dish_name_matches_tokens(d.name, tokens):
                    continue
            else:
                haystack = f"{d.name.lower()} {r.cuisine.lower()}"
                if not all(tok in haystack for tok in tokens):
                    continue

        if min_rating is not None and d.rating < min_rating:
            continue

        if max_spice is not None and d.spice_level > max_spice:
            continue

        eta, travel_min, prep_min, dist_km = dish_eta(origin_lat, origin_lng, r.lat, r.lng, d.prep_minutes)

        reasons = check_dish_eligibility(
            dish_veg_type=d.veg_type,
            dish_jain_friendly=d.jain_friendly,
            dish_allergens=d.allergens,
            dish_spice_level=d.spice_level,
            dish_price=d.price,
            restaurant_is_open=r.is_open,
            restaurant_city=r.city,
            user_city=profile.city,
            effective_diet=eff_diet,
            excluded_allergens=eff_allergens,
            min_spice=min_spice,
            max_price=max_price,
            max_eta_minutes=max_eta_minutes,
            eta_minutes=eta,
        )
        if reasons:
            continue

        total_for_qty = d.price * quantity
        if budget_exceeded(total_for_qty, cap_total, cap_strict):
            continue

        matched_rows.append({
            "dish_id": d.id,
            "restaurant_id": r.id,
            "restaurant_name": r.name,
            "restaurant_rating": r.rating,
            "cuisine": r.cuisine,
            "name": d.name,
            "veg_type": d.veg_type,
            "jain_friendly": d.jain_friendly,
            "allergens": d.allergens,
            "spice_level": d.spice_level,
            "price": d.price,
            "total_price": total_for_qty,
            "quantity": quantity,
            "rating": d.rating,
            "prep_minutes": prep_min,
            "travel_minutes": travel_min,
            "eta_minutes": eta,
            "distance_km": dist_km,
            "eta_label": "estimated",
        })

    # Rank: dish rating DESC, ETA ASC, price ASC, dish_id ASC
    matched_rows.sort(key=lambda x: (-x["rating"], x["eta_minutes"], x["price"], x["dish_id"]))

    # Group by restaurant preserving best dish order
    grouped: dict[str, dict[str, Any]] = {}
    for row in matched_rows:
        rid = row["restaurant_id"]
        if rid not in grouped:
            if len(grouped) >= limit:
                continue
            r = r_map[rid]
            grouped[rid] = {
                "restaurant_id": r.id,
                "name": r.name,
                "city": r.city,
                "cuisine": r.cuisine,
                "rating": r.rating,
                "is_open": r.is_open,
                "open_hours": r.open_hours,
                "price_band": r.price_band,
                "eta_minutes": row["eta_minutes"],
                "travel_minutes": row["travel_minutes"],
                "distance_km": row["distance_km"],
                "matches": [],
            }
        # NOTE: deliberately NEVER include r.description!
        grouped[rid]["matches"].append({
            "dish_id": row["dish_id"],
            "name": row["name"],
            "veg_type": row["veg_type"],
            "jain_friendly": row["jain_friendly"],
            "allergens": row["allergens"],
            "spice_level": row["spice_level"],
            "price": row["price"],
            "total_price": row["total_price"],
            "rating": row["rating"],
            "prep_minutes": row["prep_minutes"],
            "travel_minutes": row["travel_minutes"],
            "eta_minutes": row["eta_minutes"],
            "distance_km": row["distance_km"],
        })

    return {
        "city": profile.city,
        "effective_diet": eff_diet,
        "excluded_allergens": eff_allergens,
        "effective_budget": cap_total,
        "budget_strict_lt": cap_strict,
        "budget_capped_by_profile": budget_capped_by_profile,
        "origin_source": origin_source,
        "restaurants": list(grouped.values()),
        "total_matching_dishes": len(matched_rows),
    }


def get_menu(
    db: Database,
    sess: Session,
    *,
    user_id: str,
    restaurant_id: str,
    eligible_only: bool = False,
) -> dict[str, Any]:
    """Return menu for a restaurant with per-dish eligibility and reasons. Excludes description."""
    profile = sess.get(Profile, user_id)
    if profile is None:
        raise CommerceError("PROFILE_NOT_FOUND", "User profile not found.", http_status=404)

    restaurant = sess.get(Restaurant, restaurant_id)
    if restaurant is None:
        raise CommerceError("RESTAURANT_NOT_FOUND", f"Restaurant '{restaurant_id}' not found.", http_status=404)

    origin_lat, origin_lng, origin_source = get_user_origin(db, sess, profile)
    eff_diet = intersect_diet(profile.diet)
    eff_allergens = union_allergens(profile.allergens, None)

    dishes = (
        sess.execute(
            select(Dish).where(Dish.restaurant_id == restaurant_id).order_by(Dish.id.asc())
        )
        .scalars()
        .all()
    )

    items: list[dict[str, Any]] = []
    for d in dishes:
        eta, travel_min, prep_min, dist_km = dish_eta(origin_lat, origin_lng, restaurant.lat, restaurant.lng, d.prep_minutes)
        reasons = check_dish_eligibility(
            dish_veg_type=d.veg_type,
            dish_jain_friendly=d.jain_friendly,
            dish_allergens=d.allergens,
            dish_spice_level=d.spice_level,
            dish_price=d.price,
            restaurant_is_open=restaurant.is_open,
            restaurant_city=restaurant.city,
            user_city=profile.city,
            effective_diet=eff_diet,
            excluded_allergens=eff_allergens,
        )
        eligible = len(reasons) == 0
        if eligible_only and not eligible:
            continue
        items.append({
            "dish_id": d.id,
            "name": d.name,
            "veg_type": d.veg_type,
            "jain_friendly": d.jain_friendly,
            "allergens": d.allergens,
            "spice_level": d.spice_level,
            "price": d.price,
            "rating": d.rating,
            "prep_minutes": prep_min,
            "travel_minutes": travel_min,
            "eta_minutes": eta,
            "distance_km": dist_km,
            "eligible": eligible,
            "reasons": reasons,
        })

    return {
        "restaurant": {
            "restaurant_id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "rating": restaurant.rating,
            "open_hours": restaurant.open_hours,
            "price_band": restaurant.price_band,
            "is_open": restaurant.is_open,
        },
        "is_open": restaurant.is_open,
        "origin_source": origin_source,
        "effective_diet": eff_diet,
        "excluded_allergens": eff_allergens,
        "effective_budget": profile.budget,
        "dishes": items,
    }
