"""Transactional checkout path: preview_order and place_order with 2-stage >₹2,000 approval."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.commerce.cart import _first_blocker_error, build_cart_snapshot, invalidate_active_previews
from app.commerce.errors import CommerceError
from app.config import Clock, Settings, ensure_utc
from app.security import generate_token, hash_token
from app.store import Cart, CartLine, Database, Order, OrderItem, Preview, Profile


def preview_order(
    db: Database,
    sess: Session,
    clock: Clock,
    settings: Settings,
    *,
    user_id: str,
) -> dict[str, Any]:
    """Build an immutable preview snapshot and issue a 32-byte opaque confirmation_id.

    Never creates an order. Stores only the SHA-256 digest in the DB.
    """
    db.begin_immediate(sess, user_id)

    profile = sess.get(Profile, user_id)
    if profile is None:
        raise CommerceError("PROFILE_NOT_FOUND", "User profile not found.", http_status=404)

    cart_snap = build_cart_snapshot(db, sess, user_id=user_id)
    if not cart_snap["items"]:
        raise CommerceError("EMPTY_CART", "Your cart is empty. Add a dish before previewing.", http_status=400)

    if cart_snap["blockers"]:
        raise _first_blocker_error(
            cart_snap["blockers"],
            total=cart_snap["total"],
            budget=cart_snap["effective_limits"]["budget"],
            strict_lt=cart_snap["effective_limits"]["budget_strict_lt"],
        )

    now = clock.now()
    expires_at = now + timedelta(seconds=settings.preview_ttl_seconds)

    # Invalidate older active previews for this user
    invalidate_active_previews(sess, user_id, "SUPERSEDED", now)

    confirmation_id = generate_token(32)
    id_hash = hash_token(confirmation_id)
    address_summary = profile.address or f"Simulated delivery area, {profile.city}"
    requires_second = cart_snap["total"] > settings.high_value_threshold

    snapshot = {
        "user_id": user_id,
        "restaurant_id": cart_snap["restaurant_id"],
        "restaurant_name": cart_snap["restaurant_name"],
        "restaurant_city": cart_snap["restaurant_city"],
        "cart_version": cart_snap["version"],
        "profile_revision": profile.revision,
        "items": cart_snap["items"],
        "total": cart_snap["total"],
        "prep_minutes": cart_snap["prep_minutes"],
        "travel_minutes": cart_snap["travel_minutes"],
        "eta_minutes": cart_snap["eta_minutes"],
        "distance_km": cart_snap["distance_km"],
        "eta_label": "estimated",
        "origin_source": cart_snap["origin_source"],
        "effective_limits": cart_snap["effective_limits"],
        "allergen_note": cart_snap["allergen_note"],
        "address_summary": address_summary,
        "currency": "INR",
    }

    preview = Preview(
        id_hash=id_hash,
        user_id=user_id,
        cart_version=cart_snap["version"],
        profile_revision=profile.revision,
        snapshot_json=json.dumps(snapshot, sort_keys=True),
        stage=1,
        expires_at=expires_at,
        used_at=None,
        order_id=None,
        invalidated_reason=None,
        created_at=now,
    )
    sess.add(preview)
    sess.commit()

    return {
        "confirmation_id": confirmation_id,
        "expires_at": expires_at.isoformat(),
        "cart": cart_snap,
        "address_summary": address_summary,
        "requires_second_confirmation": requires_second,
        "stage": 1,
        "total": cart_snap["total"],
        "eta_minutes": cart_snap["eta_minutes"],
        "currency": "INR",
        "prompt": f"Place this order for ₹{cart_snap['total']}?",
    }


def place_order(
    db: Database,
    sess: Session,
    clock: Clock,
    settings: Settings,
    *,
    user_id: str,
    confirmation_id: str,
) -> dict[str, Any]:
    """Consume a valid preview confirmation ID atomically and either challenge (>₹2,000) or place order."""
    if not confirmation_id or not isinstance(confirmation_id, str) or len(confirmation_id.strip()) < 16:
        raise CommerceError(
            "INVALID_CONFIRMATION",
            "A valid confirmation_id from preview_order is required.",
            http_status=400,
        )

    id_hash = hash_token(confirmation_id.strip())
    db.begin_immediate(sess, user_id)
    now = clock.now()

    preview = sess.get(Preview, id_hash)
    # Reject missing and foreign previews identically
    if preview is None or preview.user_id != user_id:
        raise CommerceError(
            "INVALID_CONFIRMATION",
            "Confirmation ID is invalid or not found.",
            http_status=400,
        )

    if preview.used_at is not None:
        if preview.order_id:
            raise CommerceError(
                "ALREADY_USED",
                f"This confirmation ID has already been used for order {preview.order_id}.",
                http_status=409,
                details={"order_id": preview.order_id},
            )
        if preview.invalidated_reason == "STAGE_TWO_ISSUED":
            raise CommerceError(
                "ALREADY_USED",
                "This first confirmation ID was already consumed to issue a second confirmation challenge.",
                http_status=409,
            )
        if preview.invalidated_reason:
            raise CommerceError(
                "STALE_PREVIEW",
                f"This preview is no longer valid ({preview.invalidated_reason}). Please create a new preview.",
                http_status=409,
            )
        raise CommerceError(
            "ALREADY_USED",
            "This confirmation ID has already been used.",
            http_status=409,
        )

    expires_at = ensure_utc(preview.expires_at)
    assert expires_at is not None
    if expires_at <= now:
        preview.used_at = now
        preview.invalidated_reason = "EXPIRED"
        sess.commit()
        raise CommerceError(
            "EXPIRED_PREVIEW",
            "This order preview has expired (5-minute window). Please preview your cart again.",
            http_status=409,
        )

    profile = sess.get(Profile, user_id)
    cart = sess.get(Cart, user_id)
    if profile is None or cart is None:
        preview.used_at = now
        preview.invalidated_reason = "STATE_MISSING"
        sess.commit()
        raise CommerceError("STALE_PREVIEW", "Cart or profile is no longer available. Preview again.", http_status=409)

    if cart.version != preview.cart_version or profile.revision != preview.profile_revision:
        preview.used_at = now
        preview.invalidated_reason = "VERSION_MISMATCH"
        sess.commit()
        raise CommerceError(
            "STALE_PREVIEW",
            "Your cart or profile changed after this preview was issued. Please preview again.",
            http_status=409,
        )

    # Recompute current cart from DB and check against snapshot & full policy
    current_snap = build_cart_snapshot(db, sess, user_id=user_id)
    if not current_snap["items"]:
        preview.used_at = now
        preview.invalidated_reason = "EMPTY_CART"
        sess.commit()
        raise CommerceError("EMPTY_CART", "Your cart is now empty. Please add dishes and preview again.", http_status=400)

    if current_snap["blockers"]:
        preview.used_at = now
        preview.invalidated_reason = "POLICY_DRIFT"
        sess.commit()
        raise _first_blocker_error(
            current_snap["blockers"],
            total=current_snap["total"],
            budget=current_snap["effective_limits"]["budget"],
            strict_lt=current_snap["effective_limits"]["budget_strict_lt"],
        )

    stored_snap = preview.snapshot
    stored_lines = [(it["dish_id"], it["quantity"], it["unit_price"]) for it in stored_snap["items"]]
    current_lines = [(it["dish_id"], it["quantity"], it["unit_price"]) for it in current_snap["items"]]
    if (
        stored_snap["total"] != current_snap["total"]
        or stored_snap["restaurant_id"] != current_snap["restaurant_id"]
        or stored_lines != current_lines
    ):
        preview.used_at = now
        preview.invalidated_reason = "SNAPSHOT_DRIFT"
        sess.commit()
        raise CommerceError(
            "STALE_PREVIEW",
            "Menu prices or cart items changed since preview. Please review a new preview.",
            http_status=409,
        )

    # Atomically consume preview (conditional update requiring exactly 1 affected row)
    consume_res = sess.execute(
        update(Preview)
        .where(
            Preview.id_hash == id_hash,
            Preview.user_id == user_id,
            Preview.used_at.is_(None),
        )
        .values(used_at=now)
    )
    if consume_res.rowcount != 1:
        sess.rollback()
        raise CommerceError(
            "ALREADY_USED",
            "Confirmation ID was concurrently consumed. Please refresh your orders.",
            http_status=409,
        )

    total = current_snap["total"]

    # High-value (> ₹2,000) two-stage approval gate
    if preview.stage == 1 and total > settings.high_value_threshold:
        sess.execute(
            update(Preview)
            .where(Preview.id_hash == id_hash)
            .values(invalidated_reason="STAGE_TWO_ISSUED")
        )
        stage2_id = generate_token(32)
        stage2_hash = hash_token(stage2_id)
        stage2_preview = Preview(
            id_hash=stage2_hash,
            user_id=user_id,
            cart_version=preview.cart_version,
            profile_revision=preview.profile_revision,
            snapshot_json=preview.snapshot_json,
            stage=2,
            expires_at=expires_at,  # keep original expiry!
            used_at=None,
            order_id=None,
            invalidated_reason=None,
            created_at=now,
        )
        sess.add(stage2_preview)
        sess.commit()

        return {
            "status": "RECONFIRM_REQUIRED",
            "code": "RECONFIRM_REQUIRED",
            "confirmation_id": stage2_id,
            "total": total,
            "eta_minutes": current_snap["eta_minutes"],
            "address_summary": stored_snap["address_summary"],
            "expires_at": expires_at.isoformat(),
            "stage": 2,
            "requires_second_confirmation": True,
            "currency": "INR",
            "message": (
                f"This order is ₹{total} (above ₹{settings.high_value_threshold}). "
                f"Please confirm a second time to place this order for ₹{total}."
            ),
            "cart": current_snap,
        }

    # Commit PLACED order with immutable items and clear cart atomically
    order_id = f"ORD-{generate_token(8).upper()}"
    order = Order(
        id=order_id,
        user_id=user_id,
        preview_hash=id_hash,
        restaurant_id=current_snap["restaurant_id"],
        status="PLACED",
        total=total,
        eta_minutes=current_snap["eta_minutes"],
        placed_at=now,
        updated_at=now,
        snapshot_json=json.dumps(stored_snap, sort_keys=True),
    )
    sess.add(order)
    sess.flush()

    for it in current_snap["items"]:
        sess.add(
            OrderItem(
                order_id=order_id,
                dish_id=it["dish_id"],
                name=it["name"],
                veg_type=it["veg_type"],
                jain_friendly=bool(it["jain_friendly"]),
                allergens_json=json.dumps(it["allergens"]),
                spice_level=int(it["spice_level"]),
                unit_price=int(it["unit_price"]),
                qty=int(it["quantity"]),
                subtotal=int(it["subtotal"]),
                prep_minutes=int(it["prep_minutes"]),
                rating=float(it["rating"]),
            )
        )

    sess.execute(update(Preview).where(Preview.id_hash == id_hash).values(order_id=order_id))

    # Clear cart and increment version
    sess.execute(delete(CartLine).where(CartLine.user_id == user_id))
    cart.restaurant_id = None
    cart.constraints = {}
    cart.version += 1
    cart.updated_at = now

    sess.commit()

    return {
        "status": "PLACED",
        "terminal": False,
        "cancellable": True,
        "order_id": order_id,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": stored_snap.get("restaurant_name"),
        "items": current_snap["items"],
        "total": order.total,
        "eta_minutes": order.eta_minutes,
        "eta_label": "food_eta_estimate",
        "lifecycle_label": "accelerated_demo_time",
        "address_summary": stored_snap.get("address_summary"),
        "placed_at": ensure_utc(order.placed_at).isoformat(),  # type: ignore[union-attr]
        "updated_at": ensure_utc(order.updated_at).isoformat(),  # type: ignore[union-attr]
        "currency": "INR",
    }
