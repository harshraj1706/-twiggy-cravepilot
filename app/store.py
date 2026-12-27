"""SQLAlchemy 2 models, SQLite WAL/FK setup, migrations, and validated transactional seeder."""

from __future__ import annotations

import json
import logging
import statistics
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    select,
    func,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.config import ALLERGEN_LABELS, CITIES, utc_now

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="account")  # account | eval
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class Profile(Base):
    __tablename__ = "profiles"

    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    address: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    city: Mapped[str] = mapped_column(String(64), nullable=False)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    diet: Mapped[str] = mapped_column(String(32), nullable=False, default="veg")
    allergens_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    budget: Mapped[int] = mapped_column(Integer, nullable=False, default=1000)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    @property
    def allergens(self) -> list[str]:
        try:
            data = json.loads(self.allergens_json or "[]")
            return list(data) if isinstance(data, list) else []
        except ValueError:
            return []

    @allergens.setter
    def allergens(self, values: list[str]) -> None:
        self.allergens_json = json.dumps(sorted(set(values)))


class AuthSession(Base):
    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    scope: Mapped[str] = mapped_column(String(32), nullable=False, default="web")  # web | eval | genie
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    city: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    cuisine: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lng: Mapped[float] = mapped_column(Float, nullable=False)
    rating: Mapped[float] = mapped_column(Float, nullable=False)
    open_hours: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    price_band: Mapped[int] = mapped_column(Integer, nullable=False, default=2)


class Dish(Base):
    __tablename__ = "dishes"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    restaurant_id: Mapped[str] = mapped_column(
        String(16), ForeignKey("restaurants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    veg_type: Mapped[str] = mapped_column(String(16), nullable=False)  # veg | egg | nonveg
    jain_friendly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    spice_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # 0..5
    allergens_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    prep_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    rating: Mapped[float] = mapped_column(Float, nullable=False)

    @property
    def allergens(self) -> list[str]:
        try:
            data = json.loads(self.allergens_json or "[]")
            return list(data) if isinstance(data, list) else []
        except ValueError:
            return []


class Cart(Base):
    __tablename__ = "carts"

    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    restaurant_id: Mapped[str | None] = mapped_column(
        String(16), ForeignKey("restaurants.id"), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    constraints_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    @property
    def constraints(self) -> dict[str, Any]:
        try:
            data = json.loads(self.constraints_json or "{}")
            return dict(data) if isinstance(data, dict) else {}
        except ValueError:
            return {}

    @constraints.setter
    def constraints(self, val: dict[str, Any]) -> None:
        self.constraints_json = json.dumps(val or {}, sort_keys=True)


class CartLine(Base):
    __tablename__ = "cart_lines"

    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("carts.user_id", ondelete="CASCADE"), primary_key=True
    )
    dish_id: Mapped[str] = mapped_column(
        String(16), ForeignKey("dishes.id"), primary_key=True
    )
    qty: Mapped[int] = mapped_column(Integer, nullable=False)


class Preview(Base):
    __tablename__ = "previews"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    cart_version: Mapped[int] = mapped_column(Integer, nullable=False)
    profile_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[int] = mapped_column(Integer, nullable=False, default=1)  # 1 = normal, 2 = >2000 reconfirm
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    invalidated_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)

    @property
    def snapshot(self) -> dict[str, Any]:
        return json.loads(self.snapshot_json)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    preview_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    restaurant_id: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    eta_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)

    @property
    def snapshot(self) -> dict[str, Any]:
        return json.loads(self.snapshot_json)


class OrderItem(Base):
    __tablename__ = "order_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dish_id: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    veg_type: Mapped[str] = mapped_column(String(16), nullable=False)
    jain_friendly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allergens_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    spice_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unit_price: Mapped[int] = mapped_column(Integer, nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    subtotal: Mapped[int] = mapped_column(Integer, nullable=False)
    prep_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    rating: Mapped[float] = mapped_column(Float, nullable=False)


class ConversationState(Base):
    __tablename__ = "conversation_states"
    __table_args__ = (UniqueConstraint("user_id", "thread_id", name="uq_conv_user_thread"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False)
    state_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


class TurnDedup(Base):
    __tablename__ = "turn_dedups"

    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    thread_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    client_turn_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)


Index("ix_orders_user_status", Order.user_id, Order.status)
Index("ix_previews_user_used", Preview.user_id, Preview.used_at)


class Database:
    """Engine & sessionmaker wrapper with SQLite WAL/FK/busy_timeout tuning."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.is_sqlite = database_url.startswith("sqlite")

        connect_args: dict[str, Any] = {}
        if self.is_sqlite:
            # Ensure parent directory exists for file-backed SQLite DBs
            if database_url.startswith("sqlite:///") and ":memory:" not in database_url:
                db_path = Path(database_url.replace("sqlite:///", "", 1))
                db_path.parent.mkdir(parents=True, exist_ok=True)
            connect_args = {"check_same_thread": False, "timeout": 15.0}

        else:
            # Safe for transaction-pooled connections, including PgBouncer.
            connect_args = {"prepare_threshold": None, "connect_timeout": 8}

        self.engine: Engine = create_engine(
            database_url,
            connect_args=connect_args,
            future=True,
            pool_pre_ping=not self.is_sqlite,
            **({} if self.is_sqlite else {"pool_size": 3, "max_overflow": 2, "pool_recycle": 240}),
        )

        if self.is_sqlite:
            @event.listens_for(self.engine, "connect")
            def _set_sqlite_pragmas(dbapi_conn, _connection_record) -> None:  # type: ignore[no-untyped-def]
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys = ON;")
                cursor.execute("PRAGMA journal_mode = WAL;")
                cursor.execute("PRAGMA busy_timeout = 5000;")
                cursor.execute("PRAGMA synchronous = NORMAL;")
                cursor.close()

        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)

    def create_schema(self) -> None:
        with self.engine.begin() as conn:
            if not self.is_sqlite:
                conn.execute(text("SELECT pg_advisory_xact_lock(9147631)"))
            Base.metadata.create_all(conn)

    @contextmanager
    def session(self) -> Iterator[Session]:
        sess = self.session_factory()
        try:
            yield sess
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    def begin_immediate(self, sess: Session, user_id: str) -> None:
        """Serialize edits, profile changes and approvals for the same account."""
        if self.is_sqlite:
            if sess.in_transaction():
                sess.commit()
            sess.execute(text("BEGIN IMMEDIATE"))
        else:
            sess.execute(select(Profile.user_id).where(Profile.user_id == user_id).with_for_update())

    def city_medians(self, sess: Session) -> dict[str, tuple[float, float]]:
        rows = sess.execute(select(Restaurant.city, Restaurant.lat, Restaurant.lng)).all()
        by_city: dict[str, list[tuple[float, float]]] = {}
        for city, lat, lng in rows:
            by_city.setdefault(city, []).append((lat, lng))
        return {
            city: (
                statistics.median(p[0] for p in pts),
                statistics.median(p[1] for p in pts),
            )
            for city, pts in by_city.items()
        }

    def dispose(self) -> None:
        self.engine.dispose()


class SeedValidationError(ValueError):
    """Raised when the dataset fails integrity checks before seeding."""


def validate_dataset(restaurants: list[dict[str, Any]], dishes: list[dict[str, Any]]) -> dict[str, Any]:
    if len(restaurants) != 120:
        raise SeedValidationError(f"Expected 120 restaurants, got {len(restaurants)}")
    if len(dishes) != 3000:
        raise SeedValidationError(f"Expected 3000 dishes, got {len(dishes)}")

    r_ids: set[str] = set()
    cities_seen: set[str] = set()
    closed_ids: list[str] = []

    for r in restaurants:
        rid = str(r["id"])
        if rid in r_ids:
            raise SeedValidationError(f"Duplicate restaurant id: {rid}")
        r_ids.add(rid)
        city = str(r["city"])
        if city not in CITIES:
            raise SeedValidationError(f"Unexpected city: {city}")
        cities_seen.add(city)
        if not bool(r["is_open"]):
            closed_ids.append(rid)

    if cities_seen != set(CITIES):
        raise SeedValidationError(f"Cities mismatch: {cities_seen}")
    if len(closed_ids) != 9:
        raise SeedValidationError(f"Expected 9 closed restaurants, got {len(closed_ids)}")

    d_ids: set[str] = set()
    per_restaurant: dict[str, int] = {rid: 0 for rid in r_ids}
    spice_zero = 0

    for d in dishes:
        did = str(d["id"])
        if did in d_ids:
            raise SeedValidationError(f"Duplicate dish id: {did}")
        d_ids.add(did)
        rid = str(d["restaurant_id"])
        if rid not in r_ids:
            raise SeedValidationError(f"Dish {did} references unknown restaurant {rid}")
        per_restaurant[rid] += 1

        if d["veg_type"] not in ("veg", "egg", "nonveg"):
            raise SeedValidationError(f"Invalid veg_type for {did}: {d['veg_type']}")
        spice = int(d["spice_level"])
        if not (0 <= spice <= 5):
            raise SeedValidationError(f"Invalid spice_level for {did}: {spice}")
        if spice == 0:
            spice_zero += 1
        if not isinstance(d["price"], int) or d["price"] <= 0:
            raise SeedValidationError(f"Invalid integer price for {did}: {d['price']}")
        if not isinstance(d["prep_minutes"], int) or d["prep_minutes"] < 0:
            raise SeedValidationError(f"Invalid prep_minutes for {did}: {d['prep_minutes']}")
        for a in d.get("allergens", []):
            if a not in ALLERGEN_LABELS:
                raise SeedValidationError(f"Unexpected allergen label for {did}: {a}")

    bad_counts = {rid: c for rid, c in per_restaurant.items() if c != 25}
    if bad_counts:
        raise SeedValidationError(f"Restaurants without exactly 25 dishes: {bad_counts}")

    return {
        "restaurants": len(restaurants),
        "dishes": len(dishes),
        "closed_restaurants": len(closed_ids),
        "closed_ids": sorted(closed_ids),
        "spice_zero_rows": spice_zero,
        "cities": sorted(cities_seen),
    }


def seed_database(db: Database, dataset_dir: Path, force: bool = False) -> dict[str, Any]:
    """Read official JSON files once and idempotently upsert restaurants and dishes."""
    r_path = dataset_dir / "restaurants.json"
    d_path = dataset_dir / "dishes.json"
    if not r_path.exists() or not d_path.exists():
        raise SeedValidationError(f"Missing dataset files in {dataset_dir}")

    # Fast check: if already seeded with exact counts and not forced, skip re-reading JSON
    if not force:
        with db.session() as sess:
            r_count = sess.scalar(select(func.count()).select_from(Restaurant))
            d_count = sess.scalar(select(func.count()).select_from(Dish))
            if r_count == 120 and d_count == 3000:
                closed = sorted(
                    sess.execute(select(Restaurant.id).where(Restaurant.is_open.is_(False))).scalars().all()
                )
                spice_zero = len(
                    sess.execute(select(Dish.id).where(Dish.spice_level == 0)).all()
                )
                return {
                    "restaurants": r_count,
                    "dishes": d_count,
                    "closed_restaurants": len(closed),
                    "closed_ids": closed,
                    "spice_zero_rows": spice_zero,
                    "skipped": True,
                }

    # Read ONLY restaurants.json and dishes.json (leave intents.json exclusively for eval)
    restaurants = json.loads(r_path.read_text(encoding="utf-8"))
    dishes = json.loads(d_path.read_text(encoding="utf-8"))
    stats = validate_dataset(restaurants, dishes)

    with db.session() as sess:
        if not db.is_sqlite:
            # Concurrent cold starts may all see an initially empty catalogue.
            sess.execute(text("SELECT pg_advisory_xact_lock(9147632)"))
            if not force and sess.scalar(select(func.count()).select_from(Dish)) == 3000 and sess.scalar(select(func.count()).select_from(Restaurant)) == 120:
                return {**stats, "skipped": True}
        existing_r = {row.id: row for row in sess.execute(select(Restaurant)).scalars().all()}
        for r in restaurants:
            obj = existing_r.get(r["id"])
            if obj is None:
                obj = Restaurant(id=r["id"])
                sess.add(obj)
            obj.name = str(r["name"])
            obj.city = str(r["city"])
            obj.cuisine = str(r["cuisine"])
            obj.description = str(r.get("description", ""))
            obj.lat = float(r["lat"])
            obj.lng = float(r["lng"])
            obj.rating = float(r["rating"])
            obj.open_hours = str(r.get("open_hours", ""))
            obj.is_open = bool(r["is_open"])
            obj.price_band = int(r.get("price_band", 2))
        sess.flush()

        existing_d = {row.id: row for row in sess.execute(select(Dish)).scalars().all()}
        for d in dishes:
            obj = existing_d.get(d["id"])
            if obj is None:
                obj = Dish(id=d["id"])
                sess.add(obj)
            obj.restaurant_id = str(d["restaurant_id"])
            obj.name = str(d["name"])
            obj.veg_type = str(d["veg_type"])
            obj.jain_friendly = bool(d["jain_friendly"])
            obj.spice_level = int(d["spice_level"])
            obj.allergens_json = json.dumps(sorted(set(str(a) for a in d.get("allergens", []))))
            obj.price = int(d["price"])
            obj.prep_minutes = int(d["prep_minutes"])
            obj.rating = float(d["rating"])

        sess.commit()

    stats["skipped"] = False
    logger.info("Seeded database: %s restaurants, %s dishes, %s closed, %s spice=0",
                stats["restaurants"], stats["dishes"], stats["closed_restaurants"], stats["spice_zero_rows"])
    return stats
