"""Order tracking, cancellation, and accelerated demo delivery status simulator."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.commerce.errors import CommerceError
from app.config import CANCELLABLE_STATUSES, TERMINAL_STATUSES, Clock, Settings, ensure_utc
from app.store import Database, Order, OrderItem

STATUS_RANK = {
    "PLACED": 0,
    "ACCEPTED": 1,
    "PREPARING": 2,
    "OUT_FOR_DELIVERY": 3,
    "DELIVERED": 4,
    "CANCELLED": 99,
}


def compute_simulated_status(
    placed_at: Any,
    current_status: str,
    now: Any,
    schedule: tuple[tuple[int, str], ...],
) -> str:
    """Forward-only accelerated demo timeline (0/15/35/60/90s)."""
    if current_status in TERMINAL_STATUSES:
        return current_status
    p_utc = ensure_utc(placed_at)
    n_utc = ensure_utc(now)
    assert p_utc is not None and n_utc is not None
    elapsed = max(0.0, (n_utc - p_utc).total_seconds())
    target = "PLACED"
    for secs, status in schedule:
        if elapsed >= secs:
            target = status
    if STATUS_RANK.get(target, 0) > STATUS_RANK.get(current_status, 0):
        return target
    return current_status


def refresh_order_status(sess: Session, order: Order, clock: Clock, settings: Settings) -> bool:
    """Advance order forward if elapsed time warrants it. Returns True if status changed."""
    now = clock.now()
    new_status = compute_simulated_status(
        order.placed_at, order.status, now, settings.delivery_schedule_seconds
    )
    if new_status != order.status:
        order.status = new_status
        order.updated_at = now
        return True
    return False


def _serialize_order(sess: Session, order: Order, clock: Clock, settings: Settings) -> dict[str, Any]:
    rows = (
        sess.execute(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id.asc()))
        .scalars()
        .all()
    )
    snap = order.snapshot
    p_utc = ensure_utc(order.placed_at)
    u_utc = ensure_utc(order.updated_at)
    n_utc = clock.now()
    assert p_utc is not None and u_utc is not None
    elapsed = max(0, int((n_utc - p_utc).total_seconds()))

    timeline = []
    for secs, st in settings.delivery_schedule_seconds:
        reached = order.status != "CANCELLED" and STATUS_RANK.get(order.status, -1) >= STATUS_RANK.get(st, 99)
        timeline.append({"status": st, "at_second": secs, "reached": reached})

    return {
        "order_id": order.id,
        "status": order.status,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": snap.get("restaurant_name"),
        "address_summary": snap.get("address_summary"),
        "items": [
            {
                "dish_id": r.dish_id,
                "name": r.name,
                "veg_type": r.veg_type,
                "jain_friendly": r.jain_friendly,
                "allergens": json.loads(r.allergens_json or "[]"),
                "spice_level": r.spice_level,
                "unit_price": r.unit_price,
                "quantity": r.qty,
                "subtotal": r.subtotal,
                "prep_minutes": r.prep_minutes,
                "rating": r.rating,
            }
            for r in rows
        ],
        "total": order.total,
        "eta_minutes": order.eta_minutes,
        "eta_label": "food_eta_estimate",
        "lifecycle_label": "accelerated_demo_time",
        "elapsed_seconds": elapsed,
        "cancellable": order.status in CANCELLABLE_STATUSES,
        "terminal": order.status in TERMINAL_STATUSES,
        "placed_at": p_utc.isoformat(),
        "updated_at": u_utc.isoformat(),
        "timeline": timeline,
        "currency": "INR",
    }


def track_order(
    db: Database,
    sess: Session,
    clock: Clock,
    settings: Settings,
    *,
    user_id: str,
    order_id: str,
) -> dict[str, Any]:
    """Return owner's order after forward-catching up simulated status.

    Rejects unknown and foreign order IDs identically.
    """
    order = sess.execute(
        select(Order).where(Order.id == order_id, Order.user_id == user_id).with_for_update()
    ).scalar_one_or_none()
    if order is None:
        raise CommerceError("ORDER_NOT_FOUND", "Order not found.", http_status=404)

    if refresh_order_status(sess, order, clock, settings):
        sess.commit()

    return _serialize_order(sess, order, clock, settings)


def list_orders(
    db: Database,
    sess: Session,
    clock: Clock,
    settings: Settings,
    *,
    user_id: str,
    limit: int = 20,
) -> list[dict[str, Any]]:
    orders = (
        sess.execute(
            select(Order)
            .where(Order.user_id == user_id)
            .order_by(Order.placed_at.desc()).with_for_update()
            .limit(limit)
        )
        .scalars()
        .all()
    )
    changed = False
    for order in orders:
        if refresh_order_status(sess, order, clock, settings):
            changed = True
    if changed:
        sess.commit()
    return [_serialize_order(sess, o, clock, settings) for o in orders]


def cancel_order(
    db: Database,
    sess: Session,
    clock: Clock,
    settings: Settings,
    *,
    user_id: str,
    order_id: str,
) -> dict[str, Any]:
    """Cancel an order only in PLACED or ACCEPTED after refreshing status in transaction.

    Repeated cancellations have no additional effect. Rejects unknown and foreign IDs identically.
    """
    db.begin_immediate(sess, user_id)

    order = sess.execute(
        select(Order).where(Order.id == order_id, Order.user_id == user_id).with_for_update()
    ).scalar_one_or_none()
    if order is None:
        raise CommerceError("ORDER_NOT_FOUND", "Order not found.", http_status=404)

    changed = refresh_order_status(sess, order, clock, settings)

    if order.status == "CANCELLED":
        if changed:
            sess.commit()
        data = _serialize_order(sess, order, clock, settings)
        data["already_cancelled"] = True
        return data

    if order.status not in CANCELLABLE_STATUSES:
        if changed:
            sess.commit()
        raise CommerceError(
            "TOO_LATE",
            f"Order {order.id} is already {order.status} and can no longer be cancelled.",
            http_status=409,
            details={"order_id": order.id, "status": order.status},
        )

    order.status = "CANCELLED"
    order.updated_at = clock.now()
    sess.commit()

    data = _serialize_order(sess, order, clock, settings)
    data["already_cancelled"] = False
    return data


def advance_all_active_orders(db: Database, clock: Clock, settings: Settings) -> list[tuple[str, str, str]]:
    """Advance all non-terminal orders forward. Returns list of (user_id, order_id, new_status)."""
    changed_events: list[tuple[str, str, str]] = []
    with db.session() as sess:
        orders = (
            sess.execute(select(Order).where(Order.status.notin_(TERMINAL_STATUSES)).with_for_update(skip_locked=True))
            .scalars()
            .all()
        )
        for order in orders:
            if refresh_order_status(sess, order, clock, settings):
                changed_events.append((order.user_id, order.id, order.status))
        if changed_events:
            sess.commit()
    return changed_events
