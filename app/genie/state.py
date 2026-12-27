"""Per-user, per-thread persistent conversation state and turn deduplication."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Clock, ensure_utc
from app.store import ConversationState, TurnDedup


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
