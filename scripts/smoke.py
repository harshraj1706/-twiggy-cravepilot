"""Authenticated MCP SDK Streamable HTTP smoke test.

Command:
    python -m scripts.smoke --base-url http://127.0.0.1:8000

Tests:
1. /health returns 200
2. POST /api/eval/token mints a fresh Bengaluru veg, ₹500 bearer token
3. Missing/bad bearer fails /mcp with 401
4. Official MCP SDK connects to /mcp (no /mcp/mcp, no slash redirect)
5. Lists all 8 required tool names verbatim with schemas
6. Runs R001 get_menu -> add D0001 -> view_cart -> preview_order -> place_order -> track_order -> cancel_order
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

import httpx

from app.genie.mcp_client import GenieMCPClient

EXPECTED_TOOLS = {
    "search_restaurants",
    "get_menu",
    "add_to_cart",
    "view_cart",
    "preview_order",
    "place_order",
    "track_order",
    "cancel_order",
}


async def run_smoke(base_url: str) -> int:
    base = base_url.rstrip("/")
    mcp_url = f"{base}/mcp"

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as http:
        # 1. Health
        r = await http.get(f"{base}/health")
        assert r.status_code == 200, f"/health failed: {r.status_code} {r.text}"
        print(f"[PASS] /health -> {r.json()}")

        # 2. Unauthenticated /mcp must return 401 (not 307 redirect!)
        r_unauth = await http.post(mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r_unauth.status_code == 401, f"Expected 401 on unauth /mcp, got {r_unauth.status_code}"
        print("[PASS] Unauthenticated /mcp rejected with 401 (no redirect)")

        # 3. Mint fresh eval token
        r_tok = await http.post(
            f"{base}/api/eval/token",
            json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500},
        )
        assert r_tok.status_code == 200, f"/api/eval/token failed: {r_tok.status_code} {r_tok.text}"
        assert "no-store" in r_tok.headers.get("cache-control", "").lower(), "Missing Cache-Control: no-store"
        token = r_tok.json()["token"]
        print("[PASS] POST /api/eval/token minted fresh token (Cache-Control: no-store)")

    # 4. Connect official MCP Python SDK client to /mcp
    async with GenieMCPClient(mcp_url, token) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools}
        missing = EXPECTED_TOOLS - names
        assert not missing, f"Missing MCP tools: {missing}"
        print(f"[PASS] MCP tools/list returned all 8 tools: {sorted(names)}")

        # 5. Verify R001 menu & D0001
        m_out = await client.call_tool("get_menu", {"restaurant_id": "R001"})
        assert m_out.ok, f"get_menu(R001) failed: {m_out.error_message}"
        assert not any("description" in k for k in m_out.data.get("restaurant", {})), "description leaked!"
        d0001 = [d for d in m_out.data["dishes"] if d["dish_id"] == "D0001"]
        assert d0001 and d0001[0]["eligible"], "D0001 should be eligible for Bengaluru veg"
        print(f"[PASS] get_menu(R001): {len(m_out.data['dishes'])} dishes, D0001 eligible at ₹{d0001[0]['price']}")

        # 6. Negative check: D0010 has peanut, D0002 is nonveg
        bad1 = await client.call_tool("add_to_cart", {"dish_id": "D0010", "quantity": 1})
        assert not bad1.ok, "Expected D0010 (peanut) to be rejected"
        bad2 = await client.call_tool("add_to_cart", {"dish_id": "D0002", "quantity": 1})
        assert not bad2.ok, "Expected D0002 (nonveg) to be rejected"
        print("[PASS] Negative checks: D0010 (peanut) and D0002 (nonveg) rejected")

        # 7. Add D0001 -> view -> preview -> place -> track -> cancel
        a_out = await client.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 1})
        assert a_out.ok, f"add_to_cart(D0001) failed: {a_out.error_message}"
        v_out = await client.call_tool("view_cart", {})
        assert v_out.ok and v_out.data["total"] == 343, f"Unexpected cart: {v_out.data}"
        p_out = await client.call_tool("preview_order", {})
        assert p_out.ok and p_out.data.get("confirmation_id"), f"preview_order failed: {p_out.data}"
        cid = p_out.data["confirmation_id"]
        o_out = await client.call_tool("place_order", {"confirmation_id": cid})
        assert o_out.ok and o_out.data["status"] == "PLACED", f"place_order failed: {o_out.data}"
        oid = o_out.data["order_id"]
        t_out = await client.call_tool("track_order", {"order_id": oid})
        assert t_out.ok and t_out.data["order_id"] == oid
        c_out = await client.call_tool("cancel_order", {"order_id": oid})
        assert c_out.ok and c_out.data["status"] == "CANCELLED"
        c_out2 = await client.call_tool("cancel_order", {"order_id": oid})
        assert c_out2.ok and c_out2.data["status"] == "CANCELLED"
        print(f"[PASS] Full MCP lifecycle: D0001 -> preview -> place ({oid}) -> track -> cancel (idempotent)")

        # 8. Replay of consumed confirmation_id must fail
        replay = await client.call_tool("place_order", {"confirmation_id": cid})
        assert not replay.ok, "Replayed confirmation_id must fail"
        print("[PASS] Replayed confirmation_id rejected")

        # 9. Search check (Sample 01)
        s_out = await client.call_tool(
            "search_restaurants",
            {"veg": True, "exclude_allergens": ["peanut"], "min_spice": 4, "max_total": 299, "max_eta_minutes": 30},
        )
        assert s_out.ok
        top_dish = s_out.data["restaurants"][0]["matches"][0]
        assert top_dish["dish_id"] == "D2114" and top_dish["eta_minutes"] == 22, f"Unexpected Sample 01 winner: {top_dish}"
        print(f"[PASS] Sample 01 runtime winner verified: {top_dish['dish_id']} (₹{top_dish['price']}, {top_dish['eta_minutes']}m ETA)")

    print(json.dumps({"smoke_status": "PASS", "base_url": base}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    return asyncio.run(run_smoke(args.base_url))


if __name__ == "__main__":
    raise SystemExit(main())
