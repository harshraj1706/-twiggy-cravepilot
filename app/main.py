"""Twiggy Genie FastAPI application: single service, three entry points (UI, REST, MCP).

Entry points:
- Browser UI: / and /assets/* (explicit routes; never swallow /mcp)
- REST API: /api/auth/*, /api/profile, /api/eval/token, /api/restaurants*, /api/cart*, /api/orders*, /api/chat
- MCP Streamable HTTP: exactly /mcp (mounted at / LAST with session_manager.run() in host lifespan)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlalchemy import func, select

from app.commerce import cart as cart_svc
from app.commerce import catalogue as cat_svc
from app.commerce import checkout as checkout_svc
from app.commerce import orders as orders_svc
from app.commerce.errors import CommerceError
from app.commerce.policy import allergen_safety_note, dish_eta, is_dessert_dish, normalize_allergens, normalize_diet
from app.config import (
    ALLERGEN_LABELS,
    BASE_DIR,
    CITIES,
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    DIETS,
    SESSION_COOKIE_NAME,
    SIMULATED_CITY_ADDRESSES,
    Clock,
    Settings,
    ensure_utc,
)
from app.genie.controller import mint_genie_bearer, revoke_genie_bearer, sse_event, stream_chat_turn
from app.genie.mcp_client import GenieMCPClient
from app.genie.state import reset_temporary_constraints, resolve_effective_constraints
from app.protocol import build_mcp_server
from app.security import (
    SlidingWindowRateLimiter,
    constant_time_equal,
    generate_token,
    hash_password,
    hash_token,
    redact_text,
    verify_password,
)
from app.store import AuthSession, Database, Profile, Restaurant, User, seed_database

logger = logging.getLogger("twiggy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

WEB_DIR = BASE_DIR / "web"


# ── Pydantic Request Schemas ──────────────────────────────────────────────────

class _StrictReq(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SignupRequest(_StrictReq):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    city: str
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    budget: int = Field(default=500, ge=50, le=50000)
    address: str = ""
    lat: float | None = None
    lng: float | None = None

    @field_validator("city")
    @classmethod
    def _val_city(cls, v: str) -> str:
        if v not in CITIES:
            raise ValueError(f"Unsupported city '{v}'. Allowed: {', '.join(CITIES)}")
        return v


class LoginRequest(_StrictReq):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class ProfilePatchRequest(_StrictReq):
    city: str | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    diet: str | None = None
    allergens: list[str] | None = None
    budget: int | None = Field(default=None, ge=50, le=50000)

    @field_validator("city")
    @classmethod
    def _val_city(cls, v: str | None) -> str | None:
        if v is not None and v not in CITIES:
            raise ValueError(f"Unsupported city '{v}'. Allowed: {', '.join(CITIES)}")
        return v


class EvalTokenRequest(_StrictReq):
    diet: str = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int | None = Field(default=None, ge=50, le=50000)
    lat: float | None = None
    lng: float | None = None

    @field_validator("city")
    @classmethod
    def _val_city(cls, v: str) -> str:
        if v not in CITIES:
            raise ValueError(f"Unsupported city '{v}'. Allowed: {', '.join(CITIES)}")
        return v


class CartItemEditRequest(_StrictReq):
    dish_id: str
    quantity: StrictInt = Field(default=1, ge=1, le=99)
    action: Literal["add", "set", "remove", "swap"] = "add"
    replace_dish_id: str | None = None
    expected_version: StrictInt | None = None
    constraints: dict[str, Any] | None = None


class PlaceOrderRequest(_StrictReq):
    confirmation_id: str = Field(min_length=16, max_length=256)


class ChatRequest(_StrictReq):
    message: str = Field(default="", max_length=500)
    thread_id: str = Field(default="default", min_length=1, max_length=128)
    client_turn_id: str | None = Field(default=None, max_length=128)
    ui_action: dict[str, Any] | None = None


# ── Helper functions ──────────────────────────────────────────────────────────

def _serialize_user(user: User) -> dict[str, Any]:
    return {"id": user.id, "email": user.email, "kind": user.kind}


def _serialize_profile(profile: Profile) -> dict[str, Any]:
    return {
        "user_id": profile.user_id,
        "address": profile.address,
        "city": profile.city,
        "lat": profile.lat,
        "lng": profile.lng,
        "diet": profile.diet,
        "allergens": profile.allergens,
        "budget": profile.budget,
        "revision": profile.revision,
    }


def _set_auth_cookies(response: Response, settings: Settings, raw_session: str, csrf_token: str) -> None:
    max_age = settings.session_ttl_hours * 3600
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_session,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        max_age=max_age,
        httponly=False,  # double-submit CSRF cookie readable by same-origin JS
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# ── App Factory ───────────────────────────────────────────────────────────────

def create_app(
    settings: Settings | None = None,
    clock: Clock | None = None,
    *,
    seed_on_startup: bool = True,
) -> FastAPI:
    cfg = settings or Settings()
    clk = clock or Clock()
    # Temporary demo storage is isolated to the running instance until Postgres is linked.
    if os.getenv("VERCEL") == "1" and cfg.database_url.startswith("sqlite"):
        cfg.database_url = "sqlite:////tmp/twiggy-demo.db"
    db = Database(cfg.database_url)
    limiter = SlidingWindowRateLimiter()

    mcp, mcp_asgi = build_mcp_server(db, clk, cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        db.create_schema()
        if seed_on_startup:
            try:
                stats = seed_database(db, cfg.dataset_dir, force=False)
                logger.info("DB ready: %s restaurants, %s dishes (skipped=%s)",
                            stats["restaurants"], stats["dishes"], stats.get("skipped"))
            except Exception as exc:
                logger.error("Dataset seed failed: %s", exc)
                raise

        stop_event = asyncio.Event()

        async def lifecycle_loop() -> None:
            while not stop_event.is_set():
                try:
                    changed = orders_svc.advance_all_active_orders(db, clk, cfg)
                    if changed:
                        logger.info("Lifecycle simulator advanced %d order(s)", len(changed))
                except Exception as exc:
                    logger.warning("Lifecycle tick error: %s", type(exc).__name__)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

        bg_task: asyncio.Task[None] | None = None
        async with mcp.session_manager.run():
            # Catch up any orders on restart immediately
            try:
                orders_svc.advance_all_active_orders(db, clk, cfg)
            except Exception:
                pass
            if cfg.enable_lifecycle_task:
                bg_task = asyncio.create_task(lifecycle_loop())
            try:
                yield
            finally:
                stop_event.set()
                if bg_task is not None:
                    bg_task.cancel()
                    try:
                        await bg_task
                    except asyncio.CancelledError:
                        pass
                db.dispose()

    app = FastAPI(title="Twiggy Genie", lifespan=lifespan)
    app.state.db = db
    app.state.clock = clk
    app.state.settings = cfg
    app.state.limiter = limiter
    app.state.mcp = mcp

    # Error handlers with stable JSON codes
    @app.exception_handler(CommerceError)
    async def _commerce_err_handler(_req: Request, exc: CommerceError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def _validation_err_handler(_req: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={"code": "INVALID_INPUT", "message": "Invalid request payload.", "details": exc.errors()},
        )

    # Reject client identity override query params/headers on user routes
    def _reject_identity_override(request: Request) -> None:
        forbidden = ("user_id", "owner_id", "account_id")
        for key in forbidden:
            if key in request.query_params:
                raise CommerceError(
                    "IDENTITY_OVERRIDE_FORBIDDEN",
                    f"Client-supplied '{key}' is not permitted; identity comes from your session.",
                    http_status=400,
                )

    def _authenticate(request: Request, *, check_csrf: bool = False) -> tuple[str, str | None, str]:
        """Return (user_id, raw_bearer_if_used, auth_mode['bearer'|'cookie'])."""
        _reject_identity_override(request)
        auth_header = request.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            raw = auth_header[7:].strip()
            if not raw:
                raise CommerceError("UNAUTHORIZED", "Empty bearer token.", http_status=401)
            digest = hash_token(raw)
            now = clk.now()
            with db.session() as sess:
                auth_sess = sess.get(AuthSession, digest)
                if (
                    auth_sess is None
                    or auth_sess.revoked_at is not None
                    or (ensure_utc(auth_sess.expires_at) is not None and ensure_utc(auth_sess.expires_at) <= now)  # type: ignore[operator]
                ):
                    raise CommerceError("UNAUTHORIZED", "Invalid or expired bearer token.", http_status=401)
                return auth_sess.user_id, raw, "bearer"

        cookie_tok = request.cookies.get(SESSION_COOKIE_NAME)
        if not cookie_tok:
            raise CommerceError("UNAUTHORIZED", "Authentication required.", http_status=401)

        if check_csrf and request.method in ("POST", "PATCH", "PUT", "DELETE"):
            csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME)
            csrf_header = request.headers.get(CSRF_HEADER_NAME)
            if not constant_time_equal(csrf_cookie, csrf_header):
                raise CommerceError("CSRF_INVALID", "Missing or invalid CSRF token.", http_status=403)

        digest = hash_token(cookie_tok)
        now = clk.now()
        with db.session() as sess:
            auth_sess = sess.get(AuthSession, digest)
            if (
                auth_sess is None
                or auth_sess.revoked_at is not None
                or (ensure_utc(auth_sess.expires_at) is not None and ensure_utc(auth_sess.expires_at) <= now)  # type: ignore[operator]
            ):
                raise CommerceError("UNAUTHORIZED", "Session expired. Please log in again.", http_status=401)
            return auth_sess.user_id, None, "cookie"

    # Security response headers middleware
    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    # ── Health & Explicit Static Frontend Routes ──────────────────────────────

    @app.get("/health")
    async def health() -> dict[str, Any]:
        with db.session() as sess:
            r_count = int(sess.scalar(select(func.count()).select_from(Restaurant)) or 0)
        return {
            "status": "ok",
            "restaurants": r_count,
            "mcp_endpoint": "/mcp",
            "llm_configured": bool(cfg.groq_api_key),
            "storage": ("temporary-demo" if os.getenv("VERCEL") == "1" else "sqlite") if db.is_sqlite else "postgresql",
        }

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html", media_type="text/html")

    if WEB_DIR.exists():
        app.mount("/assets", StaticFiles(directory=str(WEB_DIR)), name="assets")

    # ── Auth & Profile Routes ─────────────────────────────────────────────────

    @app.post("/api/auth/guest", status_code=201)
    async def guest(payload: EvalTokenRequest, request: Request, response: Response) -> dict[str, Any]:
        """Create an isolated, expiring demo session without a password or an exposed bearer."""
        if not limiter.allow(f"guest:{_client_ip(request)}", limit=30, window_seconds=60):
            raise CommerceError("RATE_LIMITED", "Please wait a minute and retry.", http_status=429)
        if request.headers.get("x-twiggy-demo") != "1":
            raise CommerceError("INVALID_REQUEST", "Open the demo from Twiggy.", http_status=403)
        allergens, _ = normalize_allergens(payload.allergens, strict=True)
        now = clk.now()
        token = generate_token(32)
        uid = f"DEMO-{generate_token(12)}"
        user = User(id=uid, kind="guest", created_at=now)
        profile = Profile(user_id=uid, city=payload.city, address=SIMULATED_CITY_ADDRESSES[payload.city],
                          diet=normalize_diet(payload.diet) or "veg", budget=payload.budget or 500,
                          allergens_json=json.dumps(allergens), revision=1, updated_at=now)
        with db.session() as sess:
            sess.add(user)
            sess.flush()
            sess.add(profile)
            sess.add(AuthSession(token_hash=hash_token(token), user_id=uid, scope="web",
                                 expires_at=now + timedelta(hours=cfg.session_ttl_hours), created_at=now))
            sess.commit()
        _set_auth_cookies(response, cfg, token, generate_token(24))
        return {"user": _serialize_user(user), "profile": _serialize_profile(profile)}

    @app.post("/api/auth/signup", status_code=201)
    async def signup(payload: SignupRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = _client_ip(request)
        if not limiter.allow(f"signup:{ip}", limit=30, window_seconds=60):
            raise CommerceError("RATE_LIMITED", "Too many signup attempts. Please wait a minute.", http_status=429)

        email = payload.email.strip().lower()
        diet = normalize_diet(payload.diet) or "veg"
        allergens, _ = normalize_allergens(payload.allergens, strict=True)
        now = clk.now()

        with db.session() as sess:
            existing = sess.execute(select(User).where(User.email == email)).scalar_one_or_none()
            if existing is not None:
                raise CommerceError("EMAIL_EXISTS", "An account with this email already exists.", http_status=409)

            uid = f"USR-{generate_token(12)}"
            user = User(
                id=uid,
                email=email,
                password_hash=hash_password(payload.password),
                kind="account",
                created_at=now,
            )
            profile = Profile(
                user_id=uid,
                address=payload.address.strip() or SIMULATED_CITY_ADDRESSES.get(payload.city, f"Simulated Home, {payload.city}"),
                city=payload.city,
                lat=payload.lat,
                lng=payload.lng,
                diet=diet,
                allergens_json=json.dumps(allergens),
                budget=int(payload.budget),
                revision=1,
                updated_at=now,
            )
            raw_session = generate_token(32)
            sess.add(user)
            sess.flush()
            sess.add(profile)
            sess.flush()
            sess.add(
                AuthSession(
                    token_hash=hash_token(raw_session),
                    user_id=uid,
                    scope="web",
                    expires_at=now + timedelta(hours=cfg.session_ttl_hours),
                    revoked_at=None,
                    created_at=now,
                )
            )
            sess.commit()
            user_dict = _serialize_user(user)
            prof_dict = _serialize_profile(profile)

        csrf = generate_token(24)
        _set_auth_cookies(response, cfg, raw_session, csrf)
        return {"user": user_dict, "profile": prof_dict}

    @app.post("/api/auth/login")
    async def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = _client_ip(request)
        if not limiter.allow(f"login:{ip}", limit=40, window_seconds=60):
            raise CommerceError("RATE_LIMITED", "Too many login attempts. Please wait a minute.", http_status=429)

        email = payload.email.strip().lower()
        now = clk.now()

        with db.session() as sess:
            user = sess.execute(select(User).where(User.email == email, User.kind == "account")).scalar_one_or_none()
            if user is None or not user.password_hash or not verify_password(user.password_hash, payload.password):
                raise CommerceError("INVALID_CREDENTIALS", "Invalid email or password.", http_status=401)

            # Rotate session: revoke old cookie session if present
            old_cookie = request.cookies.get(SESSION_COOKIE_NAME)
            if old_cookie:
                old_sess = sess.get(AuthSession, hash_token(old_cookie))
                if old_sess and old_sess.revoked_at is None:
                    old_sess.revoked_at = now

            raw_session = generate_token(32)
            sess.add(
                AuthSession(
                    token_hash=hash_token(raw_session),
                    user_id=user.id,
                    scope="web",
                    expires_at=now + timedelta(hours=cfg.session_ttl_hours),
                    revoked_at=None,
                    created_at=now,
                )
            )
            profile = sess.get(Profile, user.id)
            assert profile is not None
            sess.commit()
            user_dict = _serialize_user(user)
            prof_dict = _serialize_profile(profile)

        csrf = generate_token(24)
        _set_auth_cookies(response, cfg, raw_session, csrf)
        return {"user": user_dict, "profile": prof_dict}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        cookie_tok = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie_tok:
            with db.session() as sess:
                row = sess.get(AuthSession, hash_token(cookie_tok))
                if row and row.revoked_at is None:
                    row.revoked_at = clk.now()
                    sess.commit()
        _clear_auth_cookies(response)
        return {"status": "logged_out"}

    @app.get("/api/profile")
    async def get_profile(request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request)
        with db.session() as sess:
            user = sess.get(User, user_id)
            profile = sess.get(Profile, user_id)
            if user is None or profile is None:
                raise CommerceError("PROFILE_NOT_FOUND", "Profile not found.", http_status=404)
            return {"user": _serialize_user(user), "profile": _serialize_profile(profile)}

    @app.patch("/api/profile")
    async def patch_profile(payload: ProfilePatchRequest, request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request, check_csrf=True)
        now = clk.now()

        with db.session() as sess:
            db.begin_immediate(sess, user_id)
            user = sess.get(User, user_id)
            profile = sess.get(Profile, user_id)
            if user is None or profile is None:
                raise CommerceError("PROFILE_NOT_FOUND", "Profile not found.", http_status=404)

            changed = False
            if payload.city is not None and payload.city != profile.city:
                profile.lat = profile.lng = None
                profile.address = SIMULATED_CITY_ADDRESSES[payload.city]
                profile.city = payload.city
                changed = True
            if payload.address is not None:
                profile.address = payload.address.strip() or SIMULATED_CITY_ADDRESSES.get(profile.city, f"Simulated Home, {profile.city}")
                changed = True
            if payload.lat is not None:
                profile.lat = payload.lat
                changed = True
            if payload.lng is not None:
                profile.lng = payload.lng
                changed = True
            if payload.diet is not None:
                diet = normalize_diet(payload.diet)
                if diet and diet != profile.diet:
                    profile.diet = diet
                    changed = True
            if payload.allergens is not None:
                norm_algs, _ = normalize_allergens(payload.allergens, strict=True)
                if norm_algs != profile.allergens:
                    profile.allergens = norm_algs
                    changed = True
            if payload.budget is not None and int(payload.budget) != profile.budget:
                profile.budget = int(payload.budget)
                changed = True

            if changed:
                profile.revision += 1
                profile.updated_at = now
                cart_svc.invalidate_active_previews(sess, user_id, "PROFILE_MODIFIED", now)
                sess.commit()

            return {"user": _serialize_user(user), "profile": _serialize_profile(profile)}

    # ── Eval Token Minting Endpoint ───────────────────────────────────────────

    @app.post("/api/eval/token")
    async def create_eval_token(payload: EvalTokenRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = _client_ip(request)
        if not limiter.allow(f"eval_token:{ip}", limit=300, window_seconds=60):
            raise CommerceError("RATE_LIMITED", "Too many token requests.", http_status=429)

        diet = normalize_diet(payload.diet) or "veg"
        allergens, _ = normalize_allergens(payload.allergens, strict=True)
        budget = int(payload.budget) if payload.budget is not None else cfg.eval_default_budget
        now = clk.now()

        # ALWAYS create a fresh synthetic isolated user even for identical input
        uid = f"EVAL-{generate_token(12)}"
        raw_token = generate_token(32)
        expires_at = now + timedelta(hours=cfg.eval_token_ttl_hours)

        with db.session() as sess:
            sess.add(
                User(
                    id=uid,
                    email=None,
                    password_hash=None,
                    kind="eval",
                    created_at=now,
                )
            )
            sess.flush()
            sess.add(
                Profile(
                    user_id=uid,
                    address=SIMULATED_CITY_ADDRESSES.get(payload.city, f"Simulated Home, {payload.city}"),
                    city=payload.city,
                    lat=payload.lat,
                    lng=payload.lng,
                    diet=diet,
                    allergens_json=json.dumps(allergens),
                    budget=budget,
                    revision=1,
                    updated_at=now,
                )
            )
            sess.flush()
            sess.add(
                AuthSession(
                    token_hash=hash_token(raw_token),
                    user_id=uid,
                    scope="eval",
                    expires_at=expires_at,
                    revoked_at=None,
                    created_at=now,
                )
            )
            sess.commit()

        response.headers["Cache-Control"] = "no-store"
        return {"token": raw_token}

    # ── Time-Aware Real Catalogue Recommendations (Asia/Kolkata) ──────────────

    def _ist_context(now_utc: datetime) -> dict[str, Any]:
        ist = timezone(timedelta(hours=5, minutes=30))
        local = now_utc.astimezone(ist)
        h = local.hour
        if 6 <= h < 11:
            return {
                "period": "breakfast",
                "greeting": "Good morning",
                "subtitle": "What's for breakfast today?",
                "heading": "Breakfast picks",
                "cuisines": ("South Indian", "Healthy"),
                "exclude_desserts": True,
                "sort_by": "rating",
                "max_spice": 3,
                "ist_time": local.strftime("%H:%M IST"),
            }
        if 11 <= h < 16:
            return {
                "period": "lunch",
                "greeting": "Good afternoon",
                "subtitle": "What's for lunch today?",
                "heading": "Lunch under your budget",
                "cuisines": (),
                "exclude_desserts": True,
                "sort_by": "rating",
                "max_spice": None,
                "ist_time": local.strftime("%H:%M IST"),
            }
        if 16 <= h < 19:
            return {
                "period": "snacks",
                "greeting": "Good afternoon",
                "subtitle": "Ready for evening snacks?",
                "heading": "Evening cravings",
                "cuisines": ("Street Food", "South Indian"),
                "exclude_desserts": False,
                "sort_by": "eta",
                "max_spice": None,
                "ist_time": local.strftime("%H:%M IST"),
            }
        if 19 <= h < 23:
            return {
                "period": "dinner",
                "greeting": "Good evening",
                "subtitle": "What's for dinner today?",
                "heading": "Dinner recommendations",
                "cuisines": (),
                "exclude_desserts": True,
                "sort_by": "rating",
                "max_spice": None,
                "ist_time": local.strftime("%H:%M IST"),
            }
        return {
            "period": "late_night",
            "greeting": "Still up",
            "subtitle": "Quick late-night bites nearby.",
            "heading": "Late-night favourites",
            "cuisines": (),
            "exclude_desserts": False,
            "sort_by": "eta",
            "max_spice": None,
            "ist_time": local.strftime("%H:%M IST"),
        }

    @app.get("/api/recommendations")
    async def rest_recommendations(
        request: Request,
        city: str | None = Query(default=None),
        thread_id: str | None = Query(default=None),
        limit: int = Query(default=4, ge=1, le=8),
    ) -> dict[str, Any]:
        """Return real, policy-filtered time-aware picks using Asia/Kolkata time.

        Applies saved profile + active cart + active conversation constraints on the backend.
        """
        _reject_identity_override(request)
        user_id: str | None = None
        try:
            user_id, _, _ = _authenticate(request)
        except CommerceError:
            user_id = None

        ctx = _ist_context(clk.now())
        display_name: str | None = None
        eff_constraints: dict[str, Any] = {}

        with db.session() as sess:
            if user_id:
                user = sess.get(User, user_id)
                profile = sess.get(Profile, user_id)
                if profile is None:
                    raise CommerceError("PROFILE_NOT_FOUND", "Profile not found.", http_status=404)
                eff_constraints = resolve_effective_constraints(sess, user_id, thread_id)
                eff_city = profile.city
                eff_diet = eff_constraints["diet"]
                eff_allergens = eff_constraints["excluded_allergens"]
                eff_budget = int(eff_constraints["budget"])
                eff_strict = bool(eff_constraints["budget_strict_lt"])
                eff_eta = eff_constraints.get("max_eta_minutes")
                eff_min_spice = eff_constraints.get("min_spice")
                eff_max_spice = eff_constraints.get("max_spice")
                eff_cuisine = eff_constraints.get("cuisine")
                eff_excl_desserts = bool(ctx["exclude_desserts"] or eff_constraints.get("exclude_desserts"))
                origin_lat, origin_lng, origin_source = cat_svc.get_user_origin(db, sess, profile)
                if user and user.email:
                    raw_name = user.email.split("@", 1)[0].replace(".", " ").replace("_", " ").strip()
                    display_name = raw_name.split()[0].capitalize() if raw_name else None
            else:
                eff_city = city if city in CITIES else "Bengaluru"
                eff_diet = "veg"
                eff_allergens = []
                eff_budget = 500
                eff_strict = False
                eff_eta = None
                eff_min_spice = None
                eff_max_spice = None
                eff_cuisine = None
                eff_excl_desserts = bool(ctx["exclude_desserts"])
                medians = db.city_medians(sess)
                if eff_city not in medians:
                    return {**ctx, "city": eff_city, "greeting_line": f"{ctx['greeting']}!", "items": []}
                origin_lat, origin_lng = medians[eff_city]
                origin_source = "city_median_estimate"

            from app.commerce.policy import budget_exceeded, check_dish_eligibility
            from app.store import Dish

            rests = sess.execute(
                select(Restaurant).where(Restaurant.city == eff_city, Restaurant.is_open.is_(True))
            ).scalars().all()
            r_map = {r.id: r for r in rests}
            dishes = sess.execute(select(Dish).where(Dish.restaurant_id.in_(list(r_map.keys())))).scalars().all() if r_map else []

            picks: list[dict[str, Any]] = []
            for d in dishes:
                r = r_map[d.restaurant_id]
                if eff_excl_desserts and is_dessert_dish(d.name, r.cuisine):
                    continue
                if budget_exceeded(d.price, eff_budget, eff_strict):
                    continue
                if eff_max_spice is not None and d.spice_level > int(eff_max_spice):
                    continue
                eta, travel_min, prep_min, dist_km = dish_eta(origin_lat, origin_lng, r.lat, r.lng, d.prep_minutes)
                reasons = check_dish_eligibility(
                    dish_veg_type=d.veg_type,
                    dish_jain_friendly=d.jain_friendly,
                    dish_allergens=d.allergens,
                    dish_spice_level=d.spice_level,
                    dish_price=d.price,
                    restaurant_is_open=r.is_open,
                    restaurant_city=r.city,
                    user_city=eff_city,
                    effective_diet=eff_diet,
                    excluded_allergens=eff_allergens,
                    min_spice=eff_min_spice,
                    max_eta_minutes=eff_eta,
                    eta_minutes=eta,
                )
                if reasons:
                    continue
                cuisine_match_boost = 0 if (not eff_cuisine or r.cuisine.lower() == str(eff_cuisine).lower()) else 1
                cuisine_boost = 0 if (not ctx["cuisines"] or r.cuisine in ctx["cuisines"]) else 1
                spice_boost = 0 if (ctx["max_spice"] is None or d.spice_level <= ctx["max_spice"]) else 1
                picks.append({
                    "dish_id": d.id,
                    "restaurant_id": r.id,
                    "restaurant_name": r.name,
                    "cuisine": r.cuisine,
                    "name": d.name,
                    "price": d.price,
                    "rating": d.rating,
                    "spice_level": d.spice_level,
                    "veg_type": d.veg_type,
                    "jain_friendly": d.jain_friendly,
                    "allergens": d.allergens,
                    "prep_minutes": prep_min,
                    "travel_minutes": travel_min,
                    "eta_minutes": eta,
                    "distance_km": dist_km,
                    "_sort": (
                        cuisine_match_boost,
                        cuisine_boost,
                        spice_boost,
                        eta if ctx["sort_by"] == "eta" else -d.rating,
                        -d.rating if ctx["sort_by"] == "eta" else eta,
                        d.price,
                        d.id,
                    ),
                })

            picks.sort(key=lambda x: x["_sort"])
            # Pick diverse restaurants for homepage discovery
            selected: list[dict[str, Any]] = []
            seen_rest: set[str] = set()
            for item in picks:
                if item["restaurant_id"] in seen_rest:
                    continue
                seen_rest.add(item["restaurant_id"])
                clean = {k: v for k, v in item.items() if k != "_sort"}
                selected.append(clean)
                if len(selected) >= limit:
                    break

        greeting_line = f"{ctx['greeting']}, {display_name}" if display_name else ctx["greeting"]
        return {
            "period": ctx["period"],
            "ist_time": ctx["ist_time"],
            "greeting": greeting_line,
            "subtitle": ctx["subtitle"],
            "heading": ctx["heading"],
            "city": eff_city,
            "effective_diet": eff_diet,
            "excluded_allergens": eff_allergens,
            "effective_budget": eff_budget,
            "budget_strict_lt": eff_strict,
            "max_eta_minutes": eff_eta,
            "min_spice": eff_min_spice,
            "max_spice": eff_max_spice,
            "cuisine": eff_cuisine,
            "has_temporary_filters": bool(eff_constraints.get("has_temporary_filters", False)),
            "origin_source": origin_source,
            "allergen_note": allergen_safety_note(eff_allergens),
            "items": selected,
        }

    @app.post("/api/constraints/reset")
    async def rest_reset_constraints(request: Request) -> dict[str, Any]:
        """Reset temporary meal preferences while preserving permanent diet and allergen rules."""
        user_id, _, _ = _authenticate(request, check_csrf=True)
        body: dict[str, Any] = {}
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                body = raw
        except Exception:
            body = {}
        thread_id = body.get("thread_id")
        with db.session() as sess:
            db.begin_immediate(sess, user_id)
            updated = reset_temporary_constraints(sess, user_id, str(thread_id) if thread_id else None, clk)
        return {"status": "ok", "effective_constraints": updated}

    # ── REST Commerce Routes (share exact same commerce functions) ────────────

    @app.get("/api/restaurants")
    async def rest_search_restaurants(
        request: Request,
        query: str | None = None,
        cuisine: str | None = None,
        veg: bool | None = None,
        diet: str | None = None,
        min_rating: float | None = None,
        max_price: int | None = None,
        max_total: int | None = None,
        max_eta_minutes: int | None = None,
        min_spice: int | None = None,
        exclude_allergens: str | None = None,
        quantity: int = Query(default=1, ge=1, le=99),
        limit: int = Query(default=10, ge=1, le=50),
    ) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request)
        alg_list = [a.strip() for a in exclude_allergens.split(",") if a.strip()] if exclude_allergens else None
        with db.session() as sess:
            return cat_svc.search_restaurants(
                db,
                sess,
                user_id=user_id,
                query=query,
                cuisine=cuisine,
                veg=veg,
                diet=diet,
                min_rating=min_rating,
                max_price=max_price,
                max_total=max_total,
                max_eta_minutes=max_eta_minutes,
                min_spice=min_spice,
                exclude_allergens=alg_list,
                quantity=quantity,
                limit=limit,
            )

    @app.get("/api/restaurants/{restaurant_id}/menu")
    async def rest_get_menu(
        restaurant_id: str,
        request: Request,
        eligible_only: bool = False,
    ) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request)
        with db.session() as sess:
            return cat_svc.get_menu(db, sess, user_id=user_id, restaurant_id=restaurant_id, eligible_only=eligible_only)

    @app.get("/api/cart")
    async def rest_get_cart(request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request)
        with db.session() as sess:
            return cart_svc.view_cart(db, sess, user_id=user_id)

    @app.post("/api/cart/items")
    async def rest_edit_cart(payload: CartItemEditRequest, request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request, check_csrf=True)
        with db.session() as sess:
            return cart_svc.edit_cart(
                db,
                sess,
                clk,
                user_id=user_id,
                dish_id=payload.dish_id,
                quantity=payload.quantity,
                action=payload.action,
                replace_dish_id=payload.replace_dish_id,
                expected_version=payload.expected_version,
                constraints=payload.constraints,
            )

    @app.post("/api/orders/preview")
    async def rest_preview_order(request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request, check_csrf=True)
        with db.session() as sess:
            return checkout_svc.preview_order(db, sess, clk, cfg, user_id=user_id)

    @app.post("/api/orders/place")
    async def rest_place_order(payload: PlaceOrderRequest, request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request, check_csrf=True)
        with db.session() as sess:
            return checkout_svc.place_order(
                db, sess, clk, cfg, user_id=user_id, confirmation_id=payload.confirmation_id
            )

    @app.get("/api/orders")
    async def rest_list_orders(request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request)
        with db.session() as sess:
            items = orders_svc.list_orders(db, sess, clk, cfg, user_id=user_id)
            return {"orders": items}

    @app.get("/api/orders/{order_id}")
    async def rest_track_order(order_id: str, request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request)
        with db.session() as sess:
            return orders_svc.track_order(db, sess, clk, cfg, user_id=user_id, order_id=order_id)

    @app.post("/api/orders/{order_id}/cancel")
    async def rest_cancel_order(order_id: str, request: Request) -> dict[str, Any]:
        user_id, _, _ = _authenticate(request, check_csrf=True)
        with db.session() as sess:
            return orders_svc.cancel_order(db, sess, clk, cfg, user_id=user_id, order_id=order_id)

    # ── SSE Stream: Order Lifecycle Events via track_order MCP adapter ────────

    @app.get("/api/orders/{order_id}/events")
    async def order_events_sse(order_id: str, request: Request) -> StreamingResponse:
        user_id, raw_bearer, _ = _authenticate(request)

        # Verify ownership immediately before opening SSE stream
        with db.session() as sess:
            orders_svc.track_order(db, sess, clk, cfg, user_id=user_id, order_id=order_id)

        async def event_gen():
            temp_hash: str | None = None
            active_bearer = raw_bearer
            if not active_bearer:
                active_bearer, temp_hash = mint_genie_bearer(db, clk, cfg, user_id)
            last_status: str | None = None
            try:
                async with GenieMCPClient(cfg.resolved_mcp_url(), active_bearer) as mcp_client:
                    for _ in range(120):
                        if await request.is_disconnected():
                            break
                        out = await mcp_client.call_tool("track_order", {"order_id": order_id})
                        if not out.ok:
                            yield sse_event("error", {"code": out.error_code or "TRACK_ERROR", "message": out.error_message or "Order not found."})
                            break
                        st = out.data.get("status")
                        if st != last_status:
                            last_status = st
                            yield sse_event("order", out.data)
                        if out.data.get("terminal"):
                            yield sse_event("done", {"order_id": order_id, "status": st})
                            break
                        await asyncio.sleep(2.0)
            finally:
                if temp_hash:
                    revoke_genie_bearer(db, clk, temp_hash)

        return StreamingResponse(
            event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    # ── SSE Stream: Genie Conversational Chat ─────────────────────────────────

    @app.post("/api/chat")
    async def chat_sse(payload: ChatRequest, request: Request) -> StreamingResponse:
        user_id, raw_bearer, _ = _authenticate(request, check_csrf=True)
        if not limiter.allow(f"chat:{user_id}", limit=120, window_seconds=60):
            raise CommerceError("RATE_LIMITED", "Too many chat messages. Please slow down.", http_status=429)

        # Always use the configured listening port. Proxy Host headers can refer to port 443.
        runtime_cfg = cfg
        logger.info("Chat turn user=%s thread=%s len=%d ui_action=%s",
                    user_id[:10], payload.thread_id[:20], len(payload.message),
                    bool(payload.ui_action))

        return StreamingResponse(
            stream_chat_turn(
                db=db,
                clock=clk,
                settings=runtime_cfg,
                user_id=user_id,
                thread_id=payload.thread_id,
                message=payload.message,
                bearer_token=raw_bearer,
                client_turn_id=payload.client_turn_id,
                ui_action=payload.ui_action,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    # Mount authenticated MCP Streamable HTTP app at / LAST after all explicit routes
    app.mount("/", mcp_asgi)
    return app


app = create_app()
