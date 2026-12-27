"""Pytest fixtures with isolated temporary SQLite DB and injectable Clock."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import BASE_DIR, Clock, Settings
from app.security import hash_password, hash_token, generate_token
from app.store import AuthSession, Database, Profile, User, seed_database


class MutableClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)

    def advance(self, seconds: float = 0, minutes: float = 0) -> datetime:
        self.current += timedelta(seconds=seconds, minutes=minutes)
        return self.current

    def as_clock(self) -> Clock:
        return Clock(lambda: self.current)


@pytest.fixture
def mclock() -> MutableClock:
    return MutableClock()


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    db_file = tmp_path / "test_twiggy.db"
    return Settings(
        database_url=f"sqlite:///{db_file.as_posix()}",
        dataset_dir=BASE_DIR / "twiggy_genie_v1",
        groq_api_key="",
        enable_lifecycle_task=False,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
        allowed_origins=["http://127.0.0.1:8000", "http://localhost:8000", "http://testserver"],
    )


@pytest.fixture
def seeded_db(test_settings: Settings) -> Database:
    db = Database(test_settings.database_url)
    db.create_schema()
    seed_database(db, test_settings.dataset_dir, force=True)
    try:
        yield db
    finally:
        db.dispose()


def create_user_with_profile(
    db: Database,
    mclock: MutableClock,
    *,
    user_id: str,
    city: str = "Bengaluru",
    diet: str = "veg",
    allergens: list[str] | None = None,
    budget: int = 500,
    email: str | None = None,
    kind: str = "eval",
    lat: float | None = None,
    lng: float | None = None,
) -> str:
    with db.session() as sess:
        sess.add(
            User(
                id=user_id,
                email=email,
                password_hash=hash_password("TestPass123!") if email else None,
                kind=kind,
                created_at=mclock.current,
            )
        )
        sess.flush()
        sess.add(
            Profile(
                user_id=user_id,
                address=f"Simulated Home, {city}",
                city=city,
                lat=lat,
                lng=lng,
                diet=diet,
                allergens_json=json.dumps(sorted(set(allergens or []))),
                budget=budget,
                revision=1,
                updated_at=mclock.current,
            )
        )
        sess.commit()
    return user_id
