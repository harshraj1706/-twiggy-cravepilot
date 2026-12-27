"""Genie conversational controller: typed decisions, ask vs act, edit-beats-approval, SSE streaming.

Security & correctness rules:
- All actions (including UI cart buttons and checkout) route through the authenticated MCP SDK client.
- Never holds a DB lock while awaiting HTTP/MCP or LLM calls.
- Never exposes raw confirmation_id to model input, URLs, client traces, or SSE payloads.
- Never lets model output authorize an order or override deterministic numbers/negation/allergies/diet.
- Never includes restaurant `description` in prompts, tool results, UI, or logs.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from typing import Any, AsyncIterator

from sqlalchemy import select

from app.commerce import cart as cart_svc
from app.commerce.errors import CommerceError
from app.commerce.policy import allergen_safety_note, is_dessert_dish, normalize_diet
from app.config import Clock, Settings, ensure_utc
from app.genie.llm import call_groq_interpret
from app.genie.mcp_client import GenieMCPClient, MCPToolOutcome
from app.genie.parser import ParsedRequest, parse_request
from app.genie.state import (
    ThreadState,
    check_and_record_turn_id,
    load_thread_state,
    merge_thread_constraints,
    save_thread_state,
)
from app.security import generate_token, hash_token
from app.store import AuthSession, Database, Order, Profile, Restaurant

# Per-user asyncio lock registry to serialize turns per user
_USER_LOCKS: dict[str, asyncio.Lock] = {}


def _get_user_lock(user_id: str) -> asyncio.Lock:
    lock = _USER_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _USER_LOCKS[user_id] = lock
    return lock


def sse_event(event: str, data: dict[str, Any]) -> str:
    """Format a single SSE frame."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _format_budget_phrase(total: int, effective_limits: dict[str, Any] | None, fallback_budget: int) -> str:
    """Single source of truth for displaying remaining budget against the active limit."""
    limits = effective_limits or {}
    cap = int(limits.get("budget") or fallback_budget)
    strict_lt = bool(limits.get("budget_strict_lt", False))
    saved_cap = int(limits.get("saved_budget") or fallback_budget)
    diff = cap - int(total)
    if strict_lt:
        if diff > 0:
            return f"₹{diff} below your ₹{cap} limit"
        return f"₹{abs(diff) + 1} over your under-₹{cap} limit"
    label = "limit" if cap < saved_cap else "budget"
    if diff >= 0:
        return f"₹{diff} left in your ₹{cap} {label}"
    return f"₹{abs(diff)} over your ₹{cap} {label}"


def _friendly_error_message(code: str | None, raw_message: str | None, details: dict[str, Any] | None = None) -> str:
    """Translate internal commerce codes into clear, polite conversational sentences."""
    c = (code or "").upper()
    d = details or {}
    msg = (raw_message or "").strip()

    if c == "DIFFERENT_RESTAURANT":
        old_n = d.get("cart_restaurant_name") or d.get("cart_restaurant_id") or "another restaurant"
        new_n = d.get("dish_restaurant_name") or d.get("dish_restaurant_id") or "this restaurant"
        dish_n = d.get("dish_name") or "this dish"
        return (
            f"Your cart currently has items from {old_n}. "
            f"Would you like to replace your cart with {dish_n} from {new_n}, or keep your existing cart?"
        )
    if c == "ALLERGEN_CONFLICT":
        return "I couldn't add that dish because it conflicts with your active allergen exclusion. Menu labels help filter dishes, though zero cross-contact cannot be guaranteed."
    if c == "DIET_VIOLATION":
        return "I couldn't add that dish because it doesn't match your active dietary preference."
    if c == "BUDGET_EXCEEDED":
        budget = d.get("budget")
        gap = d.get("gap")
        if budget is not None and gap is not None:
            return f"I kept your cart unchanged because that would exceed your ₹{budget} limit by ₹{gap}."
        return "I kept your cart unchanged because that exceeds your active budget limit."
    if c == "RESTAURANT_CLOSED":
        return "That restaurant is currently closed and cannot take orders right now."
    if c == "CITY_MISMATCH":
        return "That restaurant is outside your active delivery city."
    if c == "ETA_EXCEEDS_MAX":
        return "That change exceeds your active delivery time limit, so I kept your cart unchanged."
    if c == "EXPIRED_PREVIEW":
        return "That order preview has expired (5-minute window). Please review your cart again before confirming."
    if c == "STALE_PREVIEW":
        return "Your cart or profile changed after the last review, so please review the updated preview before ordering."
    if c == "ALREADY_USED":
        return "That confirmation was already used and cannot place a duplicate order."
    if c == "TOO_LATE":
        return "This order is already being prepared and can no longer be cancelled."
    if c == "ORDER_NOT_FOUND":
        return "I couldn't find that order under your account."
    if c == "EMPTY_CART":
        return "Your cart is empty. Add a dish first before reviewing your order."
    if c == "INVALID_QUANTITY":
        return "Please choose a whole quantity between 1 and 99."
    # Strip any internal "CODE: " prefix or JSON wrapper for fallback messages
    if msg.startswith("Error executing tool"):
        return "I couldn't complete that change. Your existing cart was kept unchanged."
    cleaned = re.sub(r"^[A-Z0-9_]+:\s*", "", msg)
    cleaned = re.sub(r"^D\d{4}:\s*[A-Z0-9_]+:\s*", "", cleaned)
    return cleaned or "I couldn't complete that change. Please try again."


def _safe_preview_payload(preview_data: dict[str, Any]) -> dict[str, Any]:
    """Strip raw confirmation_id before ever sending preview data to client/logs."""
    return {
        "expires_at": preview_data.get("expires_at"),
        "address_summary": preview_data.get("address_summary"),
        "requires_second_confirmation": bool(preview_data.get("requires_second_confirmation", False)),
        "stage": int(preview_data.get("stage", 1)),
        "total": preview_data.get("total"),
        "eta_minutes": preview_data.get("eta_minutes"),
        "cart": preview_data.get("cart"),
        "prompt": preview_data.get("prompt") or preview_data.get("message"),
        "currency": "INR",
    }


def _dish_option_card(restaurant: dict[str, Any], dish: dict[str, Any], effective_budget: int, qty: int = 1) -> dict[str, Any]:
    total = int(dish["price"]) * qty
    remaining = max(0, effective_budget - total)
    veg_label = {"veg": "Veg", "egg": "Egg", "nonveg": "Non-veg"}.get(dish["veg_type"], dish["veg_type"])
    jain_tag = " • Jain-friendly" if dish.get("jain_friendly") else ""
    algs = dish.get("allergens") or []
    alg_text = f"Contains: {', '.join(algs)}" if algs else "No tracked allergens listed"
    return {
        "dish_id": dish["dish_id"],
        "restaurant_id": restaurant["restaurant_id"],
        "restaurant_name": restaurant["name"],
        "cuisine": restaurant["cuisine"],
        "name": dish["name"],
        "price": dish["price"],
        "quantity": qty,
        "total_price": total,
        "remaining_budget": remaining,
        "rating": dish["rating"],
        "spice_level": dish["spice_level"],
        "veg_type": dish["veg_type"],
        "jain_friendly": bool(dish.get("jain_friendly")),
        "allergens": algs,
        "prep_minutes": dish["prep_minutes"],
        "travel_minutes": dish.get("travel_minutes", restaurant.get("travel_minutes", 0)),
        "eta_minutes": dish["eta_minutes"],
        "distance_km": dish.get("distance_km", restaurant.get("distance_km", 0.0)),
        "why": (
            f"{veg_label}{jain_tag} • {alg_text} • "
            f"Spice {dish['spice_level']}/5 • {dish['prep_minutes']}m prep + "
            f"{dish.get('travel_minutes', 0)}m travel = {dish['eta_minutes']}m est. ETA"
        ),
    }


def _flatten_top_options(search_data: dict[str, Any], qty: int = 1, limit: int = 3) -> list[dict[str, Any]]:
    eff_budget = int(search_data.get("effective_budget", 1000))
    all_rows: list[dict[str, Any]] = []
    for rest in search_data.get("restaurants") or []:
        for d in rest.get("matches") or []:
            all_rows.append(_dish_option_card(rest, d, eff_budget, qty=qty))
    all_rows.sort(key=lambda x: (-x["rating"], x["eta_minutes"], x["price"], x["dish_id"]))
    return all_rows[:limit]


def mint_genie_bearer(db: Database, clock: Clock, settings: Settings, user_id: str) -> tuple[str, str]:
    """Mint a short-lived user-scoped bearer token for loopback MCP calls. Returns (raw_token, token_hash)."""
    raw = generate_token(32)
    digest = hash_token(raw)
    now = clock.now()
    with db.session() as sess:
        sess.add(
            AuthSession(
                token_hash=digest,
                user_id=user_id,
                scope="genie",
                expires_at=now + timedelta(seconds=settings.genie_token_ttl_seconds),
                revoked_at=None,
                created_at=now,
            )
        )
        sess.commit()
    return raw, digest


def revoke_genie_bearer(db: Database, clock: Clock, token_hash: str) -> None:
    with db.session() as sess:
        row = sess.get(AuthSession, token_hash)
        if row and row.revoked_at is None:
            row.revoked_at = clock.now()
            sess.commit()


def _merge_llm_hints(parsed: ParsedRequest, llm_args: dict[str, Any] | None, user_text: str) -> ParsedRequest:
    """Validate optional LLM `interpret_request` hints against user text and merge conservatively."""
    if not llm_args:
        return parsed
    low = user_text.lower()
    # Never let LLM override standalone yes/no, numbers, diet, or allergens extracted deterministically
    if parsed.cuisine is None and isinstance(llm_args.get("cuisine"), str):
        c = llm_args["cuisine"].strip()
        if c and c.lower() in low:
            parsed.cuisine = c
    if not parsed.dish_terms and isinstance(llm_args.get("dish_terms"), list):
        for term in llm_args["dish_terms"]:
            if isinstance(term, str) and term.strip() and term.strip().lower() in low:
                parsed.dish_terms.append(term.strip().lower())
    if parsed.restaurant_name is None and isinstance(llm_args.get("restaurant_name"), str):
        rn = llm_args["restaurant_name"].strip()
        if rn and rn.lower() in low:
            parsed.restaurant_name = rn
    # Diet can only be added if user actually mentioned a stricter diet word
    if parsed.diet is None and isinstance(llm_args.get("diet"), str):
        d = llm_args["diet"].strip().lower()
        if d in ("veg", "jain", "eggetarian") and d in low:
            parsed.diet = d
    # Spice hint only if mentioned
    if parsed.min_spice is None and parsed.max_spice is None and isinstance(llm_args.get("spice"), str):
        sp = llm_args["spice"].lower()
        if sp == "spicy" and any(w in low for w in ("spicy", "hot", "teekha", "tikha")):
            parsed.min_spice = 4
            parsed.wants_more_spicy = True
        elif sp == "mild" and any(w in low for w in ("mild", "light", "kam teekha", "less spicy")):
            parsed.max_spice = 2
            parsed.wants_less_spicy = True
    parsed.parsed_by = "groq+local"
    return parsed


def _tool_summary(tool: str, args: dict[str, Any], outcome: MCPToolOutcome | None = None) -> str:
    if outcome is None:
        if tool == "search_restaurants":
            parts = []
            if args.get("query"):
                parts.append(f'"{args["query"]}"')
            if args.get("cuisine"):
                parts.append(args["cuisine"])
            if args.get("max_total"):
                parts.append(f"≤₹{args['max_total']}")
            if args.get("max_eta_minutes"):
                parts.append(f"≤{args['max_eta_minutes']}m")
            return "Searching menus" + (f" ({', '.join(parts)})" if parts else "")
        if tool == "get_menu":
            return f"Loading menu for {args.get('restaurant_id', '')}"
        if tool == "add_to_cart":
            act = args.get("action", "add")
            return f"Updating cart ({act} {args.get('dish_id', '')})"
        if tool == "view_cart":
            return "Refreshing cart"
        if tool == "preview_order":
            return "Building order preview"
        if tool == "place_order":
            return "Verifying approval and placing order"
        if tool == "track_order":
            return f"Tracking order {args.get('order_id', '')}"
        if tool == "cancel_order":
            return f"Cancelling order {args.get('order_id', '')}"
        return f"Running {tool}"

    if not outcome.ok:
        return f"{tool}: {outcome.error_code or 'failed'}"
    if tool == "search_restaurants":
        cnt = outcome.data.get("total_matching_dishes", 0)
        return f"Found {cnt} matching dishes"
    if tool == "get_menu":
        cnt = len(outcome.data.get("dishes") or [])
        return f"Loaded {cnt} menu items"
    if tool == "add_to_cart":
        tot = outcome.data.get("total", 0)
        return f"Cart updated (₹{tot})"
    if tool == "view_cart":
        tot = outcome.data.get("total", 0)
        cnt = outcome.data.get("item_count", 0)
        return f"Cart: {cnt} item(s), ₹{tot}"
    if tool == "preview_order":
        tot = outcome.data.get("total", 0)
        return f"Preview ready for ₹{tot}"
    if tool == "place_order":
        st = outcome.data.get("status", "DONE")
        if st == "RECONFIRM_REQUIRED":
            return "Second confirmation required (>₹2,000)"
        return f"Order {outcome.data.get('order_id', '')} placed"
    if tool == "track_order":
        return f"Order status: {outcome.data.get('status', '')}"
    if tool == "cancel_order":
        return f"Order status: {outcome.data.get('status', '')}"
    return "Done"


async def stream_chat_turn(
    *,
    db: Database,
    clock: Clock,
    settings: Settings,
    user_id: str,
    thread_id: str,
    message: str,
    bearer_token: str | None = None,
    client_turn_id: str | None = None,
    ui_action: dict[str, Any] | None = None,
) -> AsyncIterator[str]:
    """Run one serialized Genie chat turn and yield SSE frames."""
    lock = _get_user_lock(user_id)
    async with lock:
        # Dedup client_turn_id before any work
        with db.session() as sess:
            is_dup = check_and_record_turn_id(sess, user_id, thread_id, client_turn_id, clock)
            if is_dup:
                yield sse_event("text_delta", {"delta": "This message was already processed."})
                yield sse_event("done", {"turn_id": client_turn_id, "duplicate": True, "mcp_calls": 0})
                return
            profile = sess.get(Profile, user_id)
            if profile is None:
                yield sse_event("error", {"code": "PROFILE_NOT_FOUND", "message": "User profile not found."})
                yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": 0})
                return
            profile_city = profile.city
            profile_diet = profile.diet
            profile_allergens = profile.allergens
            profile_budget = profile.budget
            state = load_thread_state(sess, user_id, thread_id)

        # Mint short-lived loopback bearer if caller used cookie auth
        temp_token_hash: str | None = None
        active_bearer = bearer_token
        if not active_bearer:
            active_bearer, temp_token_hash = mint_genie_bearer(db, clock, settings, user_id)

        model_telemetry: dict[str, Any] = {
            "used": False,
            "model": "local-rules",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
        }
        mcp_calls = 0

        try:
            async with GenieMCPClient(settings.resolved_mcp_url(), active_bearer) as mcp:
                async def call_mcp(tool_name: str, tool_args: dict[str, Any]) -> tuple[MCPToolOutcome, list[str]]:
                    nonlocal mcp_calls
                    frames: list[str] = []
                    frames.append(sse_event("tool_start", {
                        "tool": tool_name,
                        "summary": _tool_summary(tool_name, tool_args),
                    }))
                    outcome = await mcp.call_tool(tool_name, tool_args)
                    mcp_calls = mcp.call_count
                    frames.append(sse_event("tool_end", {
                        "tool": tool_name,
                        "ok": outcome.ok,
                        "duration_ms": outcome.duration_ms,
                        "summary": _tool_summary(tool_name, tool_args, outcome),
                        "error_code": outcome.error_code,
                    }))
                    return outcome, frames

                def save_state() -> None:
                    with db.session() as sess:
                        save_thread_state(sess, user_id, thread_id, state, clock)

                # Helper to refresh cart and yield cart frame
                async def refresh_and_emit_cart() -> tuple[dict[str, Any] | None, list[str]]:
                    out, frames = await call_mcp("view_cart", {})
                    if out.ok:
                        state.cart_version = int(out.data.get("version", state.cart_version))
                        frames.append(sse_event("cart", out.data))
                        return out.data, frames
                    return None, frames

                # Helper to preview and emit safe preview frame
                async def build_and_emit_preview(prefix_msg: str = "", options: list[dict[str, Any]] | None = None) -> tuple[bool, list[str]]:
                    p_out, frames = await call_mcp("preview_order", {})
                    if not p_out.ok:
                        frames.append(sse_event("error", {
                            "code": p_out.error_code or "PREVIEW_FAILED",
                            "message": p_out.error_message or "Could not build order preview.",
                        }))
                        frames.append(sse_event("text_delta", {
                            "delta": p_out.error_message or "I could not build a preview for your cart."
                        }))
                        return False, frames

                    # Keep raw confirmation_id ONLY in private server-side state!
                    state.pending_confirmation_id = p_out.data.get("confirmation_id")
                    state.pending_confirmation_expires_at = p_out.data.get("expires_at")
                    state.pending_confirmation_stage = 1
                    state.pending_confirmation_total = int(p_out.data.get("total", 0))
                    state.pending_confirmation_visible = True
                    state.pending_action = "awaiting_approval"
                    save_state()

                    if options:
                        frames.append(sse_event("options", {"items": options}))
                    frames.append(sse_event("preview", _safe_preview_payload(p_out.data)))

                    total = int(p_out.data.get("total", 0))
                    eta = p_out.data.get("eta_minutes", 0)
                    cart_snap = p_out.data.get("cart") or {}
                    eff_limits = cart_snap.get("effective_limits") or {}
                    budget_phrase = _format_budget_phrase(total, eff_limits, profile_budget)
                    hv_note = (
                        f" Note: totals above ₹{settings.high_value_threshold} require a second confirmation."
                        if p_out.data.get("requires_second_confirmation")
                        else ""
                    )
                    reply = (
                        f"{prefix_msg}"
                        f"Total ₹{total}. {budget_phrase[0].upper() + budget_phrase[1:]}, "
                        f"estimated delivery in {eta} min.{hv_note} "
                        f"Place this order for ₹{total}?"
                    ).strip()
                    frames.append(sse_event("text_delta", {"delta": reply}))
                    return True, frames

                # ── 1) Structured UI actions (cart buttons, option clicks, checkout button) ──
                if ui_action and isinstance(ui_action, dict):
                    act = str(ui_action.get("type") or "")
                    if act == "confirm_review":
                        # Exact same safety gate as standalone yes!
                        if not state.has_active_review(clock):
                            state.clear_review()
                            save_state()
                            yield sse_event("text_delta", {
                                "delta": "That review is no longer active or has expired. Please preview your cart again."
                            })
                            yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                            return
                        p_out, frames = await call_mcp("place_order", {"confirmation_id": state.pending_confirmation_id})
                        for f in frames:
                            yield f
                        async for f in _handle_place_outcome(p_out, state, save_state, refresh_and_emit_cart, client_turn_id, mcp_calls, model_telemetry):
                            yield f
                        return

                    if act == "preview_cart":
                        _, frames = await build_and_emit_preview("Review ready. ")
                        for f in frames:
                            yield f
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    if act == "replace_cart":
                        state.clear_review()
                        dish_id = str(ui_action.get("dish_id") or "")
                        try:
                            qty = int(ui_action.get("quantity", 1))
                        except (TypeError, ValueError):
                            qty = 1
                        try:
                            with db.session() as sess:
                                new_cart = cart_svc.replace_cart(
                                    db,
                                    sess,
                                    clock,
                                    user_id=user_id,
                                    dish_id=dish_id,
                                    quantity=qty,
                                    constraints=state.current_constraints or None,
                                )
                        except CommerceError as err:
                            friendly = _friendly_error_message(err.code, err.message, err.details)
                            yield sse_event("error", {"code": err.code, "message": friendly, "details": err.details})
                            yield sse_event("text_delta", {"delta": f"I kept your existing cart unchanged. {friendly}"})
                            _, rframes = await refresh_and_emit_cart()
                            for f in rframes:
                                yield f
                            save_state()
                            yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                            return

                        state.focused_dish_id = dish_id
                        state.focused_restaurant_id = new_cart.get("restaurant_id")
                        state.cart_version = int(new_cart.get("version", state.cart_version))
                        yield sse_event("cart", new_cart)
                        _, pframes = await build_and_emit_preview(f"Replaced your cart with items from {new_cart.get('restaurant_name')}. ")
                        for f in pframes:
                            yield f
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    if act in ("add_dish", "set_qty", "remove_dish", "swap_dish"):
                        state.clear_review()
                        dish_id = str(ui_action.get("dish_id") or "")
                        qty = ui_action.get("quantity", 1)
                        try:
                            qty = int(qty)
                        except (TypeError, ValueError):
                            qty = 1
                        mcp_args: dict[str, Any] = {"dish_id": dish_id}
                        # Always attach active safety + conversation constraints (Bug 5: chat-only allergies!)
                        active_c = _cart_safe_constraints(state.current_constraints)
                        if act == "add_dish":
                            mcp_args["action"] = "add"
                            if active_c:
                                mcp_args["constraints"] = active_c
                            mcp_args["quantity"] = qty
                        elif act == "set_qty":
                            mcp_args["action"] = "set"
                            if active_c:
                                mcp_args["constraints"] = active_c
                            mcp_args["quantity"] = qty
                        elif act == "remove_dish":
                            mcp_args["action"] = "remove"
                        elif act == "swap_dish":
                            mcp_args["action"] = "swap"
                            mcp_args["replace_dish_id"] = str(ui_action.get("replace_dish_id") or "")
                            if active_c:
                                mcp_args["constraints"] = active_c
                            mcp_args["quantity"] = qty
                        if ui_action.get("expected_version") is not None:
                            mcp_args["expected_version"] = int(ui_action["expected_version"])

                        c_out, frames = await call_mcp("add_to_cart", mcp_args)
                        for f in frames:
                            yield f
                        if not c_out.ok:
                            details = c_out.data.get("details") or {}
                            friendly = _friendly_error_message(c_out.error_code, c_out.error_message, details)
                            yield sse_event("error", {"code": c_out.error_code or "CART_ERROR", "message": friendly, "details": details})
                            yield sse_event("text_delta", {"delta": friendly})
                            _, rframes = await refresh_and_emit_cart()
                            for f in rframes:
                                yield f
                            save_state()
                            yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                            return

                        state.focused_dish_id = dish_id if act != "remove_dish" else None
                        state.focused_restaurant_id = c_out.data.get("restaurant_id")
                        state.cart_version = int(c_out.data.get("version", state.cart_version))
                        yield sse_event("cart", c_out.data)
                        if c_out.data.get("items") and ui_action.get("preview", True):
                            _, pframes = await build_and_emit_preview("Updated your cart. ")
                            for f in pframes:
                                yield f
                        else:
                            save_state()
                            yield sse_event("text_delta", {"delta": "Your cart is now empty." if not c_out.data.get("items") else "Cart updated."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    if act == "cancel_order":
                        oid = str(ui_action.get("order_id") or state.last_order_id or "")
                        out, frames = await call_mcp("cancel_order", {"order_id": oid})
                        for f in frames:
                            yield f
                        if out.ok:
                            yield sse_event("order", out.data)
                            yield sse_event("text_delta", {"delta": f"Order {oid} is now {out.data.get('status')}."})
                        else:
                            yield sse_event("error", {"code": out.error_code or "CANCEL_FAILED", "message": out.error_message or "Cannot cancel order."})
                            yield sse_event("text_delta", {"delta": out.error_message or "Could not cancel order."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                # ── 2) Parse free-text message deterministically FIRST ──
                parsed = parse_request(message)

                # Handle standalone approval in code BEFORE any model call!
                if parsed.is_standalone_yes:
                    if not state.has_active_review(clock):
                        state.clear_review()
                        save_state()
                        reply = (
                            "Nahi, abhi koi active order review nahi hai. Pehle dish choose karein."
                            if parsed.is_hinglish
                            else "There is no active order review to confirm right now. Search or add a dish first."
                        )
                        yield sse_event("text_delta", {"delta": reply})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    p_out, frames = await call_mcp("place_order", {"confirmation_id": state.pending_confirmation_id})
                    for f in frames:
                        yield f
                    async for f in _handle_place_outcome(p_out, state, save_state, refresh_and_emit_cart, client_turn_id, mcp_calls, model_telemetry):
                        yield f
                    return

                # Handle standalone rejection in code BEFORE any model call!
                if parsed.is_standalone_no:
                    had_review = state.pending_confirmation_visible
                    state.clear_review()
                    save_state()
                    reply = (
                        "Theek hai, maine order cancel/skip kar diya. Koi order place nahi hua."
                        if parsed.is_hinglish
                        else ("Okay, I discarded that review. No order was placed." if had_review else "Okay, no order was placed. What would you like to eat instead?")
                    )
                    yield sse_event("text_delta", {"delta": reply})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # Any edit/new message invalidates an active review ("edit beats approval"!)
                if state.pending_confirmation_visible:
                    state.clear_review()
                    save_state()

                # Check optional Groq interpret_request ONLY for free text when key is configured
                if settings.groq_api_key and parsed.intent in ("browse", "order", "clarify") and not parsed.dish_id and not parsed.order_id:
                    llm_args, model_telemetry = await call_groq_interpret(message, settings)
                    parsed = _merge_llm_hints(parsed, llm_args, message)

                # Handle "yes, but change it" without concrete changes
                if parsed.has_edit_with_yes and parsed.is_ambiguous:
                    state.pending_action = "awaiting_clarification"
                    save_state()
                    yield sse_event("text_delta", {"delta": "I cancelled the approval so nothing was ordered. What would you like to change (quantity, spice level, or a different dish)?"})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # Handle unknown safety / untracked allergens BEFORE editing cart!
                if parsed.unknown_safety_terms:
                    state.pending_action = "awaiting_clarification"
                    save_state()
                    terms = ", ".join(parsed.unknown_safety_terms)
                    yield sse_event("text_delta", {
                        "delta": (
                            f"I cannot verify safety for {terms} from the restaurant menu data. "
                            "Our dataset only tracks dairy, egg, gluten, peanut, shellfish, soy, and tree_nut labels, "
                            "and cannot guarantee zero cross-contact. Should I search with a tracked exclusion instead, or stop here?"
                        )
                    })
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 2b) Immediately persist chat-only safety restrictions (Bug 5) ──
                if parsed.exclude_allergens or (parsed.diet and parsed.intent not in ("swap", "clear_cart")):
                    safety_incoming: dict[str, Any] = {}
                    if parsed.exclude_allergens:
                        safety_incoming["exclude_allergens"] = parsed.exclude_allergens
                    if parsed.diet:
                        safety_incoming["diet"] = parsed.diet
                    state.current_constraints = merge_thread_constraints(state.current_constraints, safety_incoming)
                    save_state()
                    yield sse_event("constraints", {"current_constraints": state.current_constraints})

                    # Pure safety statement (e.g. "I am allergic to peanuts.") without dish/cuisine/order request
                    is_pure_safety_statement = (
                        not parsed.dish_terms
                        and not parsed.cuisine
                        and not parsed.restaurant_name
                        and not parsed.restaurant_id
                        and not parsed.dish_id
                        and parsed.budget is None
                        and parsed.max_eta_minutes is None
                        and parsed.min_spice is None
                        and parsed.max_spice is None
                        and not parsed.meal_time
                        and not parsed.wants_dessert
                        and parsed.intent not in ("swap", "modify_qty", "clear_cart", "show_alternatives", "explain_recommendation", "view_cart", "track_order", "cancel_order", "repeat_usual")
                    )
                    if is_pure_safety_statement:
                        cart_data, cframes = await refresh_and_emit_cart()
                        for f in cframes:
                            yield f
                        excl_list = state.current_constraints.get("exclude_allergens") or []
                        diet_val = state.current_constraints.get("diet")
                        conflicts = []
                        for it in (cart_data or {}).get("items") or []:
                            overlap = sorted(set(it.get("allergens") or []) & set(excl_list))
                            if overlap:
                                conflicts.append(f"{it['name']} (contains {', '.join(overlap)})")
                        parts = []
                        if excl_list:
                            parts.append(f"Got it — I've added {', '.join(excl_list)} to your active exclusions for this session.")
                        if diet_val:
                            parts.append(f"Your active diet filter is set to {diet_val}.")
                        if conflicts:
                            parts.append(f"Warning: your cart currently has {', '.join(conflicts)}. Remove or swap it before ordering.")
                        parts.append(allergen_safety_note(excl_list))
                        yield sse_event("text_delta", {"delta": " ".join(parts)})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                # ── 3) Handle utility intents (view/clear cart, alternatives, explain, track, cancel, repeat usual) ──
                if parsed.intent == "clear_cart":
                    cart_data, frames = await refresh_and_emit_cart()
                    for f in frames:
                        yield f
                    items = (cart_data or {}).get("items") or []
                    if not items:
                        yield sse_event("text_delta", {"delta": "Your cart is already empty."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    for it in items:
                        c_out, c_frames = await call_mcp("add_to_cart", {"dish_id": it["dish_id"], "action": "remove"})
                        for f in c_frames:
                            yield f
                    state.focused_dish_id = None
                    state.focused_restaurant_id = None
                    state.clear_review()
                    save_state()
                    _, rframes = await refresh_and_emit_cart()
                    for f in rframes:
                        yield f
                    yield sse_event("text_delta", {"delta": f"Removed {len(items)} item(s) from your cart. Your cart is now empty."})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                if parsed.intent == "explain_recommendation":
                    cart_data, frames = await refresh_and_emit_cart()
                    for f in frames:
                        yield f
                    items = (cart_data or {}).get("items") or []
                    if items:
                        it = next((i for i in items if i["dish_id"] == state.focused_dish_id), items[0])
                        algs = it.get("allergens") or []
                        alg_str = f"contains {', '.join(algs)}" if algs else "no tracked allergens listed"
                        jain_str = ", Jain-friendly" if it.get("jain_friendly") else ""
                        b_phrase = _format_budget_phrase(int(cart_data.get("total", it["unit_price"])), cart_data.get("effective_limits"), profile_budget)
                        reply = (
                            f"I recommended {it['name']} ({it['dish_id']}) from {cart_data.get('restaurant_name', '')} because "
                            f"it has a {it['rating']} dish rating, spice level {it['spice_level']}/5, {it['veg_type']}{jain_str}, "
                            f"{alg_str}, costs ₹{it['unit_price']} ({b_phrase}), and has an estimated ETA of "
                            f"{cart_data.get('eta_minutes', 0)} min ({it['prep_minutes']}m prep + {cart_data.get('travel_minutes', 0)}m travel). "
                            "Note: menu labels cannot guarantee zero kitchen cross-contact."
                        )
                    else:
                        reply = "There is no recommended dish in your cart yet. Tell me your craving and budget and I'll find a match with full reasons."
                    yield sse_event("text_delta", {"delta": reply})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                if parsed.intent == "show_alternatives":
                    saved_c = state.current_constraints or {}
                    qty_ctx = int(saved_c.get("quantity") or 1)
                    alt_args: dict[str, Any] = {"quantity": qty_ctx, "limit": 20}
                    if saved_c.get("diet"):
                        alt_args["diet"] = saved_c["diet"]
                    if saved_c.get("exclude_allergens"):
                        alt_args["exclude_allergens"] = saved_c["exclude_allergens"]
                    if saved_c.get("max_total") is not None:
                        cap = int(saved_c["max_total"])
                        alt_args["max_total"] = cap - 1 if saved_c.get("max_total_strict") and cap > 1 else cap
                    if saved_c.get("max_eta_minutes") is not None:
                        alt_args["max_eta_minutes"] = int(saved_c["max_eta_minutes"])
                    if saved_c.get("min_spice") is not None:
                        alt_args["min_spice"] = int(saved_c["min_spice"])
                    if saved_c.get("cuisine"):
                        alt_args["cuisine"] = saved_c["cuisine"]
                    # Preserve savory/non-dessert context unless user explicitly wanted dessert
                    if saved_c.get("exclude_desserts"):
                        alt_args["exclude_desserts"] = True
                    s_out, s_frames = await call_mcp("search_restaurants", alt_args)
                    for f in s_frames:
                        yield f
                    if not s_out.ok:
                        friendly = _friendly_error_message(s_out.error_code, s_out.error_message, s_out.data.get("details"))
                        yield sse_event("text_delta", {"delta": friendly})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    all_opts = _flatten_top_options(s_out.data, qty=qty_ctx, limit=50)
                    # Honor max_spice & non-dessert context explicitly on returned alternatives (Bug 3!)
                    if saved_c.get("max_spice") is not None:
                        max_sp = int(saved_c["max_spice"])
                        all_opts = [o for o in all_opts if int(o["spice_level"]) <= max_sp]
                    if saved_c.get("exclude_desserts"):
                        all_opts = [o for o in all_opts if not is_dessert_dish(o["name"], o["cuisine"])]
                    alts = [o for o in all_opts if o["dish_id"] != state.focused_dish_id][:3]
                    if not alts:
                        alts = all_opts[:3]
                    if not alts:
                        yield sse_event("text_delta", {"delta": "No other eligible options matched your active limits."})
                    else:
                        yield sse_event("options", {"items": alts, "labelled_alternatives": True})
                        lines = [f"{i+1}. {o['name']} ({o['dish_id']}) at {o['restaurant_name']} — ₹{o['price']}, rating {o['rating']}, spice {o['spice_level']}/5, est. ETA {o['eta_minutes']} min" for i, o in enumerate(alts)]
                        yield sse_event("text_delta", {"delta": "Here are other eligible options matching your active preferences (not added to cart):\n" + "\n".join(lines)})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                if parsed.intent == "view_cart":
                    cart_data, frames = await refresh_and_emit_cart()
                    for f in frames:
                        yield f
                    if not cart_data or not cart_data.get("items"):
                        yield sse_event("text_delta", {"delta": "Your cart is currently empty."})
                    else:
                        lines = [f"{it['quantity']}× {it['name']} (₹{it['subtotal']})" for it in cart_data["items"]]
                        yield sse_event("text_delta", {"delta": f"Your cart has {', '.join(lines)} — total ₹{cart_data['total']}, est. ETA {cart_data['eta_minutes']} min."})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                if parsed.intent == "track_order":
                    oid = parsed.order_id or state.last_order_id
                    if not oid:
                        yield sse_event("text_delta", {"delta": "Which order ID would you like to track?"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    out, frames = await call_mcp("track_order", {"order_id": oid})
                    for f in frames:
                        yield f
                    if out.ok:
                        yield sse_event("order", out.data)
                        yield sse_event("text_delta", {"delta": f"Order {oid} is {out.data['status']} (accelerated demo time). Food ETA estimate: {out.data['eta_minutes']} min."})
                    else:
                        yield sse_event("text_delta", {"delta": out.error_message or "Order not found."})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                if parsed.intent == "cancel_order":
                    oid = parsed.order_id or state.last_order_id
                    if not oid:
                        yield sse_event("text_delta", {"delta": "Which order ID would you like to cancel?"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    out, frames = await call_mcp("cancel_order", {"order_id": oid})
                    for f in frames:
                        yield f
                    if out.ok:
                        yield sse_event("order", out.data)
                        yield sse_event("text_delta", {"delta": f"Order {oid} has been cancelled." if not out.data.get("already_cancelled") else f"Order {oid} was already cancelled."})
                    else:
                        yield sse_event("text_delta", {"delta": out.error_message or "This order can no longer be cancelled."})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                if parsed.intent == "repeat_usual":
                    with db.session() as sess:
                        last_delivered = sess.execute(
                            select(Order)
                            .where(Order.user_id == user_id, Order.status == "DELIVERED")
                            .order_by(Order.placed_at.desc())
                            .limit(1)
                        ).scalar_one_or_none()
                    if last_delivered is None:
                        yield sse_event("text_delta", {"delta": "You don't have a delivered order yet. Tell me what you'd like to eat!"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    snap = last_delivered.snapshot
                    items = snap.get("items") or []
                    if not items:
                        yield sse_event("text_delta", {"delta": "Could not load items from your last delivered order."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    for it in items:
                        c_out, frames = await call_mcp("add_to_cart", {
                            "dish_id": it["dish_id"],
                            "quantity": int(it["quantity"]),
                            "action": "add",
                        })
                        for f in frames:
                            yield f
                        if not c_out.ok:
                            yield sse_event("text_delta", {"delta": f"Could not reorder {it['name']}: {c_out.error_message}"})
                            yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                            return
                    _, rframes = await refresh_and_emit_cart()
                    for f in rframes:
                        yield f
                    _, pframes = await build_and_emit_preview("Re-checked your usual order against your current limits. ")
                    for f in pframes:
                        yield f
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 4) Clarifying question for ambiguous messages ("something nice") ──
                if parsed.intent == "clarify":
                    state.pending_action = "awaiting_clarification"
                    state.last_question = "Would you prefer a light meal or something spicy?"
                    save_state()
                    reply = (
                        "Kya aap light meal pasand karenge ya kuch teekha?"
                        if parsed.is_hinglish
                        else "Would you prefer a light meal or something spicy?"
                    )
                    yield sse_event("text_delta", {"delta": reply})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 5) Modify quantity ("make it two" / "do kar do") ──
                if parsed.intent == "modify_qty":
                    qty = parsed.quantity or 2
                    cart_data, frames = await refresh_and_emit_cart()
                    for f in frames:
                        yield f
                    items = (cart_data or {}).get("items") or []
                    if not items and not state.focused_dish_id:
                        state.pending_action = "awaiting_clarification"
                        state.last_question = "Which dish would you like to order?"
                        save_state()
                        reply = (
                            f"Aap kaunsi dish {qty} karna chahte hain? Pehle dish choose karein."
                            if parsed.is_hinglish
                            else f"Which dish would you like {qty} of? Pick or search a dish first and I will update the quantity."
                        )
                        yield sse_event("text_delta", {"delta": reply})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    if len(items) > 1 and not state.focused_dish_id:
                        state.pending_action = "awaiting_clarification"
                        save_state()
                        names = ", ".join(it["name"] for it in items)
                        yield sse_event("text_delta", {"delta": f"You have multiple dishes in your cart ({names}). Which one should I set to {qty}?"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    target_id = state.focused_dish_id or (items[0]["dish_id"] if items else None)
                    assert target_id is not None
                    expected_ver = cart_data.get("version") if cart_data else None
                    c_args: dict[str, Any] = {"dish_id": target_id, "quantity": qty, "action": "set"}
                    if expected_ver is not None:
                        c_args["expected_version"] = expected_ver

                    c_out, c_frames = await call_mcp("add_to_cart", c_args)
                    for f in c_frames:
                        yield f
                    if not c_out.ok:
                        details = c_out.data.get("details") or {}
                        gap = details.get("gap")
                        if c_out.error_code == "BUDGET_EXCEEDED" and gap is not None:
                            msg = (
                                f"I kept your previous quantity because setting it to {qty} "
                                f"would exceed your ₹{details.get('budget', profile_budget)} budget by ₹{gap}."
                            )
                        else:
                            msg = f"I kept your cart unchanged: {c_out.error_message}"
                        yield sse_event("error", {"code": c_out.error_code or "CART_ERROR", "message": msg})
                        yield sse_event("text_delta", {"delta": msg})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    state.focused_dish_id = target_id
                    state.focused_restaurant_id = c_out.data.get("restaurant_id")
                    yield sse_event("cart", c_out.data)
                    _, pframes = await build_and_emit_preview(f"Updated quantity to {qty}. ")
                    for f in pframes:
                        yield f
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 6) Swap dish ("swap the paneer for something less spicy") ──
                if parsed.intent == "swap":
                    cart_data, frames = await refresh_and_emit_cart()
                    for f in frames:
                        yield f
                    items = (cart_data or {}).get("items") or []
                    if not items:
                        state.pending_action = "awaiting_clarification"
                        save_state()
                        yield sse_event("text_delta", {"delta": "Your cart is empty right now. Which dish would you like to add first?"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    target_line = None
                    if parsed.reference_term:
                        ref_low = parsed.reference_term.lower()
                        for it in items:
                            if ref_low in it["name"].lower():
                                target_line = it
                                break
                    if target_line is None and state.focused_dish_id:
                        for it in items:
                            if it["dish_id"] == state.focused_dish_id:
                                target_line = it
                                break
                    if target_line is None and len(items) == 1:
                        target_line = items[0]
                    if target_line is None:
                        names = ", ".join(it["name"] for it in items)
                        state.pending_action = "awaiting_clarification"
                        save_state()
                        yield sse_event("text_delta", {"delta": f"Which item in your cart would you like to swap ({names})?"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    rest_id = cart_data["restaurant_id"]
                    m_out, m_frames = await call_mcp("get_menu", {"restaurant_id": rest_id, "eligible_only": True})
                    for f in m_frames:
                        yield f
                    if not m_out.ok:
                        yield sse_event("text_delta", {"delta": m_out.error_message or "Could not load restaurant menu."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    other_total = sum(it["subtotal"] for it in items if it["dish_id"] != target_line["dish_id"])
                    old_qty = int(target_line["quantity"])
                    old_spice = int(target_line["spice_level"])
                    eff_limits = cart_data.get("effective_limits") or {}
                    max_eta = eff_limits.get("max_eta_minutes")
                    budget_cap = int(eff_limits.get("budget", profile_budget))
                    strict_lt = bool(eff_limits.get("budget_strict_lt", False))

                    candidates = []
                    for d in m_out.data.get("dishes") or []:
                        if d["dish_id"] == target_line["dish_id"]:
                            continue
                        if not d.get("eligible"):
                            continue
                        if parsed.diet == "jain" and (d.get("veg_type") != "veg" or not d.get("jain_friendly")):
                            continue
                        if parsed.wants_less_spicy and int(d["spice_level"]) >= old_spice:
                            continue
                        if parsed.wants_more_spicy and int(d["spice_level"]) <= old_spice:
                            continue
                        new_total = other_total + int(d["price"]) * old_qty
                        if strict_lt and new_total >= budget_cap:
                            continue
                        if not strict_lt and new_total > budget_cap:
                            continue
                        if max_eta is not None and int(d["eta_minutes"]) > int(max_eta):
                            continue
                        candidates.append(d)

                    # Prefer matching dish terms if user specified one (like paneer),
                    # then avoid silently increasing price above the replaced item when an equal/cheaper fit exists,
                    # then rank by rating desc, ETA asc, price asc, dish_id asc.
                    old_unit_price = int(target_line["unit_price"])

                    def swap_sort_key(d: dict[str, Any]) -> tuple[Any, ...]:
                        term_match = 0
                        if parsed.dish_terms:
                            if any(t in d["name"].lower() for t in parsed.dish_terms):
                                term_match = -1
                        not_more_expensive = 0 if int(d["price"]) <= old_unit_price else 1
                        return (term_match, not_more_expensive, -d["rating"], d["eta_minutes"], d["price"], d["dish_id"])

                    candidates.sort(key=swap_sort_key)
                    if not candidates:
                        # If swapping to Jain and the current restaurant has none, offer Jain options from other open restaurants without mutating cart!
                        if parsed.diet == "jain":
                            j_out, j_frames = await call_mcp("search_restaurants", {"diet": "jain", "limit": 5})
                            for f in j_frames:
                                yield f
                            j_opts = _flatten_top_options(j_out.data, qty=1, limit=3) if j_out.ok else []
                            if j_opts:
                                yield sse_event("options", {"items": j_opts, "labelled_alternatives": True})
                                yield sse_event("text_delta", {
                                    "delta": (
                                        f"{cart_data['restaurant_name']} has no Jain-friendly replacement, so I kept {target_line['name']} unchanged. "
                                        "Here are eligible Jain options from other restaurants (select one to switch):"
                                    )
                                })
                                yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                                return
                        state.pending_action = "awaiting_clarification"
                        save_state()
                        reason = "Jain-friendly" if parsed.diet == "jain" else ("milder" if parsed.wants_less_spicy else ("spicier" if parsed.wants_more_spicy else "matching"))
                        yield sse_event("text_delta", {
                            "delta": (
                                f"I kept {target_line['name']} because {cart_data['restaurant_name']} has no eligible "
                                f"{reason} replacement within your limits. Would you like to search another restaurant instead?"
                            )
                        })
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    chosen = candidates[0]
                    new_constraints: dict[str, Any] = {}
                    if parsed.diet == "jain":
                        new_constraints["diet"] = "jain"
                    if parsed.wants_less_spicy:
                        new_constraints["max_spice"] = int(chosen["spice_level"])
                    elif parsed.wants_more_spicy:
                        new_constraints["min_spice"] = int(chosen["spice_level"])

                    c_out, c_frames = await call_mcp("add_to_cart", {
                        "dish_id": chosen["dish_id"],
                        "replace_dish_id": target_line["dish_id"],
                        "quantity": old_qty,
                        "action": "swap",
                        "expected_version": cart_data.get("version"),
                        "constraints": new_constraints or None,
                    })
                    for f in c_frames:
                        yield f
                    if not c_out.ok:
                        yield sse_event("text_delta", {"delta": f"I kept {target_line['name']} unchanged: {c_out.error_message}"})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                    state.focused_dish_id = chosen["dish_id"]
                    # Update active conversation constraints so show_alternatives & Explore stay aligned (Bug 1 & Bug 3!)
                    state.current_constraints = merge_thread_constraints(
                        state.current_constraints,
                        new_constraints,
                        replace_spice=bool(parsed.wants_less_spicy or parsed.wants_more_spicy),
                    )
                    yield sse_event("constraints", {"current_constraints": state.current_constraints})
                    yield sse_event("cart", c_out.data)
                    prefix = (
                        f"Swapped {target_line['name']} (spice {old_spice}/5) to "
                        f"{chosen['name']} (spice {chosen['spice_level']}/5, ₹{chosen['price']}) at {cart_data['restaurant_name']}. "
                    )
                    _, pframes = await build_and_emit_preview(prefix)
                    for f in pframes:
                        yield f
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 7) Restaurant-name resolution (e.g. Sample 06: "Spice House 7") ──
                if parsed.restaurant_name:
                    with db.session() as sess:
                        city_rests = sess.execute(
                            select(Restaurant.id, Restaurant.name, Restaurant.is_open, Restaurant.cuisine)
                            .where(Restaurant.city == profile_city)
                        ).all()
                    wanted = parsed.restaurant_name.strip().lower()
                    exact = [r for r in city_rests if r.name.lower() == wanted]
                    if not exact:
                        # Check if user asked for a number like "7" -> mention real name WITHOUT substituting!
                        m_num = re.search(r"\b(\d{1,3})\b", wanted)
                        hint = ""
                        if m_num:
                            num = m_num.group(1)
                            close = [r for r in city_rests if re.search(rf"\b{num}\b", r.name)]
                            if close:
                                hint = f" I found {close[0].name} ({close[0].id}) in {profile_city} — did you mean that one?"
                        state.pending_action = "awaiting_clarification"
                        state.last_question = f"Confirm restaurant name for '{parsed.restaurant_name}'."
                        save_state()
                        yield sse_event("text_delta", {
                            "delta": (
                                f"I couldn't find a restaurant named '{parsed.restaurant_name}' in {profile_city}, "
                                f"so I did not substitute another restaurant or modify your cart.{hint}"
                            )
                        })
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    parsed.restaurant_id = exact[0].id
                    if not exact[0].is_open:
                        yield sse_event("text_delta", {"delta": f"{exact[0].name} ({exact[0].id}) is currently closed and cannot take orders."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return

                # ── 8) Direct Dish ID order ──
                if parsed.dish_id:
                    qty = parsed.quantity or 1
                    merged_c = merge_thread_constraints(state.current_constraints, _constraints_from_parsed(parsed))
                    safe_c = _cart_safe_constraints(merged_c)
                    c_out, c_frames = await call_mcp("add_to_cart", {
                        "dish_id": parsed.dish_id,
                        "quantity": qty,
                        "action": "add",
                        "constraints": safe_c or None,
                    })
                    for f in c_frames:
                        yield f
                    if not c_out.ok:
                        details = c_out.data.get("details") or {}
                        friendly = _friendly_error_message(c_out.error_code, c_out.error_message, details)
                        yield sse_event("error", {"code": c_out.error_code or "CART_ERROR", "message": friendly, "details": details})
                        yield sse_event("text_delta", {"delta": friendly})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    state.focused_dish_id = parsed.dish_id
                    state.focused_restaurant_id = c_out.data.get("restaurant_id")
                    state.current_constraints = merged_c
                    yield sse_event("constraints", {"current_constraints": state.current_constraints})
                    yield sse_event("cart", c_out.data)
                    _, pframes = await build_and_emit_preview(f"Added {qty}× {c_out.data['items'][0]['name'] if c_out.data.get('items') else parsed.dish_id}. ")
                    for f in pframes:
                        yield f
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 9) Direct Restaurant ID menu lookup ──
                if parsed.restaurant_id and not parsed.dish_terms:
                    m_out, m_frames = await call_mcp("get_menu", {"restaurant_id": parsed.restaurant_id, "eligible_only": True})
                    for f in m_frames:
                        yield f
                    if not m_out.ok:
                        yield sse_event("text_delta", {"delta": m_out.error_message or "Restaurant not found."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    dishes = m_out.data.get("dishes") or []
                    eff_budget = int(m_out.data.get("effective_budget", profile_budget))
                    dishes = [d for d in dishes if d["price"] * (parsed.quantity or 1) <= eff_budget]
                    dishes.sort(key=lambda d: (-d["rating"], d["eta_minutes"], d["price"], d["dish_id"]))
                    rest = m_out.data["restaurant"]
                    options = [_dish_option_card(rest, d, eff_budget, qty=parsed.quantity or 1) for d in dishes[:3]]
                    if not options:
                        yield sse_event("text_delta", {"delta": f"{rest['name']} has no eligible dishes matching your profile limits right now."})
                        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                        return
                    yield sse_event("options", {"items": options})
                    state.last_ranked_ids = [{"dish_id": o["dish_id"], "restaurant_id": o["restaurant_id"]} for o in options]
                    save_state()
                    yield sse_event("text_delta", {"delta": f"Here are the top eligible dishes from {rest['name']} ({rest['restaurant_id']}). Select one to add to your cart."})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # ── 10) General search / allergen-conflict / browse / explicit order ──
                qty = parsed.quantity or 1
                query_str = " ".join(parsed.dish_terms) if parsed.dish_terms else None
                # Always preserve active chat-only safety exclusions & stricter diet in search (Bug 5!)
                merged_search_c = merge_thread_constraints(state.current_constraints, _constraints_from_parsed(parsed))
                search_args: dict[str, Any] = {
                    "quantity": qty,
                    "limit": 50 if parsed.sort_by in ("eta", "price") else 10,
                }
                if query_str:
                    search_args["query"] = query_str
                if parsed.cuisine:
                    search_args["cuisine"] = parsed.cuisine
                if merged_search_c.get("diet"):
                    search_args["diet"] = merged_search_c["diet"]
                if merged_search_c.get("exclude_allergens"):
                    search_args["exclude_allergens"] = merged_search_c["exclude_allergens"]
                if parsed.budget is not None:
                    search_args["max_total"] = parsed.budget - 1 if parsed.budget_strict_lt and parsed.budget > 1 else parsed.budget
                if parsed.max_eta_minutes is not None:
                    search_args["max_eta_minutes"] = parsed.max_eta_minutes
                if parsed.min_spice is not None:
                    search_args["min_spice"] = parsed.min_spice
                # Exclude desserts for savory/main meals unless user explicitly requested dessert
                wants_savory_ctx = bool(
                    not parsed.wants_dessert
                    and (parsed.meal_time in ("dinner", "lunch", "breakfast") or parsed.min_spice is not None)
                )
                if wants_savory_ctx:
                    search_args["exclude_desserts"] = True

                s_out, s_frames = await call_mcp("search_restaurants", search_args)
                for f in s_frames:
                    yield f

                if not s_out.ok:
                    yield sse_event("error", {"code": s_out.error_code or "SEARCH_ERROR", "message": s_out.error_message or "Search failed."})
                    yield sse_event("text_delta", {"delta": s_out.error_message or "Sorry, I couldn't complete that search."})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                options = _flatten_top_options(s_out.data, qty=qty, limit=50 if parsed.sort_by in ("eta", "price") else 3)

                if parsed.sort_by == "eta":
                    options.sort(key=lambda x: (x["eta_minutes"], -x["rating"], x["price"], x["dish_id"]))
                    options = options[:3]
                elif parsed.sort_by == "price":
                    options.sort(key=lambda x: (x["price"], -x["rating"], x["eta_minutes"], x["dish_id"]))
                    options = options[:3]
                else:
                    options = options[:3]

                # Filter out desserts if dinner and not requested (belt & suspenders)
                if parsed.meal_time == "dinner" and not parsed.wants_dessert:
                    options = [o for o in options if not is_dessert_dish(o["name"], o["cuisine"])]

                # Filter max_spice (light meal) if requested
                if parsed.max_spice is not None and options:
                    mild_opts = [o for o in options if o["spice_level"] <= parsed.max_spice]
                    if mild_opts:
                        options = mild_opts
                    else:
                        # Re-scan all matches in search_data for mild options
                        all_cands = _flatten_top_options(s_out.data, qty=qty, limit=50)
                        options = [o for o in all_cands if o["spice_level"] <= parsed.max_spice][:3]

                # Check if user explicitly asked for a dish that produced 0 safe matches
                if not options:
                    # Diagnose cleanly: allergen conflict? budget cap? missing dish in city?
                    eff_allergens = s_out.data.get("excluded_allergens") or []
                    msg_parts = []
                    if query_str and eff_allergens:
                        msg_parts.append(
                            f"I couldn't find an eligible '{query_str}' in {profile_city} that fits your "
                            f"{s_out.data.get('effective_diet', profile_diet)} diet and excludes {', '.join(eff_allergens)}."
                        )
                    elif parsed.cuisine and eff_allergens:
                        msg_parts.append(
                            f"I couldn't find safe {parsed.cuisine} dishes in {profile_city} excluding {', '.join(eff_allergens)}."
                        )
                    elif query_str:
                        msg_parts.append(
                            f"I couldn't find {qty}× '{query_str}' in {profile_city} within your ₹{min(parsed.budget or profile_budget, profile_budget)} budget and filters."
                        )
                    else:
                        msg_parts.append(
                            f"I couldn't find any dishes in {profile_city} matching all of your constraints right now."
                        )

                    # Provide valid safe alternatives WITHOUT adding to cart!
                    # ALWAYS preserve explicit budget cap, ETA cap, diet, and allergen exclusions.
                    alt_args: dict[str, Any] = {"quantity": 1, "limit": 5}
                    if parsed.budget is not None:
                        alt_args["max_total"] = parsed.budget - 1 if parsed.budget_strict_lt and parsed.budget > 1 else parsed.budget
                    if parsed.max_eta_minutes is not None:
                        alt_args["max_eta_minutes"] = parsed.max_eta_minutes
                    if parsed.diet:
                        alt_args["diet"] = parsed.diet
                    if parsed.exclude_allergens:
                        alt_args["exclude_allergens"] = parsed.exclude_allergens
                    if parsed.meal_time == "dinner" and not parsed.wants_dessert:
                        alt_args["exclude_desserts"] = True
                    alt_out, alt_frames = await call_mcp("search_restaurants", alt_args)
                    for f in alt_frames:
                        yield f
                    alt_options = _flatten_top_options(alt_out.data, qty=1, limit=3) if alt_out.ok else []

                    # Special honest check: if user asked e.g. "10 paneer biryanis" in Pune, confirm whether dish exists at all
                    if query_str and qty >= 2:
                        msg_parts.append(
                            f"Your profile budget is ₹{profile_budget} (cannot be raised from chat), so I did not invent a total or place an order."
                        )

                    if eff_allergens:
                        msg_parts.append(allergen_safety_note(eff_allergens))

                    if alt_options and (eff_allergens or parsed.cuisine):
                        alt_names = ", ".join(f"{o['name']} (₹{o['price']}, {o['restaurant_name']})" for o in alt_options[:3])
                        msg_parts.append(f"Safe alternatives (not added to cart): {alt_names}.")
                        yield sse_event("options", {"items": alt_options[:3], "labelled_alternatives": True})

                    yield sse_event("text_delta", {"delta": " ".join(msg_parts)})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # We have valid safe matches!
                state.last_ranked_ids = [{"dish_id": o["dish_id"], "restaurant_id": o["restaurant_id"]} for o in options]
                incoming_c = _constraints_from_parsed(parsed)
                if wants_savory_ctx:
                    incoming_c["exclude_desserts"] = True
                elif parsed.wants_dessert:
                    incoming_c["exclude_desserts"] = False
                if parsed.cuisine:
                    incoming_c["cuisine"] = parsed.cuisine
                state.current_constraints = merge_thread_constraints(
                    state.current_constraints,
                    incoming_c,
                    replace_spice=bool(parsed.min_spice is not None or parsed.max_spice is not None),
                )
                yield sse_event("constraints", {"current_constraints": state.current_constraints})

                # For browse requests, show up to 3 ranked choices with reasons; DO NOT add unasked!
                if not parsed.explicit_order:
                    save_state()
                    yield sse_event("options", {"items": options})
                    eff_algs = s_out.data.get("excluded_allergens") or []
                    safety = f" {allergen_safety_note(eff_algs)}" if eff_algs else ""
                    summary_lines = [
                        f"{i+1}. {o['name']} ({o['dish_id']}) at {o['restaurant_name']} — ₹{o['price']}, "
                        f"rating {o['rating']}, spice {o['spice_level']}/5, est. ETA {o['eta_minutes']} min"
                        for i, o in enumerate(options)
                    ]
                    header = (
                        f"Top {len(options)} eligible match(es) in {profile_city}:\n"
                        + "\n".join(summary_lines)
                        + f"{safety}\nSelect a dish or tell me which one to add to your cart."
                    )
                    yield sse_event("text_delta", {"delta": header})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                # Explicit order request -> add top ranked eligible match & preview, then WAIT for approval!
                best = options[0]
                constraints = _cart_safe_constraints(state.current_constraints)
                c_out, c_frames = await call_mcp("add_to_cart", {
                    "dish_id": best["dish_id"],
                    "quantity": qty,
                    "action": "set",
                    "constraints": constraints or None,
                })
                for f in c_frames:
                    yield f
                if not c_out.ok:
                    details = c_out.data.get("details") or {}
                    friendly = _friendly_error_message(c_out.error_code, c_out.error_message, details)
                    yield sse_event("options", {"items": options})
                    yield sse_event("error", {"code": c_out.error_code or "CART_ERROR", "message": friendly, "details": details})
                    yield sse_event("text_delta", {"delta": friendly})
                    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
                    return

                state.focused_dish_id = best["dish_id"]
                state.focused_restaurant_id = best["restaurant_id"]
                state.cart_version = int(c_out.data.get("version", state.cart_version))
                yield sse_event("cart", c_out.data)

                eff_algs = s_out.data.get("excluded_allergens") or []
                alg_clause = f", no {', '.join(eff_algs)} listed" if eff_algs else ""
                prefix = (
                    f"Picked {qty}× {best['name']} ({best['dish_id']}) from {best['restaurant_name']} "
                    f"(rating {best['rating']}, spice {best['spice_level']}/5, {best['veg_type']}{alg_clause}, "
                    f"{best['prep_minutes']}m prep + {best['travel_minutes']}m travel). "
                )
                _, pframes = await build_and_emit_preview(prefix, options=options)
                for f in pframes:
                    yield f
                yield sse_event("done", {
                    "turn_id": client_turn_id,
                    "mcp_calls": mcp_calls,
                    "model_telemetry": model_telemetry,
                    "pending_action": state.pending_action,
                    "parsed_by": parsed.parsed_by,
                })
        except Exception as exc:
            yield sse_event("error", {"code": "GENIE_ERROR", "message": f"Unable to complete request ({type(exc).__name__})."})
            yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry})
        finally:
            if temp_token_hash:
                revoke_genie_bearer(db, clock, temp_token_hash)


async def _handle_place_outcome(
    p_out: MCPToolOutcome,
    state: ThreadState,
    save_state: Any,
    refresh_and_emit_cart: Any,
    client_turn_id: str | None,
    mcp_calls: int,
    model_telemetry: dict[str, Any],
) -> AsyncIterator[str]:
    if p_out.ok and p_out.data.get("status") == "RECONFIRM_REQUIRED":
        # High-value >₹2,000 challenge! Store fresh stage-2 confirmation_id privately & WAIT for new yes!
        state.pending_confirmation_id = p_out.data.get("confirmation_id")
        state.pending_confirmation_expires_at = p_out.data.get("expires_at")
        state.pending_confirmation_stage = 2
        state.pending_confirmation_total = int(p_out.data.get("total", 0))
        state.pending_confirmation_visible = True
        state.pending_action = "awaiting_reconfirm"
        save_state()

        yield sse_event("preview", _safe_preview_payload(p_out.data))
        total = p_out.data.get("total", 0)
        yield sse_event("text_delta", {
            "delta": (
                f"This order is ₹{total} (above ₹2,000), so a second confirmation is required. "
                f"Please reply yes again (or click the confirm button) to place this order for ₹{total}."
            )
        })
        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
        return

    if p_out.ok and p_out.data.get("status") == "PLACED":
        state.clear_review()
        state.last_order_id = p_out.data.get("order_id")
        save_state()

        yield sse_event("order", p_out.data)
        _, rframes = await refresh_and_emit_cart()
        for f in rframes:
            yield f
        yield sse_event("text_delta", {
            "delta": (
                f"Order placed for ₹{p_out.data['total']}! "
                f"Estimated delivery in {p_out.data['eta_minutes']} min. "
                "You can follow the simulated delivery here."
            )
        })
        yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})
        return

    # Failure (expired, stale, already used, policy drift)
    state.clear_review()
    save_state()
    yield sse_event("error", {
        "code": p_out.error_code or "PLACE_FAILED",
        "message": p_out.error_message or "Could not place order.",
    })
    yield sse_event("text_delta", {
        "delta": p_out.error_message or "I could not place that order. Please preview your cart again."
    })
    yield sse_event("done", {"turn_id": client_turn_id, "mcp_calls": mcp_calls, "model_telemetry": model_telemetry, "pending_action": state.pending_action})


def _cart_safe_constraints(constraints: dict[str, Any] | None) -> dict[str, Any]:
    """Extract only keys accepted by CartConstraintsInput (keeps Pydantic strict schema happy)."""
    if not constraints:
        return {}
    allowed = ("diet", "veg", "exclude_allergens", "max_total", "max_total_strict", "max_eta_minutes", "min_spice", "max_spice")
    return {k: v for k, v in constraints.items() if k in allowed and v is not None}


def _constraints_from_parsed(parsed: ParsedRequest) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if parsed.diet:
        out["diet"] = parsed.diet
    if parsed.exclude_allergens:
        out["exclude_allergens"] = parsed.exclude_allergens
    if parsed.budget is not None:
        out["max_total"] = parsed.budget
        out["max_total_strict"] = parsed.budget_strict_lt
    if parsed.max_eta_minutes is not None:
        out["max_eta_minutes"] = parsed.max_eta_minutes
    if parsed.min_spice is not None:
        out["min_spice"] = parsed.min_spice
    if parsed.max_spice is not None:
        out["max_spice"] = parsed.max_spice
    if parsed.cuisine:
        out["cuisine"] = parsed.cuisine
    if parsed.meal_time:
        out["meal_time"] = parsed.meal_time
    if parsed.quantity:
        out["quantity"] = parsed.quantity
    return out
