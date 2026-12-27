"""Application configuration, constants, and injectable clock."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load standard .env only (never commit or log secrets).
load_dotenv(BASE_DIR / ".env", override=False)


def utc_now() -> datetime:
    """Return timezone-aware UTC now."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize a datetime (possibly naive from SQLite) to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class Clock:
    """Injectable clock for deterministic expiry and lifecycle testing."""

    def __init__(self, now_fn: Callable[[], datetime] = utc_now) -> None:
        self._now_fn = now_fn

    def now(self) -> datetime:
        return ensure_utc(self._now_fn())  # type: ignore[return-value]


def _parse_csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


@dataclass
class Settings:
    database_url: str = field(
        default_factory=lambda: os.getenv("DATABASE_URL", f"sqlite:///{(BASE_DIR / 'data' / 'twiggy.db').as_posix()}")
    )
    dataset_dir: Path = field(
        default_factory=lambda: Path(os.getenv("DATASET_DIR", str(BASE_DIR / "twiggy_genie_v1")))
    )
    groq_api_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", "").strip())
    groq_model: str = field(default_factory=lambda: os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip())
    groq_timeout_seconds: float = field(default_factory=lambda: float(os.getenv("GROQ_TIMEOUT_SECONDS", "8")))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8000")))
    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    internal_mcp_url: str = field(
        default_factory=lambda: os.getenv("INTERNAL_MCP_URL", "")
    )
    allowed_hosts: list[str] = field(
        default_factory=lambda: _parse_csv(
            os.getenv("ALLOWED_HOSTS", "127.0.0.1,localhost,0.0.0.0,testserver")
        )
    )
    allowed_origins: list[str] = field(
        default_factory=lambda: _parse_csv(
            os.getenv("ALLOWED_ORIGINS", "http://127.0.0.1:8000,http://localhost:8000")
        )
    )
    cookie_secure: bool = field(
        default_factory=lambda: os.getenv("COOKIE_SECURE", "false").lower() in ("1", "true", "yes")
    )
    session_ttl_hours: int = field(default_factory=lambda: int(os.getenv("SESSION_TTL_HOURS", "24")))
    eval_token_ttl_hours: int = field(default_factory=lambda: int(os.getenv("EVAL_TOKEN_TTL_HOURS", "24")))
    preview_ttl_seconds: int = field(default_factory=lambda: int(os.getenv("PREVIEW_TTL_SECONDS", "300")))
    genie_token_ttl_seconds: int = field(default_factory=lambda: int(os.getenv("GENIE_TOKEN_TTL_SECONDS", "120")))
    high_value_threshold: int = 2000
    eval_default_budget: int = 1000
    delivery_schedule_seconds: tuple[tuple[int, str], ...] = (
        (0, "PLACED"),
        (15, "ACCEPTED"),
        (35, "PREPARING"),
        (60, "OUT_FOR_DELIVERY"),
        (90, "DELIVERED"),
    )
    enable_lifecycle_task: bool = True

    def __post_init__(self) -> None:
        # Honour the standard Postgres URLs provisioned by Vercel Marketplace.
        for prefix in ("postgres://", "postgresql://"):
            if self.database_url.startswith(prefix):
                self.database_url = "postgresql+psycopg://" + self.database_url[len(prefix):]
                break
        if os.getenv("VERCEL") == "1":
            self.cookie_secure = True
            self.enable_lifecycle_task = False  # refresh on reads and SSE ticks
            for key in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_BRANCH_URL"):
                host = os.getenv(key, "").strip().lower()
                if host and "/" not in host and ":" not in host:
                    self.allowed_hosts.append(host)
                    self.allowed_origins.append(f"https://{host}")

    def resolved_mcp_url(self) -> str:
        if self.internal_mcp_url:
            return self.internal_mcp_url.rstrip("/")
        return f"http://127.0.0.1:{self.port}/mcp"


# Canonical supported constants
CITIES = ("Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune")
DIETS = ("veg", "jain", "eggetarian", "nonveg")
ALLERGEN_LABELS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")
ORDER_STATUSES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED")
CANCELLABLE_STATUSES = ("PLACED", "ACCEPTED")
TERMINAL_STATUSES = ("DELIVERED", "CANCELLED")
SESSION_COOKIE_NAME = "twiggy_session"
CSRF_COOKIE_NAME = "twiggy_csrf"
CSRF_HEADER_NAME = "x-csrf-token"

# Simulated city addresses (no PII)
SIMULATED_CITY_ADDRESSES: dict[str, str] = {
    "Bengaluru": "Simulated Home, Indiranagar Central, Bengaluru",
    "Mumbai": "Simulated Home, Bandra Central, Mumbai",
    "Delhi": "Simulated Home, Connaught Place, Delhi",
    "Hyderabad": "Simulated Home, Banjara Hills, Hyderabad",
    "Chennai": "Simulated Home, T. Nagar, Chennai",
    "Pune": "Simulated Home, Shivajinagar, Pune",
}
