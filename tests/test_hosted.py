"""Hosted profile and guest checkout smoke prerequisites."""
from fastapi.testclient import TestClient
from app.main import create_app
from app.config import Settings


def test_vercel_config(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("VERCEL_URL", "preview.example.org")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "production.example.org")
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/twiggy")
    cfg = Settings()
    assert cfg.database_url == "postgresql+psycopg://localhost/twiggy"
    assert cfg.cookie_secure and not cfg.enable_lifecycle_task
    assert "preview.example.org" in cfg.allowed_hosts
    assert "https://production.example.org" in cfg.allowed_origins


def test_demo_isolation_and_logout(test_settings):
    with TestClient(create_app(test_settings)) as c:
        assert c.post("/api/auth/guest", json={}).status_code == 403
        headers = {"x-twiggy-demo": "1"}
        res = c.post("/api/auth/guest", json={"city": "Mumbai"}, headers=headers)
        assert res.status_code == 201
        assert "token" not in res.json()
        assert res.json()["user"]["kind"] == "guest"
        assert c.get("/api/profile").json()["profile"]["city"] == "Mumbai"
        assert c.patch("/api/profile", json={"diet":"jain"}).status_code == 403
        c.post("/api/auth/logout")
        assert c.get("/api/cart").status_code == 401
        other = c.post("/api/auth/guest", json={}, headers=headers)
        assert other.json()["user"]["id"] != res.json()["user"]["id"]
        assert other.json()["profile"]["city"] == "Bengaluru"
