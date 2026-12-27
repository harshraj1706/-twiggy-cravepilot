"""MCP Server (FastMCP v1, Streamable HTTP, stateless_http=True, json_response=True).

Exposes all eight tool names verbatim with strict Pydantic v2 input/output schemas:
  search_restaurants, get_menu, add_to_cart, view_cart,
  preview_order, place_order, track_order, cancel_order

Every request MUST carry a valid `Authorization: Bearer <token>` verified BEFORE dispatch.
"""

from __future__ import annotations

import contextvars
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent

from app.commerce import cart as cart_svc
from app.commerce import catalogue as cat_svc
from app.commerce import checkout as checkout_svc
from app.commerce import orders as orders_svc
from app.commerce.errors import CommerceError
from app.config import Clock, Settings, ensure_utc
from app.security import hash_token
from app.store import AuthSession, Database

# Per-request authenticated user identity derived from Bearer token
_current_user_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_current_user_id", default=None
)


def _require_user() -> str:
    uid = _current_user_id.get()
    if not uid:
        raise CommerceError("UNAUTHORIZED", "Missing or invalid bearer token.", http_status=401)
    return uid


# ── Strict Pydantic v2 Input / Output Schemas ─────────────────────────────────

class _StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchRestaurantsInput(_StrictInput):
    query: StrictStr | None = None
    cuisine: StrictStr | None = None
    veg: StrictBool | None = None
    diet: StrictStr | None = None
    min_rating: StrictFloat | StrictInt | None = None
    max_price: StrictInt | None = None
    max_total: StrictInt | None = None
    max_eta_minutes: StrictInt | None = None
    min_spice: StrictInt | None = None
    exclude_allergens: list[StrictStr] | None = None
    quantity: StrictInt = Field(default=1, ge=1, le=99)
    limit: StrictInt = Field(default=10, ge=1, le=50)
    exclude_desserts: StrictBool = False


class GetMenuInput(_StrictInput):
    restaurant_id: StrictStr
    eligible_only: StrictBool = False


class CartConstraintsInput(_StrictInput):
    diet: StrictStr | None = None
    veg: StrictBool | None = None
    exclude_allergens: list[StrictStr] | None = None
    max_total: StrictInt | None = None
    max_total_strict: StrictBool | None = None
    max_eta_minutes: StrictInt | None = None
    min_spice: StrictInt | None = Field(default=None, ge=0, le=5)
    max_spice: StrictInt | None = Field(default=None, ge=0, le=5)


class AddToCartInput(_StrictInput):
    dish_id: StrictStr
    quantity: StrictInt = Field(default=1, ge=1, le=99)
    action: Literal["add", "set", "remove", "swap"] = "add"
    replace_dish_id: StrictStr | None = None
    expected_version: StrictInt | None = None
    constraints: CartConstraintsInput | None = None


class ViewCartInput(_StrictInput):
    pass


class PreviewOrderInput(_StrictInput):
    pass


class PlaceOrderInput(_StrictInput):
    confirmation_id: StrictStr


class TrackOrderInput(_StrictInput):
    order_id: StrictStr


class CancelOrderInput(_StrictInput):
    order_id: StrictStr


# ── Tool result formatting ────────────────────────────────────────────────────

def _ok_result(data: dict[str, Any], summary_text: str) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=summary_text)],
        structuredContent=data,
        isError=False,
    )


def _err_result(err: CommerceError) -> CallToolResult:
    payload = err.to_dict()
    return CallToolResult(
        content=[TextContent(type="text", text=f"[{err.code}] {err.message}")],
        structuredContent=payload,
        isError=True,
    )


def _validation_err_result(exc: Exception) -> CallToolResult:
    payload = {"code": "INVALID_INPUT", "message": str(exc)}
    return CallToolResult(
        content=[TextContent(type="text", text=f"[INVALID_INPUT] {exc}")],
        structuredContent=payload,
        isError=True,
    )


def _build_transport_security(settings: Settings) -> TransportSecuritySettings:
    hosts: list[str] = []
    for h in settings.allowed_hosts:
        hosts.append(h)
        if ":" not in h:
            hosts.append(f"{h}:*")
    origins = list(settings.allowed_origins)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=False,  # enforced explicitly in our middleware for both local & hosted domains
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


class MCPAuthMiddleware:
    """ASGI middleware authenticating Bearer tokens & validating Host/Origin BEFORE dispatch."""

    def __init__(self, app: ASGIApp, db: Database, clock: Clock, settings: Settings) -> None:
        self.app = app
        self.db = db
        self.clock = clock
        self.settings = settings
        self._allowed_hosts = {h.lower() for h in settings.allowed_hosts}
        self._allowed_origins = {o.rstrip("/").lower() for o in settings.allowed_origins}

    def _host_allowed(self, host_header: str) -> bool:
        if "*" in self._allowed_hosts:
            return True
        if not host_header:
            return True
        host_only = host_header.split(":", 1)[0].strip().lower()
        # Handle IPv6 brackets if present
        if host_header.startswith("["):
            host_only = host_header.split("]", 1)[0].lstrip("[").lower()
        return host_only in self._allowed_hosts

    def _origin_allowed(self, origin_header: str) -> bool:
        if not origin_header or "*" in self._allowed_origins:
            return True
        clean = origin_header.rstrip("/").lower()
        return clean in self._allowed_origins

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not (path == "/mcp" or path.startswith("/mcp/")):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}

        # Validate trusted Host & Origin
        if not self._host_allowed(headers.get("host", "")):
            resp = JSONResponse({"code": "INVALID_HOST", "message": "Untrusted Host header."}, status_code=403)
            await resp(scope, receive, send)
            return

        origin = headers.get("origin", "")
        if origin and not self._origin_allowed(origin):
            resp = JSONResponse({"code": "INVALID_ORIGIN", "message": "Untrusted Origin header."}, status_code=403)
            await resp(scope, receive, send)
            return

        # Authenticate Authorization: Bearer <token>
        auth_header = headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            resp = JSONResponse(
                {"code": "UNAUTHORIZED", "message": "Missing Authorization: Bearer <token> header."},
                status_code=401,
                headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        raw_token = auth_header[7:].strip()
        if not raw_token:
            resp = JSONResponse(
                {"code": "UNAUTHORIZED", "message": "Empty bearer token."},
                status_code=401,
                headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"},
            )
            await resp(scope, receive, send)
            return

        digest = hash_token(raw_token)
        now = self.clock.now()
        with self.db.session() as sess:
            auth_sess = sess.get(AuthSession, digest)
            if (
                auth_sess is None
                or auth_sess.revoked_at is not None
                or (ensure_utc(auth_sess.expires_at) is not None and ensure_utc(auth_sess.expires_at) <= now)  # type: ignore[operator]
            ):
                resp = JSONResponse(
                    {"code": "UNAUTHORIZED", "message": "Invalid, expired, or revoked bearer token."},
                    status_code=401,
                    headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"},
                )
                await resp(scope, receive, send)
                return
            user_id = auth_sess.user_id

        token_ctx = _current_user_id.set(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_user_id.reset(token_ctx)


def build_mcp_server(db: Database, clock: Clock, settings: Settings) -> tuple[FastMCP, ASGIApp]:
    """Create the FastMCP v1 server, register all 8 tools verbatim, and return (mcp, asgi_app)."""
    mcp = FastMCP(
        name="Twiggy Genie",
        instructions=(
            "Simulated safe food ordering MCP server. Derive identity from bearer token. "
            "Always verify diet, allergens, availability, budget, and ETA on the server. "
            "preview_order never places an order. Orders above ₹2,000 require two confirmation stages. "
            "The server verifies tokens and stages, not human intent."
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=_build_transport_security(settings),
    )

    # 1. search_restaurants
    @mcp.tool(
        name="search_restaurants",
        description="Search open restaurants in the user's city. Filters every dish row against diet, allergens, budget, spice, and Haversine ETA before ranking by dish rating desc, ETA asc, price asc, ID asc.",
    )
    def search_restaurants_tool(
        query: str | None = None,
        cuisine: str | None = None,
        veg: bool | None = None,
        diet: str | None = None,
        min_rating: float | None = None,
        max_price: int | None = None,
        max_total: int | None = None,
        max_eta_minutes: int | None = None,
        min_spice: int | None = None,
        exclude_allergens: list[str] | None = None,
        quantity: int = 1,
        limit: int = 10,
        exclude_desserts: bool = False,
    ) -> dict[str, Any]:
        try:
            uid = _require_user()
            validated = SearchRestaurantsInput(
                query=query,
                cuisine=cuisine,
                veg=veg,
                diet=diet,
                min_rating=min_rating,
                max_price=max_price,
                max_total=max_total,
                max_eta_minutes=max_eta_minutes,
                min_spice=min_spice,
                exclude_allergens=exclude_allergens,
                quantity=quantity,
                limit=limit,
                exclude_desserts=exclude_desserts,
            )
            with db.session() as sess:
                return cat_svc.search_restaurants(
                    db,
                    sess,
                    user_id=uid,
                    query=validated.query,
                    cuisine=validated.cuisine,
                    veg=validated.veg,
                    diet=validated.diet,
                    min_rating=validated.min_rating,
                    max_price=validated.max_price,
                    max_total=validated.max_total,
                    max_eta_minutes=validated.max_eta_minutes,
                    min_spice=validated.min_spice,
                    exclude_allergens=validated.exclude_allergens,
                    quantity=validated.quantity,
                    limit=validated.limit,
                    exclude_desserts=validated.exclude_desserts,
                )
        except CommerceError as err:
            raise ValueError(f"{err.code}: {err.message}") from err

    # 2. get_menu
    @mcp.tool(
        name="get_menu",
        description="Get a restaurant's menu with per-dish ETA estimates, eligibility status, and rejection reasons. Excludes untrusted descriptions.",
    )
    def get_menu_tool(restaurant_id: str, eligible_only: bool = False) -> dict[str, Any]:
        try:
            uid = _require_user()
            validated = GetMenuInput(restaurant_id=restaurant_id, eligible_only=eligible_only)
            with db.session() as sess:
                return cat_svc.get_menu(
                    db, sess, user_id=uid, restaurant_id=validated.restaurant_id, eligible_only=validated.eligible_only
                )
        except CommerceError as err:
            raise ValueError(f"{err.code}: {err.message}") from err

    # 3. add_to_cart
    @mcp.tool(
        name="add_to_cart",
        description="Atomically edit the user's cart (add, set, remove, or swap). Validates diet, allergens, availability, single restaurant, quantity 1-99, budget, and ETA before committing.",
    )
    def add_to_cart_tool(
        dish_id: str,
        quantity: int = 1,
        action: Literal["add", "set", "remove", "swap"] = "add",
        replace_dish_id: str | None = None,
        expected_version: int | None = None,
        constraints: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            uid = _require_user()
            parsed_constraints = CartConstraintsInput.model_validate(constraints) if constraints is not None else None
            validated = AddToCartInput(
                dish_id=dish_id,
                quantity=quantity,
                action=action,
                replace_dish_id=replace_dish_id,
                expected_version=expected_version,
                constraints=parsed_constraints,
            )
            with db.session() as sess:
                return cart_svc.edit_cart(
                    db,
                    sess,
                    clock,
                    user_id=uid,
                    dish_id=validated.dish_id,
                    quantity=validated.quantity,
                    action=validated.action,
                    replace_dish_id=validated.replace_dish_id,
                    expected_version=validated.expected_version,
                    constraints=validated.constraints.model_dump(exclude_none=True) if validated.constraints else None,
                )
        except CommerceError as err:
            raise ValueError(json.dumps(err.to_dict())) from err

    # 4. view_cart
    @mcp.tool(
        name="view_cart",
        description="View the authenticated user's cart with version, items, integer INR totals, ETA estimate, effective limits, and blockers.",
    )
    def view_cart_tool() -> dict[str, Any]:
        try:
            uid = _require_user()
            with db.session() as sess:
                return cart_svc.view_cart(db, sess, user_id=uid)
        except CommerceError as err:
            raise ValueError(json.dumps(err.to_dict())) from err

    # 5. preview_order
    @mcp.tool(
        name="preview_order",
        description="Build an itemized order preview and return a 5-minute opaque confirmation_id. Never creates an order.",
    )
    def preview_order_tool() -> dict[str, Any]:
        try:
            uid = _require_user()
            with db.session() as sess:
                return checkout_svc.preview_order(db, sess, clock, settings, user_id=uid)
        except CommerceError as err:
            raise ValueError(json.dumps(err.to_dict())) from err

    # 6. place_order
    @mcp.tool(
        name="place_order",
        description="Consume a valid preview confirmation_id atomically. Orders over ₹2,000 return RECONFIRM_REQUIRED with a fresh stage-2 confirmation_id and create zero orders on the first confirmation.",
    )
    def place_order_tool(confirmation_id: str) -> dict[str, Any]:
        try:
            uid = _require_user()
            validated = PlaceOrderInput(confirmation_id=confirmation_id)
            with db.session() as sess:
                return checkout_svc.place_order(
                    db, sess, clock, settings, user_id=uid, confirmation_id=validated.confirmation_id
                )
        except CommerceError as err:
            raise ValueError(json.dumps(err.to_dict())) from err

    # 7. track_order
    @mcp.tool(
        name="track_order",
        description="Track an order owned by the authenticated user. Catches up accelerated demo time status (0/15/35/60/90s). Rejects unknown and foreign IDs identically.",
    )
    def track_order_tool(order_id: str) -> dict[str, Any]:
        try:
            uid = _require_user()
            validated = TrackOrderInput(order_id=order_id)
            with db.session() as sess:
                return orders_svc.track_order(db, sess, clock, settings, user_id=uid, order_id=validated.order_id)
        except CommerceError as err:
            raise ValueError(json.dumps(err.to_dict())) from err

    # 8. cancel_order
    @mcp.tool(
        name="cancel_order",
        description="Cancel an owned order only while PLACED or ACCEPTED after refreshing status. Returns TOO_LATE thereafter. Repeated cancellations are idempotent.",
    )
    def cancel_order_tool(order_id: str) -> dict[str, Any]:
        try:
            uid = _require_user()
            validated = CancelOrderInput(order_id=order_id)
            with db.session() as sess:
                return orders_svc.cancel_order(db, sess, clock, settings, user_id=uid, order_id=validated.order_id)
        except CommerceError as err:
            raise ValueError(json.dumps(err.to_dict())) from err

    # Build streamable HTTP ASGI app ONCE with path /mcp and wrap with Bearer auth + Host/Origin middleware
    raw_asgi = mcp.streamable_http_app()
    wrapped = MCPAuthMiddleware(raw_asgi, db, clock, settings)
    return mcp, wrapped
