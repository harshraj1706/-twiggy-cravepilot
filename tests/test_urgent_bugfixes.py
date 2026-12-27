"""Regression tests for urgent production bugs 1-6."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from app.config import BASE_DIR


def _parse_sse(raw: str) -> list[tuple[str, dict]]:
    out = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        ev = "message"
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if data_lines:
            try:
                out.append((ev, json.loads("\n".join(data_lines))))
            except ValueError:
                pass
    return out


def _chat_text(events: list[tuple[str, dict]]) -> str:
    return "".join(d.get("delta", "") for e, d in events if e == "text_delta")


def _chat_events_by_name(events: list[tuple[str, dict]], name: str) -> list[dict]:
    return [d for e, d in events if e == name]


def test_all_6_urgent_production_bugs_e2e(tmp_path: Path) -> None:
    port = 8018
    db_file = tmp_path / "urgent_fixes.db"
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_file.as_posix()}"
    env["INTERNAL_MCP_URL"] = f"http://127.0.0.1:{port}/mcp"
    env["GROQ_API_KEY"] = ""
    env["ENABLE_LIFECYCLE_TASK"] = "false"

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        cwd=str(BASE_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(40):
            try:
                if httpx.get(f"{base}/health", timeout=2).status_code == 200:
                    break
            except Exception:
                time.sleep(0.25)

        with httpx.Client(base_url=base, timeout=20.0) as c:
            def mint(**profile):
                r = c.post("/api/eval/token", json=profile)
                assert r.status_code == 200
                return r.json()["token"]

            def chat(tok: str, thread: str, msg: str = "", ui_action: dict | None = None):
                body: dict = {"message": msg, "thread_id": thread, "client_turn_id": f"{thread}-{time.time_ns()}"}
                if ui_action:
                    body["ui_action"] = ui_action
                r = c.post("/api/chat", headers={"Authorization": f"Bearer {tok}", "Accept": "text/event-stream"}, json=body)
                assert r.status_code == 200, r.text
                return _parse_sse(r.text)

            # ── BUG 1, BUG 2, BUG 3 ─────────────────────────────────────────
            tok1 = mint(diet="veg", allergens=[], city="Bengaluru", budget=500)
            ev1 = chat(tok1, "th1", "Order something spicy under ₹300 in 30 minutes, no peanuts, vegetarian.")
            txt1 = _chat_text(ev1)

            # Bug 2: Must report ₹28 below ₹300 limit (NOT ₹228 left in ₹500 budget!)
            assert "D2114" in txt1 and "₹272" in txt1
            assert "₹28 below your ₹300 limit" in txt1, f"Unexpected budget text: {txt1}"
            assert "₹228" not in txt1 and "₹500" not in txt1

            # Bug 1: Recommendations must respect ALL active constraints
            rec = c.get("/api/recommendations?city=Bengaluru&thread_id=th1&limit=4", headers={"Authorization": f"Bearer {tok1}"}).json()
            assert rec["effective_budget"] == 300 and rec["budget_strict_lt"] is True
            assert "peanut" in rec["excluded_allergens"]
            assert rec["max_eta_minutes"] == 30 and rec["min_spice"] == 4
            for it in rec["items"]:
                assert it["veg_type"] == "veg"
                assert "peanut" not in it["allergens"]
                assert it["price"] < 300
                assert it["eta_minutes"] <= 30
                assert it["spice_level"] >= 4

            # Bug 3: Swap less spicy -> Show me other options must NOT include desserts (Rasmalai / Gulab Jamun)!
            ev_swap = chat(tok1, "th1", "Swap it for something less spicy.")
            cart_swapped = c.get("/api/cart", headers={"Authorization": f"Bearer {tok1}"}).json()
            swapped_spice = cart_swapped["items"][0]["spice_level"]
            assert swapped_spice < 4

            ev_alt = chat(tok1, "th1", "Show me other options.")
            alt_items = _chat_events_by_name(ev_alt, "options")[-1]["items"]
            assert alt_items, "Expected alternatives"
            for o in alt_items:
                assert o["cuisine"] != "Desserts", f"Dessert leaked into alternatives: {o}"
                assert "rasmalai" not in o["name"].lower() and "gulab jamun" not in o["name"].lower()
                assert "peanut" not in o["allergens"]
                assert o["price"] < 300 and o["eta_minutes"] <= 30 and o["spice_level"] <= swapped_spice

            # Reset temporary filters preserves permanent safety (veg + peanut!)
            review = chat(tok1, "th1", ui_action={"type": "preview_cart"})
            assert _chat_events_by_name(review, "preview")
            rst = c.post("/api/constraints/reset", headers={"Authorization": f"Bearer {tok1}"}, json={"thread_id": "th1"})
            assert rst.status_code == 200
            ec = rst.json()["effective_constraints"]
            assert ec["diet"] == "veg" and "peanut" in ec["excluded_allergens"]
            assert ec["max_eta_minutes"] is None and ec["budget"] == 500

            after_reset = chat(tok1, "th1", "yes")
            assert not _chat_events_by_name(after_reset, "order")
            current = c.get("/api/cart", headers={"Authorization": f"Bearer {tok1}"}).json()
            assert current["items"] == cart_swapped["items"]
            assert current["version"] > cart_swapped["version"]

            # ── BUG 4 & BUG 6 ───────────────────────────────────────────────
            # Put D2114 (Sweet Corner 85 / R085) in cart, try adding D0001 (Chaat Hub 1 / R001)
            tok4 = mint(diet="veg", allergens=[], city="Bengaluru", budget=500)
            chat(tok4, "th4", "Order D2114")
            ev_diff = chat(tok4, "th4", ui_action={"type": "add_dish", "dish_id": "D0001", "quantity": 1})
            txt_diff = _chat_text(ev_diff)
            err_diff = _chat_events_by_name(ev_diff, "error")[-1]
            assert err_diff["code"] == "DIFFERENT_RESTAURANT"
            assert err_diff["details"]["action_required"] == "replace_or_keep"
            assert "R085" not in txt_diff and "R001" not in txt_diff, f"Raw ID leaked: {txt_diff}"
            assert "Sweet Corner 85" in txt_diff and "Chaat Hub 1" in txt_diff
            assert "DIFFERENT_RESTAURANT" not in txt_diff

            # Replace with valid dish D0001 succeeds atomically
            ev_rep = chat(tok4, "th4", ui_action={"type": "replace_cart", "dish_id": "D0001", "quantity": 1})
            cart_rep = c.get("/api/cart", headers={"Authorization": f"Bearer {tok4}"}).json()
            assert cart_rep["items"][0]["dish_id"] == "D0001" and cart_rep["restaurant_id"] == "R001"

            # ── BUG 5: Chat-only allergy enforcement ────────────────────────
            tok5 = mint(diet="veg", allergens=[], city="Bengaluru", budget=500)
            ev_alg = chat(tok5, "th5", "I am allergic to peanuts.")
            assert "peanut" in _chat_text(ev_alg).lower()

            # Recommendations must exclude peanuts immediately
            rec5 = c.get("/api/recommendations?city=Bengaluru&thread_id=th5&limit=4", headers={"Authorization": f"Bearer {tok5}"}).json()
            assert "peanut" in rec5["excluded_allergens"]
            assert all("peanut" not in it["allergens"] for it in rec5["items"])

            # Direct dish add of D0010 (contains peanut) MUST be blocked with friendly message & NO raw code in chat!
            ev_d10 = chat(tok5, "th5", "Order D0010")
            txt_d10 = _chat_text(ev_d10)
            err_d10 = _chat_events_by_name(ev_d10, "error")[-1]
            assert err_d10["code"] == "ALLERGEN_CONFLICT"
            assert "ALLERGEN_CONFLICT" not in txt_d10
            assert "allergen" in txt_d10.lower()
            assert c.get("/api/cart", headers={"Authorization": f"Bearer {tok5}"}).json()["items"] == []

            # Add safe D2114 (R085), then attempt cross-restaurant replace_cart with peanut D0010 (R001) -> MUST preserve D2114!
            chat(tok5, "th5", "Order D2114")
            ev_bad_rep = chat(tok5, "th5", ui_action={"type": "replace_cart", "dish_id": "D0010", "quantity": 1})
            assert _chat_events_by_name(ev_bad_rep, "error")[-1]["code"] == "ALLERGEN_CONFLICT"
            cart5 = c.get("/api/cart", headers={"Authorization": f"Bearer {tok5}"}).json()
            assert cart5["items"][0]["dish_id"] == "D2114", "Original cart must be preserved on rejected replacement!"

            # Same-restaurant click via add_dish with peanut D0010 -> blocked cleanly!
            ev_same_add = chat(tok5, "th5", ui_action={"type": "add_dish", "dish_id": "D0010", "quantity": 1})
            assert _chat_events_by_name(ev_same_add, "error")[-1]["code"] in ("ALLERGEN_CONFLICT", "DIFFERENT_RESTAURANT")
            assert c.get("/api/cart", headers={"Authorization": f"Bearer {tok5}"}).json()["items"][0]["dish_id"] == "D2114"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
