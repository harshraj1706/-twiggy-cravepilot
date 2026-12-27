"""Transactional cart operations: view, add, set, remove, and atomic swap."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.commerce.catalogue import get_user_origin
from app.commerce.errors import CommerceError
from app.commerce.policy import (
    allergen_safety_note,
    budget_exceeded,
    check_dish_eligibility,
    effective_budget,
    haversine_km,
    intersect_diet,
    travel_minutes,
    union_allergens,
)
from app.config import Clock, ensure_utc
from app.store import Cart, CartLine, Database, Dish, Preview, Profile, Restaurant


def _get_or_create_cart(sess: Session, user_id: str, clock: Clock) -> Cart:
    cart = sess.get(Cart, user_id)
    if cart is None:
        cart = Cart(
            user_id=user_id,
            restaurant_id=None,
            version=1,
            constraints_json="{}",
            updated_at=clock.now(),
        )
        sess.add(cart)
        sess.flush()
    return cart


def _merge_constraints(
    profile: Profile,
    existing: dict[str, Any],
    incoming: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge cart-level constraints conservatively (never weaken profile or existing hard limits)."""
    merged = dict(existing or {})
    if not incoming:
        return merged

    if incoming.get("diet"):
        base_diet = merged.get("diet") or profile.diet
        merged["diet"] = intersect_diet(base_diet, str(incoming["diet"]))

    if incoming.get("veg") is True:
        base_diet = merged.get("diet") or profile.diet
        merged["diet"] = intersect_diet(base_diet, veg_flag=True)

    if incoming.get("exclude_allergens"):
        req_algs = list(incoming["exclude_allergens"])
        merged["exclude_allergens"] = union_allergens(
            merged.get("exclude_allergens") or [], req_algs
        )

    if incoming.get("max_total") is not None:
        raw_cap = incoming["max_total"]
        if not isinstance(raw_cap, int) or isinstance(raw_cap, bool) or raw_cap <= 0:
            raise CommerceError("INVALID_BUDGET", "max_total must be a positive integer.", http_status=400)
        strict_lt = bool(incoming.get("max_total_strict", False))
        # Only tighten, never exceed saved profile budget
        cur_cap = merged.get("max_total")
        cur_strict = bool(merged.get("max_total_strict", False))
        if cur_cap is None:
            merged["max_total"] = min(raw_cap, profile.budget)
            merged["max_total_strict"] = strict_lt if raw_cap <= profile.budget else False
        elif raw_cap < cur_cap:
            merged["max_total"] = min(raw_cap, profile.budget)
            merged["max_total_strict"] = strict_lt
        elif raw_cap == cur_cap:
            merged["max_total_strict"] = cur_strict or strict_lt

    if incoming.get("max_eta_minutes") is not None:
        raw_eta = incoming["max_eta_minutes"]
        if not isinstance(raw_eta, int) or isinstance(raw_eta, bool) or raw_eta <= 0:
            raise CommerceError("INVALID_ETA", "max_eta_minutes must be a positive integer.", http_status=400)
        cur_eta = merged.get("max_eta_minutes")
        merged["max_eta_minutes"] = raw_eta if cur_eta is None else min(cur_eta, raw_eta)

    if incoming.get("min_spice") is not None:
        raw_spice = incoming["min_spice"]
        if not isinstance(raw_spice, int) or isinstance(raw_spice, bool) or not (0 <= raw_spice <= 5):
            raise CommerceError("INVALID_SPICE", "min_spice must be an integer between 0 and 5.", http_status=400)
        merged["min_spice"] = raw_spice

    if incoming.get("max_spice") is not None:
        raw_max_spice = incoming["max_spice"]
        if not isinstance(raw_max_spice, int) or isinstance(raw_max_spice, bool) or not (0 <= raw_max_spice <= 5):
            raise CommerceError("INVALID_SPICE", "max_spice must be an integer between 0 and 5.", http_status=400)
        merged["max_spice"] = raw_max_spice
        # Replace conflicting min_spice when user explicitly requests milder/less spicy
        if merged.get("min_spice") is not None and merged["min_spice"] > raw_max_spice:
            del merged["min_spice"]

    return merged


def _effective_limits(profile: Profile, constraints: dict[str, Any]) -> dict[str, Any]:
    eff_diet = intersect_diet(profile.diet, constraints.get("diet"))
    eff_allergens = union_allergens(profile.allergens, constraints.get("exclude_allergens"))
    cap, strict_lt = effective_budget(
        profile.budget,
        constraints.get("max_total"),
        bool(constraints.get("max_total_strict", False)),
    )
    return {
        "diet": eff_diet,
        "excluded_allergens": eff_allergens,
        "budget": cap,
        "saved_budget": profile.budget,
        "budget_strict_lt": strict_lt,
        "max_eta_minutes": constraints.get("max_eta_minutes"),
        "min_spice": constraints.get("min_spice"),
        "max_spice": constraints.get("max_spice"),
    }


def build_cart_snapshot(
    db: Database,
    sess: Session,
    *,
    user_id: str,
    proposed_lines: dict[str, int] | None = None,
    proposed_restaurant_id: str | None = None,
    proposed_constraints: dict[str, Any] | None = None,
    version_override: int | None = None,
) -> dict[str, Any]:
    """Compute a complete cart view & policy blockers without mutating the database."""
    profile = sess.get(Profile, user_id)
    if profile is None:
        raise CommerceError("PROFILE_NOT_FOUND", "User profile not found.", http_status=404)

    cart = sess.get(Cart, user_id)
    version = version_override if version_override is not None else (cart.version if cart else 1)

    if proposed_lines is not None:
        line_map = {did: qty for did, qty in proposed_lines.items() if qty > 0}
        rest_id = proposed_restaurant_id
        constraints = dict(proposed_constraints if proposed_constraints is not None else (cart.constraints if cart else {}))
    else:
        if cart is None:
            line_map = {}
            rest_id = None
            constraints = {}
        else:
            rows = sess.execute(select(CartLine).where(CartLine.user_id == user_id)).scalars().all()
            line_map = {row.dish_id: row.qty for row in rows if row.qty > 0}
            rest_id = cart.restaurant_id if line_map else None
            constraints = cart.constraints if line_map else {}

    limits = _effective_limits(profile, constraints)
    origin_lat, origin_lng, origin_source = get_user_origin(db, sess, profile)

    if not line_map:
        return {
            "version": version,
            "restaurant_id": None,
            "restaurant_name": None,
            "items": [],
            "item_count": 0,
            "total": 0,
            "prep_minutes": 0,
            "travel_minutes": 0,
            "eta_minutes": 0,
            "distance_km": 0.0,
            "eta_label": "estimated",
            "origin_source": origin_source,
            "effective_limits": limits,
            "allergen_note": allergen_safety_note(limits["excluded_allergens"]),
            "blockers": [],
            "currency": "INR",
        }

    # Fetch all dishes
    dishes = sess.execute(select(Dish).where(Dish.id.in_(list(line_map.keys())))).scalars().all()
    d_map = {d.id: d for d in dishes}
    missing = set(line_map.keys()) - set(d_map.keys())
    if missing:
        raise CommerceError("DISH_NOT_FOUND", f"Dish not found: {', '.join(sorted(missing))}", http_status=404)

    rest_ids = {d.restaurant_id for d in dishes}
    if len(rest_ids) > 1:
        raise CommerceError(
            "DIFFERENT_RESTAURANT",
            "A cart can contain dishes from only one restaurant at a time.",
            http_status=400,
        )
    actual_rest_id = next(iter(rest_ids))
    if rest_id and rest_id != actual_rest_id:
        raise CommerceError(
            "DIFFERENT_RESTAURANT",
            "A cart can contain dishes from only one restaurant at a time.",
            http_status=400,
        )

    restaurant = sess.get(Restaurant, actual_rest_id)
    if restaurant is None:
        raise CommerceError("RESTAURANT_NOT_FOUND", f"Restaurant '{actual_rest_id}' not found.", http_status=404)

    dist_km = round(haversine_km(origin_lat, origin_lng, restaurant.lat, restaurant.lng), 3)
    t_min = travel_minutes(origin_lat, origin_lng, restaurant.lat, restaurant.lng)
    max_prep = max(d_map[did].prep_minutes for did in line_map)
    total_eta = t_min + max_prep

    items: list[dict[str, Any]] = []
    blockers: list[str] = []
    total = 0

    for did in sorted(line_map.keys()):
        d = d_map[did]
        qty = line_map[did]
        subtotal = d.price * qty
        total += subtotal
        reasons = check_dish_eligibility(
            dish_veg_type=d.veg_type,
            dish_jain_friendly=d.jain_friendly,
            dish_allergens=d.allergens,
            dish_spice_level=d.spice_level,
            dish_price=d.price,
            restaurant_is_open=restaurant.is_open,
            restaurant_city=restaurant.city,
            user_city=profile.city,
            effective_diet=limits["diet"],
            excluded_allergens=limits["excluded_allergens"],
            min_spice=limits["min_spice"],
        )
        if limits.get("max_spice") is not None and d.spice_level > limits["max_spice"]:
            reasons.append(f"SPICE_TOO_HIGH: spice level {d.spice_level} > {limits['max_spice']}")
        for r in reasons:
            blockers.append(f"{d.id}: {r}")

        items.append({
            "dish_id": d.id,
            "name": d.name,
            "veg_type": d.veg_type,
            "jain_friendly": d.jain_friendly,
            "allergens": d.allergens,
            "spice_level": d.spice_level,
            "unit_price": d.price,
            "quantity": qty,
            "subtotal": subtotal,
            "prep_minutes": d.prep_minutes,
            "rating": d.rating,
        })

    if budget_exceeded(total, limits["budget"], limits["budget_strict_lt"]):
        op = "<" if limits["budget_strict_lt"] else "≤"
        gap = total - limits["budget"] + (1 if limits["budget_strict_lt"] else 0)
        blockers.append(
            f"BUDGET_EXCEEDED: cart total ₹{total} exceeds limit {op} ₹{limits['budget']} (over by ₹{gap})"
        )

    if limits.get("max_eta_minutes") is not None and total_eta > limits["max_eta_minutes"]:
        blockers.append(
            f"ETA_EXCEEDS_MAX: estimated ETA {total_eta} min exceeds limit {limits['max_eta_minutes']} min"
        )

    return {
        "version": version,
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "restaurant_city": restaurant.city,
        "restaurant_cuisine": restaurant.cuisine,
        "items": items,
        "item_count": sum(it["quantity"] for it in items),
        "total": total,
        "prep_minutes": max_prep,
        "travel_minutes": t_min,
        "eta_minutes": total_eta,
        "distance_km": dist_km,
        "eta_label": "estimated",
        "origin_source": origin_source,
        "effective_limits": limits,
        "allergen_note": allergen_safety_note(limits["excluded_allergens"]),
        "blockers": blockers,
        "currency": "INR",
    }


def view_cart(db: Database, sess: Session, *, user_id: str) -> dict[str, Any]:
    return build_cart_snapshot(db, sess, user_id=user_id)


def invalidate_active_previews(sess: Session, user_id: str, reason: str, now_dt: Any) -> int:
    stmt = (
        update(Preview)
        .where(
            Preview.user_id == user_id,
            Preview.used_at.is_(None),
        )
        .values(used_at=now_dt, invalidated_reason=reason)
    )
    result = sess.execute(stmt)
    return int(result.rowcount or 0)


def _first_blocker_error(blockers: list[str], *, total: int, budget: int, strict_lt: bool) -> CommerceError:
    joined = "; ".join(blockers)
    first = blockers[0]
    if "RESTAURANT_CLOSED" in first:
        return CommerceError("RESTAURANT_CLOSED", joined, http_status=400, details={"blockers": blockers})
    if "CITY_MISMATCH" in first:
        return CommerceError("CITY_MISMATCH", joined, http_status=400, details={"blockers": blockers})
    if "ALLERGEN_CONFLICT" in first:
        return CommerceError("ALLERGEN_CONFLICT", joined, http_status=400, details={"blockers": blockers})
    if "DIET_VIOLATION" in first or "NOT_JAIN_FRIENDLY" in first:
        return CommerceError("DIET_VIOLATION", joined, http_status=400, details={"blockers": blockers})
    if "BUDGET_EXCEEDED" in first:
        gap = total - budget + (1 if strict_lt else 0)
        return CommerceError(
            "BUDGET_EXCEEDED",
            joined,
            http_status=400,
            details={"blockers": blockers, "total": total, "budget": budget, "gap": gap},
        )
    if "ETA_EXCEEDS_MAX" in first:
        return CommerceError("ETA_EXCEEDS_MAX", joined, http_status=400, details={"blockers": blockers})
    if "SPICE_TOO_LOW" in first or "SPICE_TOO_HIGH" in first:
        return CommerceError("SPICE_CONSTRAINT_VIOLATION", joined, http_status=400, details={"blockers": blockers})
    return CommerceError("POLICY_VIOLATION", joined, http_status=400, details={"blockers": blockers})


def edit_cart(
    db: Database,
    sess: Session,
    clock: Clock,
    *,
    user_id: str,
    dish_id: str,
    quantity: int = 1,
    action: str = "add",
    replace_dish_id: str | None = None,
    expected_version: int | None = None,
    constraints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Perform an atomic, policy-checked cart edit (add, set, remove, swap)."""
    if action not in ("add", "set", "remove", "swap"):
        raise CommerceError(
            "INVALID_ACTION",
            f"Unsupported cart action '{action}'. Use add, set, remove, or swap.",
            http_status=400,
        )

    if action != "remove":
        if not isinstance(quantity, int) or isinstance(quantity, bool) or not (1 <= quantity <= 99):
            raise CommerceError(
                "INVALID_QUANTITY",
                "Quantity must be a strict integer between 1 and 99.",
                http_status=400,
            )

    if action == "swap" and not replace_dish_id:
        raise CommerceError(
            "MISSING_REPLACE_DISH",
            "swap action requires replace_dish_id.",
            http_status=400,
        )

    if expected_version is not None and (not isinstance(expected_version, int) or isinstance(expected_version, bool)):
        raise CommerceError("INVALID_VERSION", "expected_version must be an integer.", http_status=400)

    db.begin_immediate(sess, user_id)

    profile = sess.get(Profile, user_id)
    if profile is None:
        raise CommerceError("PROFILE_NOT_FOUND", "User profile not found.", http_status=404)

    cart = _get_or_create_cart(sess, user_id, clock)
    if expected_version is not None and cart.version != expected_version:
        raise CommerceError(
            "CART_VERSION_CONFLICT",
            f"Cart version mismatch: expected {expected_version}, current {cart.version}. Refresh cart and retry.",
            http_status=409,
            details={"expected_version": expected_version, "current_version": cart.version},
        )

    # Load current cart lines
    rows = sess.execute(select(CartLine).where(CartLine.user_id == user_id)).scalars().all()
    proposed: dict[str, int] = {r.dish_id: r.qty for r in rows}

    # Validate dish exists
    dish = sess.get(Dish, dish_id)
    if dish is None:
        raise CommerceError("DISH_NOT_FOUND", f"Dish '{dish_id}' not found.", http_status=404)

    proposed_constraints = _merge_constraints(profile, cart.constraints if proposed else {}, constraints)

    if action == "add":
        new_qty = proposed.get(dish_id, 0) + quantity
        if new_qty > 99:
            raise CommerceError("INVALID_QUANTITY", "Cart line quantity cannot exceed 99.", http_status=400)
        proposed[dish_id] = new_qty
        proposed_rest_id = cart.restaurant_id if cart.restaurant_id else dish.restaurant_id
        if proposed_rest_id != dish.restaurant_id:
            old_r = sess.get(Restaurant, proposed_rest_id)
            new_r = sess.get(Restaurant, dish.restaurant_id)
            old_name = old_r.name if old_r else proposed_rest_id
            new_name = new_r.name if new_r else dish.restaurant_id
            raise CommerceError(
                "DIFFERENT_RESTAURANT",
                f"Your cart has items from {old_name}. Would you like to replace your cart with {dish.name} from {new_name}, or keep your existing cart?",
                http_status=400,
                details={
                    "cart_restaurant_id": proposed_rest_id,
                    "cart_restaurant_name": old_name,
                    "dish_restaurant_id": dish.restaurant_id,
                    "dish_restaurant_name": new_name,
                    "dish_id": dish.id,
                    "dish_name": dish.name,
                    "quantity": quantity,
                    "action_required": "replace_or_keep",
                },
            )

    elif action == "set":
        proposed[dish_id] = quantity
        if cart.restaurant_id and cart.restaurant_id != dish.restaurant_id and any(k != dish_id for k in proposed):
            old_r = sess.get(Restaurant, cart.restaurant_id)
            new_r = sess.get(Restaurant, dish.restaurant_id)
            old_name = old_r.name if old_r else cart.restaurant_id
            new_name = new_r.name if new_r else dish.restaurant_id
            raise CommerceError(
                "DIFFERENT_RESTAURANT",
                f"Your cart has items from {old_name}. Would you like to replace your cart with {dish.name} from {new_name}, or keep your existing cart?",
                http_status=400,
                details={
                    "cart_restaurant_id": cart.restaurant_id,
                    "cart_restaurant_name": old_name,
                    "dish_restaurant_id": dish.restaurant_id,
                    "dish_restaurant_name": new_name,
                    "dish_id": dish.id,
                    "dish_name": dish.name,
                    "quantity": quantity,
                    "action_required": "replace_or_keep",
                },
            )
        proposed_rest_id = dish.restaurant_id if len(proposed) == 1 else (cart.restaurant_id or dish.restaurant_id)

    elif action == "remove":
        if dish_id not in proposed:
            raise CommerceError("LINE_NOT_IN_CART", f"Dish '{dish_id}' is not in your cart.", http_status=404)
        del proposed[dish_id]
        proposed_rest_id = cart.restaurant_id if proposed else None
        if not proposed:
            proposed_constraints = {}

    elif action == "swap":
        assert replace_dish_id is not None
        if replace_dish_id not in proposed:
            raise CommerceError(
                "LINE_NOT_IN_CART",
                f"Cannot swap: '{replace_dish_id}' is not in your cart.",
                http_status=404,
            )
        old_qty = proposed.pop(replace_dish_id)
        # Keep existing quantity unless caller explicitly requested a different one (>1 or explicit)
        swap_qty = quantity if quantity != 1 else old_qty
        # If dish_id already exists in proposed, combine quantities safely
        combined = proposed.get(dish_id, 0) + swap_qty
        if combined > 99:
            raise CommerceError("INVALID_QUANTITY", "Cart line quantity cannot exceed 99.", http_status=400)
        proposed[dish_id] = combined
        proposed_rest_id = dish.restaurant_id if not (len(proposed) > 1) else cart.restaurant_id
        if cart.restaurant_id and proposed_rest_id != dish.restaurant_id:
            raise CommerceError(
                "DIFFERENT_RESTAURANT",
                f"Cannot swap dish from {replace_dish_id} to {dish_id} across different restaurants while other items remain.",
                http_status=400,
            )
        proposed_rest_id = dish.restaurant_id

    # Validate the COMPLETE proposed cart BEFORE mutating any database row
    if proposed:
        snapshot = build_cart_snapshot(
            db,
            sess,
            user_id=user_id,
            proposed_lines=proposed,
            proposed_restaurant_id=proposed_rest_id,
            proposed_constraints=proposed_constraints,
            version_override=cart.version + 1,
        )
        if snapshot["blockers"]:
            raise _first_blocker_error(
                snapshot["blockers"],
                total=snapshot["total"],
                budget=snapshot["effective_limits"]["budget"],
                strict_lt=snapshot["effective_limits"]["budget_strict_lt"],
            )

    # All checks passed -> apply mutation atomically
    sess.execute(delete(CartLine).where(CartLine.user_id == user_id))
    for did, qty in proposed.items():
        sess.add(CartLine(user_id=user_id, dish_id=did, qty=qty))

    now = clock.now()
    cart.restaurant_id = proposed_rest_id if proposed else None
    cart.constraints = proposed_constraints if proposed else {}
    cart.version += 1
    cart.updated_at = now

    # Invalidate any active unused previews because cart changed
    invalidate_active_previews(sess, user_id, "CART_MODIFIED", now)
    sess.commit()

    return build_cart_snapshot(db, sess, user_id=user_id)


def rows_map(rows: list[CartLine]) -> dict[str, int]:
    return {r.dish_id: r.qty for r in rows}


def replace_cart(
    db: Database,
    sess: Session,
    clock: Clock,
    *,
    user_id: str,
    dish_id: str,
    quantity: int = 1,
    constraints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically replace the entire cart with one validated dish.

    Preserves the original cart completely if the proposed replacement fails ANY policy check.
    """
    if not isinstance(quantity, int) or isinstance(quantity, bool) or not (1 <= quantity <= 99):
        raise CommerceError(
            "INVALID_QUANTITY",
            "Quantity must be a strict integer between 1 and 99.",
            http_status=400,
        )

    db.begin_immediate(sess, user_id)

    profile = sess.get(Profile, user_id)
    if profile is None:
        raise CommerceError("PROFILE_NOT_FOUND", "User profile not found.", http_status=404)

    cart = _get_or_create_cart(sess, user_id, clock)
    dish = sess.get(Dish, dish_id)
    if dish is None:
        raise CommerceError("DISH_NOT_FOUND", f"Dish '{dish_id}' not found.", http_status=404)

    # Preserve safety rules (diet intersection, allergen union) when replacing cart!
    existing_c = cart.constraints or {}
    safety_base: dict[str, Any] = {}
    if existing_c.get("diet"):
        safety_base["diet"] = existing_c["diet"]
    if existing_c.get("exclude_allergens"):
        safety_base["exclude_allergens"] = list(existing_c["exclude_allergens"])
    proposed_constraints = _merge_constraints(profile, safety_base, constraints)

    proposed = {dish_id: quantity}
    snapshot = build_cart_snapshot(
        db,
        sess,
        user_id=user_id,
        proposed_lines=proposed,
        proposed_restaurant_id=dish.restaurant_id,
        proposed_constraints=proposed_constraints,
        version_override=cart.version + 1,
    )
    if snapshot["blockers"]:
        raise _first_blocker_error(
            snapshot["blockers"],
            total=snapshot["total"],
            budget=snapshot["effective_limits"]["budget"],
            strict_lt=snapshot["effective_limits"]["budget_strict_lt"],
        )

    # Validation passed -> replace cart atomically
    sess.execute(delete(CartLine).where(CartLine.user_id == user_id))
    sess.add(CartLine(user_id=user_id, dish_id=dish_id, qty=quantity))
    now = clock.now()
    cart.restaurant_id = dish.restaurant_id
    cart.constraints = proposed_constraints
    cart.version += 1
    cart.updated_at = now
    invalidate_active_previews(sess, user_id, "CART_MODIFIED", now)
    sess.commit()

    return build_cart_snapshot(db, sess, user_id=user_id)
