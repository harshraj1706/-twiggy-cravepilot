"""Per-user, per-thread persistent conversation state and turn deduplication."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.commerce.policy import effective_budget, intersect_diet, union_allergens
from app.config import Clock, ensure_utc
from app.store import Cart, ConversationState, Profile, TurnDedup


@dataclass
class ThreadState:
    current_constraints: dict[str, Any] = field(default_factory=dict)
    last_ranked_ids: list[dict[str, Any]] = field(default_factory=list)
    focused_dish_id: str | None = None
    focused_restaurant_id: str | None = None
    cart_version: int = 1
    pending_action: str | None = None  # awaiting_approval | awaiting_reconfirm | awaiting_clarification | awaiting_choice | None
    pending_confirmation_id: str | None = None
    pending_confirmation_expires_at: str | None = None
    pending_confirmation_stage: int = 0
    pending_confirmation_total: int = 0
    pending_confirmation_visible: bool = False
    pending_restaurant_query: str | None = None
    last_question: str | None = None
    last_order_id: str | None = None

    def clear_review(self) -> None:
        self.pending_confirmation_id = None
        self.pending_confirmation_expires_at = None
        self.pending_confirmation_stage = 0
        self.pending_confirmation_total = 0
        self.pending_confirmation_visible = False
        if self.pending_action in ("awaiting_approval", "awaiting_reconfirm"):
            self.pending_action = None

    def has_active_review(self, clock: Clock) -> bool:
        if not self.pending_confirmation_id or not self.pending_confirmation_visible:
            return False
        if self.pending_action not in ("awaiting_approval", "awaiting_reconfirm"):
            return False
        if self.pending_confirmation_expires_at:
            try:
                exp = ensure_utc(datetime.fromisoformat(self.pending_confirmation_expires_at))
                if exp and exp <= clock.now():
                    return False
            except ValueError:
                return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_constraints": self.current_constraints,
            "last_ranked_ids": self.last_ranked_ids,
            "focused_dish_id": self.focused_dish_id,
            "focused_restaurant_id": self.focused_restaurant_id,
            "cart_version": self.cart_version,
            "pending_action": self.pending_action,
            "pending_confirmation_id": self.pending_confirmation_id,
            "pending_confirmation_expires_at": self.pending_confirmation_expires_at,
            "pending_confirmation_stage": self.pending_confirmation_stage,
            "pending_confirmation_total": self.pending_confirmation_total,
            "pending_confirmation_visible": self.pending_confirmation_visible,
            "pending_restaurant_query": self.pending_restaurant_query,
            "last_question": self.last_question,
            "last_order_id": self.last_order_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ThreadState:
        return cls(
            current_constraints=dict(data.get("current_constraints") or {}),
            last_ranked_ids=list(data.get("last_ranked_ids") or []),
            focused_dish_id=data.get("focused_dish_id"),
            focused_restaurant_id=data.get("focused_restaurant_id"),
            cart_version=int(data.get("cart_version", 1)),
            pending_action=data.get("pending_action"),
            pending_confirmation_id=data.get("pending_confirmation_id"),
            pending_confirmation_expires_at=data.get("pending_confirmation_expires_at"),
            pending_confirmation_stage=int(data.get("pending_confirmation_stage", 0)),
            pending_confirmation_total=int(data.get("pending_confirmation_total", 0)),
            pending_confirmation_visible=bool(data.get("pending_confirmation_visible", False)),
            pending_restaurant_query=data.get("pending_restaurant_query"),
            last_question=data.get("last_question"),
            last_order_id=data.get("last_order_id"),
        )


def load_thread_state(sess: Session, user_id: str, thread_id: str) -> ThreadState:
    row = sess.execute(
        select(ConversationState).where(
            ConversationState.user_id == user_id,
            ConversationState.thread_id == thread_id,
        )
    ).scalar_one_or_none()
    if row is None:
        return ThreadState()
    try:
        return ThreadState.from_dict(json.loads(row.state_json or "{}"))
    except ValueError:
        return ThreadState()


def save_thread_state(sess: Session, user_id: str, thread_id: str, state: ThreadState, clock: Clock) -> None:
    row = sess.execute(
        select(ConversationState).where(
            ConversationState.user_id == user_id,
            ConversationState.thread_id == thread_id,
        )
    ).scalar_one_or_none()
    now = clock.now()
    if row is None:
        row = ConversationState(
            user_id=user_id,
            thread_id=thread_id,
            state_json=json.dumps(state.to_dict()),
            updated_at=now,
        )
        sess.add(row)
    else:
        row.state_json = json.dumps(state.to_dict())
        row.updated_at = now
    sess.commit()


def check_and_record_turn_id(
    sess: Session, user_id: str, thread_id: str, client_turn_id: str | None, clock: Clock
) -> bool:
    """Return True if this client_turn_id is a duplicate (already seen)."""
    if not client_turn_id:
        return False
    existing = sess.get(TurnDedup, (user_id, thread_id, client_turn_id))
    if existing is not None:
        return True
    sess.add(
        TurnDedup(
            user_id=user_id,
            thread_id=thread_id,
            client_turn_id=client_turn_id,
            created_at=clock.now(),
        )
    )
    sess.commit()
    return False


# Temporary meal preferences that may be reset without weakening permanent safety rules.
TEMPORARY_CONSTRAINT_KEYS = (
    "max_total",
    "max_total_strict",
    "max_eta_minutes",
    "min_spice",
    "max_spice",
    "cuisine",
    "exclude_desserts",
    "meal_time",
    "dish_terms",
    "quantity",
)


def merge_thread_constraints(
    existing: dict[str, Any] | None,
    incoming: dict[str, Any] | None,
    *,
    replace_spice: bool = False,
) -> dict[str, Any]:
    """Merge conversation constraints conservatively.

    Safety rules (diet intersection, allergen union) are ALWAYS preserved/strengthened.
    Temporary meal preferences update cleanly when explicitly changed.
    """
    merged = dict(existing or {})
    if not incoming:
        return merged

    if incoming.get("diet"):
        base_d = merged.get("diet")
        merged["diet"] = intersect_diet(str(base_d), str(incoming["diet"])) if base_d else str(incoming["diet"])

    if incoming.get("exclude_allergens"):
        merged["exclude_allergens"] = union_allergens(
            merged.get("exclude_allergens") or [], list(incoming["exclude_allergens"])
        )

    if incoming.get("max_total") is not None:
        merged["max_total"] = int(incoming["max_total"])
        merged["max_total_strict"] = bool(incoming.get("max_total_strict", False))

    if incoming.get("max_eta_minutes") is not None:
        merged["max_eta_minutes"] = int(incoming["max_eta_minutes"])

    if replace_spice:
        merged.pop("min_spice", None)
        merged.pop("max_spice", None)

    if incoming.get("min_spice") is not None:
        merged["min_spice"] = int(incoming["min_spice"])
        if merged.get("max_spice") is not None and merged["max_spice"] < merged["min_spice"]:
            merged.pop("max_spice", None)

    if incoming.get("max_spice") is not None:
        merged["max_spice"] = int(incoming["max_spice"])
        if merged.get("min_spice") is not None and merged["min_spice"] > merged["max_spice"]:
            merged.pop("min_spice", None)

    for key in ("cuisine", "exclude_desserts", "meal_time", "dish_terms", "quantity"):
        if key in incoming and incoming[key] is not None:
            merged[key] = incoming[key]

    return merged


def resolve_effective_constraints(
    sess: Session,
    user_id: str,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """Single source of truth combining Profile + active Cart + active ConversationState constraints."""
    profile = sess.get(Profile, user_id)
    if profile is None:
        return {}

    cart = sess.get(Cart, user_id)
    cart_c = cart.constraints if (cart and cart.restaurant_id) else {}

    thread_c: dict[str, Any] = {}
    if thread_id:
        row = sess.execute(
            select(ConversationState).where(
                ConversationState.user_id == user_id,
                ConversationState.thread_id == thread_id,
            )
        ).scalar_one_or_none()
        if row is not None:
            try:
                thread_c = dict(json.loads(row.state_json or "{}").get("current_constraints") or {})
            except ValueError:
                thread_c = {}
    else:
        latest = sess.execute(
            select(ConversationState)
            .where(ConversationState.user_id == user_id)
            .order_by(ConversationState.updated_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if latest is not None:
            try:
                thread_c = dict(json.loads(latest.state_json or "{}").get("current_constraints") or {})
            except ValueError:
                thread_c = {}

    eff_diet = profile.diet
    if cart_c.get("diet"):
        eff_diet = intersect_diet(eff_diet, str(cart_c["diet"]))
    if thread_c.get("diet"):
        eff_diet = intersect_diet(eff_diet, str(thread_c["diet"]))

    req_algs: list[str] = []
    if cart_c.get("exclude_allergens"):
        req_algs.extend(cart_c["exclude_allergens"])
    if thread_c.get("exclude_allergens"):
        req_algs.extend(thread_c["exclude_allergens"])
    eff_allergens = union_allergens(profile.allergens, req_algs)

    cap = int(profile.budget)
    strict_lt = False
    for src in (cart_c, thread_c):
        if src.get("max_total") is not None:
            new_cap, new_strict = effective_budget(
                cap, int(src["max_total"]), bool(src.get("max_total_strict", False))
            )
            if new_cap < cap:
                cap, strict_lt = new_cap, new_strict
            elif new_cap == cap:
                strict_lt = strict_lt or new_strict

    max_eta: int | None = None
    for src in (cart_c, thread_c):
        if src.get("max_eta_minutes") is not None:
            val = int(src["max_eta_minutes"])
            max_eta = val if max_eta is None else min(max_eta, val)

    # Prefer latest active conversation spice/cuisine/meal context, falling back to cart
    min_spice = thread_c.get("min_spice") if thread_c.get("min_spice") is not None else cart_c.get("min_spice")
    max_spice = thread_c.get("max_spice") if thread_c.get("max_spice") is not None else cart_c.get("max_spice")
    if min_spice is not None and max_spice is not None and int(min_spice) > int(max_spice):
        min_spice = None

    has_temporary = any(
        thread_c.get(k) is not None for k in TEMPORARY_CONSTRAINT_KEYS
    ) or (cap < int(profile.budget)) or strict_lt or (max_eta is not None) or (min_spice is not None) or (max_spice is not None)

    return {
        "diet": eff_diet,
        "excluded_allergens": eff_allergens,
        "budget": cap,
        "saved_budget": int(profile.budget),
        "budget_strict_lt": strict_lt,
        "max_eta_minutes": max_eta,
        "min_spice": int(min_spice) if min_spice is not None else None,
        "max_spice": int(max_spice) if max_spice is not None else None,
        "cuisine": thread_c.get("cuisine"),
        "exclude_desserts": bool(thread_c.get("exclude_desserts", False)),
        "meal_time": thread_c.get("meal_time"),
        "has_temporary_filters": has_temporary,
    }


def reset_temporary_constraints(
    sess: Session,
    user_id: str,
    thread_id: str | None,
    clock: Clock,
) -> dict[str, Any]:
    """Clear temporary meal filters while strictly preserving diet and allergen exclusions."""
    q = select(ConversationState).where(ConversationState.user_id == user_id)
    if thread_id:
        q = q.where(ConversationState.thread_id == thread_id)
    rows = sess.execute(q).scalars().all()
    now = clock.now()
    for row in rows:
        try:
            data = json.loads(row.state_json or "{}")
        except ValueError:
            data = {}
        cur = dict(data.get("current_constraints") or {})
        preserved: dict[str, Any] = {}
        if cur.get("diet"):
            preserved["diet"] = cur["diet"]
        if cur.get("exclude_allergens"):
            preserved["exclude_allergens"] = cur["exclude_allergens"]
        # A review issued under the old limits must not survive a reset.
        thread = ThreadState.from_dict(data)
        thread.clear_review()
        thread.last_ranked_ids = []
        thread.current_constraints = preserved
        data = thread.to_dict()
        row.state_json = json.dumps(data)
        row.updated_at = now

    # Also clear temporary meal preferences from Cart.constraints while preserving safety rules
    cart = sess.get(Cart, user_id)
    if cart is not None:
        cart_c = cart.constraints or {}
        preserved_cart: dict[str, Any] = {}
        if cart_c.get("diet"):
            preserved_cart["diet"] = cart_c["diet"]
        if cart_c.get("exclude_allergens"):
            preserved_cart["exclude_allergens"] = cart_c["exclude_allergens"]
        cart.constraints = preserved_cart
        cart.version += 1
        cart.updated_at = now

    sess.commit()
    return resolve_effective_constraints(sess, user_id, thread_id)
