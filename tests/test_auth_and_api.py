"""Auth, CSRF, eval token isolation, REST parity, and profile revision tests."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import CSRF_COOKIE_NAME, CSRF_HEADER_NAME, Settings
from app.main import create_app


def test_auth_csrf_eval_token_and_identity_isolation(test_settings: Settings) -> None:
    app = create_app(settings=test_settings, seed_on_startup=True)
    with TestClient(app) as client:
        # Health
        r = client.get("/health")
        assert r.status_code == 200
        assert r.json()["restaurants"] == 120

        # Explicit static routes work
        assert client.get("/").status_code == 200
        assert client.get("/assets/styles.css").status_code == 200

        # Unauthenticated /mcp -> 401 (no redirect!)
        r_mcp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, follow_redirects=False)
        assert r_mcp.status_code == 401

        # Signup sets HttpOnly session cookie + CSRF cookie
        s = client.post("/api/auth/signup", json={
            "email": "alice@example.com",
            "password": "StrongPassword123!",
            "city": "Bengaluru",
            "diet": "veg",
            "allergens": ["peanut"],
            "budget": 500,
        })
        assert s.status_code == 201
        csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf

        # Browser write without CSRF header fails with 403
        bad = client.patch("/api/profile", json={"budget": 600})
        assert bad.status_code == 403

        # With CSRF header succeeds & bumps profile revision
        ok = client.patch("/api/profile", json={"budget": 600}, headers={CSRF_HEADER_NAME: csrf})
        assert ok.status_code == 200
        assert ok.json()["profile"]["revision"] == 2

        # Client identity override rejected
        ov = client.get("/api/cart?user_id=other-user")
        assert ov.status_code == 400
        assert ov.json()["code"] == "IDENTITY_OVERRIDE_FORBIDDEN"

        # Two eval tokens with identical payload create isolated fresh users
        t1 = client.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500})
        t2 = client.post("/api/eval/token", json={"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500})
        assert t1.status_code == 200 and t2.status_code == 200
        assert "no-store" in t1.headers.get("cache-control", "").lower()
        assert t1.json()["token"] != t2.json()["token"]

        # Mutate t1 cart; t2 cart remains empty
        client.post("/api/cart/items", json={"dish_id": "D2114", "quantity": 1},
                    headers={"Authorization": f"Bearer {t1.json()['token']}"})
        c1 = client.get("/api/cart", headers={"Authorization": f"Bearer {t1.json()['token']}"}).json()
        c2 = client.get("/api/cart", headers={"Authorization": f"Bearer {t2.json()['token']}"}).json()
        assert len(c1["items"]) == 1
        assert len(c2["items"]) == 0

        # Logout revokes session
        lo = client.post("/api/auth/logout", headers={CSRF_HEADER_NAME: csrf})
        assert lo.status_code == 200
        assert client.get("/api/profile").status_code == 401

        # Public time-aware recommendations endpoint uses real open catalogue rows
        rec = client.get("/api/recommendations?city=Bengaluru&limit=4")
        assert rec.status_code == 200
        rdata = rec.json()
        assert rdata["city"] == "Bengaluru"
        assert rdata["period"] in ("breakfast", "lunch", "snacks", "dinner", "late_night")
        assert "ist_time" in rdata and rdata["items"]
        assert all(it["veg_type"] == "veg" and it["price"] <= 500 for it in rdata["items"])
        assert all("description" not in it for it in rdata["items"])
