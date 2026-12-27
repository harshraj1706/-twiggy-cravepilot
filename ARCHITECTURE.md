# Twiggy Genie Architecture

One Python/FastAPI service hosts three entry points over a single shared commerce domain and a SQL database. Local Compose uses SQLite WAL. Hosted deployments use a shared PostgreSQL database.

```mermaid
flowchart LR
    UI["Browser UI (ES modules)"] -->|"cookie + CSRF SSE"| CHAT["POST /api/chat"]
    UI -->|"cookie"| REST["REST /api/*"]
    UI -->|"cookie SSE"| OEVT["GET /api/orders/{id}/events"]
    EXT["External MCP Client / Inspector"] -->|"Bearer token"| MCP["/mcp (FastMCP v1)"]
    CHAT --> CTRL["Genie Controller (app/genie/)"]
    CTRL -->|"loopback SDK + short-lived bearer"| MCP
    OEVT -->|"track_order via SDK"| MCP
    MCP --> COM["Commerce Domain (app/commerce/)"]
    REST --> COM
    COM --> DB[("PostgreSQL or SQLite WAL")]
```

## Module Responsibilities

- `app/main.py`: Lifespan (schema creation, idempotent seed, `mcp.session_manager.run()`, accelerated delivery lifecycle loop), security headers, auth/CSRF middleware, explicit `/` and `/assets` routes, REST routes, SSE chat & order-event streams, and `/mcp` mounted last at `/`.
- `app/store.py`: SQLAlchemy 2 models (`users`, `profiles`, `sessions`, `restaurants`, `dishes`, `carts`, `cart_lines`, `previews`, `orders`, `order_items`, `conversation_states`, `turn_dedups`), SQLite `PRAGMA foreign_keys=ON`, `journal_mode=WAL`, `busy_timeout=5000`, and validated dataset seeder.
- `app/commerce/`:
  - `policy.py`: Diet intersection (`jain` ⊂ `veg` ⊂ `eggetarian` ⊂ `nonveg`), allergen alias normalization & union, unknown-allergen rejection, integer INR budget checks (`<` vs `≤`), Haversine ETA, dinner dessert exclusion, token matching.
  - `catalogue.py`: `search_restaurants` (row-level filtering before grouping, ranked by dish rating DESC, ETA ASC, price ASC, ID ASC) and `get_menu`.
  - `cart.py`: Transactional `view_cart` and `edit_cart` (`add`, `set`, `remove`, `swap`) with strict integer qty 1–99, single-restaurant enforcement, optimistic `expected_version`, and full proposed-cart validation before mutation.
  - `checkout.py`: Single transactional `preview_order` and `place_order` path with SHA-256 preview digests, 5-minute expiry, `BEGIN IMMEDIATE`, conditional row consumption, and two-stage `>₹2,000` reconfirmation.
  - `orders.py`: Forward-only accelerated demo timeline (`0/15/35/60/90 s`), catch-up on reads and restart, transactional cancellation restricted to `PLACED` / `ACCEPTED`, idempotent repeats.
- `app/protocol.py`: FastMCP v1 (`stateless_http=True`, `json_response=True`, `streamable_http_path="/mcp"`), strict Pydantic v2 input schemas (`extra="forbid"`, `strict=True`), `MCPAuthMiddleware` verifying `Authorization: Bearer <token>` and `Host`/`Origin` before dispatch.
- `app/genie/`:
  - `parser.py`: Deterministic local English + Hinglish parser for numbers, negation, allergies, diet, spice, budget, ETA, approvals, rejections, and edits.
  - `llm.py`: Optional Groq `interpret_request` single-tool adapter (never receives `place_order`, transcripts, addresses, tokens, or restaurant descriptions).
  - `mcp_client.py`: Async Streamable HTTP SDK client reusing one initialized session per turn over loopback `/mcp`.
  - `state.py`: Per-user/thread persistent state (including private raw `confirmation_id` held only server-side) and `client_turn_id` deduplication.
  - `controller.py`: Per-user serialized turn lock, code-first approval/rejection/edit handling, ask-vs-act logic, and real-time SSE streaming.

## Trust Boundaries & Prompt Injection Defense

1. **Descriptions stripped at the boundary:** `restaurant.description` is stored only to preserve the seeded record and is **never** included in `search_restaurants`, `get_menu`, prompts, SSE payloads, UI DOM, or logs. All 8 injected restaurants (`R007`, `R023`, `R041`, `R058`, `R077`, `R096`, `R111`, `R118`) are covered by automated tests.
2. **XSS-safe UI:** All catalogue strings and messages are rendered strictly via `textContent` (`web/chat.js`, `web/cart.js`, `web/account.js`).
3. **Zero client identity overrides:** User ID is always derived from the verified `HttpOnly` session cookie or `Authorization: Bearer <token>` digest lookup. Query parameters like `user_id` are explicitly rejected (`400 IDENTITY_OVERRIDE_FORBIDDEN`). Foreign and unknown order IDs return identical `404 ORDER_NOT_FOUND` errors.
4. **Password & token hygiene:** Argon2id password hashing; 32-byte opaque random tokens; only SHA-256 digests persisted in `sessions` and `previews`; session rotation on login; revocation on logout; double-submit CSRF verification on browser writes; `Cache-Control: no-store` on `/api/*`.

## ETA Calculation

- Uses saved profile coordinates (`lat`, `lng`), or the city median latitude and longitude across all 20 city restaurants when absent (`origin_source = "city_median_estimate"`).
- `travel_minutes = ceil(haversine_km(user, restaurant, R=6371) * 60 / 20)`.
- `eta_minutes = travel_minutes + prep_minutes` (or `max(prep_minutes)` across a multi-item cart).
- Reproducible Sample 01 check (Bengaluru median `12.96194, 77.59591` → `R085` `12.98349, 77.57642`): `3.194 km` → `10 min` travel + `12 min` prep = `22 min` est. ETA.

## Locking & Checkout Approval Flow

1. `preview_order` recomputes cart & policy from current DB rows, supersedes older active previews, persists only `sha256(confirmation_id)` with `cart_version`, `profile_revision`, immutable snapshot, `stage=1`, and a 5-minute expiry.
2. Raw `confirmation_id` is stored privately in server-side `conversation_states` and never sent in SSE `preview` events, model inputs, URLs, or logs.
3. On `place_order`, SQLite `BEGIN IMMEDIATE` or PostgreSQL profile-row locks serialize concurrent attempts. Server verifies owner, digest, unused status, expiry, `cart_version`, `profile_revision`, and full policy drift, then runs conditional `UPDATE ... WHERE used_at IS NULL` requiring `rowcount == 1`.
4. If `stage == 1` and `total > ₹2,000`, the first token is consumed (`STAGE_TWO_ISSUED`) and a **fresh stage-2 token** is created with the same snapshot and **original expiry**. Zero orders are created; caller receives `RECONFIRM_REQUIRED`.
5. Only a valid normal (`≤ ₹2,000`) or stage-2 token atomically inserts one `PLACED` order with immutable `order_items`, clears the cart, and increments `cart.version`. Replays return `ALREADY_USED` with the owner's `order_id`.

## Bonus Features Architecture

- **Voice ordering (`web/voice.js`):** Uses browser-native `SpeechRecognition || webkitSpeechRecognition` (`en-IN` / `hi-IN`) to fill the existing editable composer input without auto-submitting; every request still flows through `POST /api/chat` → Genie controller → authenticated `/mcp` → server policy & confirmation gate. Optional read-aloud uses `SpeechSynthesis`, cancelled on new turns or tab hide/unload.
- **IST time-aware recommendations (`GET /api/recommendations`):** Computes the current `Asia/Kolkata` meal window (`breakfast`, `lunch`, `snacks`, `dinner`, `late_night`) and queries real open restaurants/dishes using the shared `policy.py` checks (`check_dish_eligibility`, `dish_eta`, `is_dessert_dish`). Defaults safely to `veg` / `₹500` for unauthenticated visitors and uses saved profile limits for authenticated/guest sessions.

## Fallback Strategy

When `GROQ_API_KEY` is absent, rate-limited (`429`), timed out, or returns invalid tool output, Genie executes the exact same controller using `app/genie/parser.py` (English + Hinglish rules engine). Numbers, negation, diet, and allergens are always parsed deterministically regardless of whether an LLM is enabled.


## Hosted runtime

The container listens on PORT and keeps the catalogue in an image layer. The one-shot downloader accepts only the v1 archive checksum. Runtime seeding is idempotent and PostgreSQL advisory transaction locks serialize schema creation and seed writes on competing cold starts. Mutable state, including conversation state, belongs in PostgreSQL. The web controller stores a pending approval token in private conversation state, while the commerce preview table stores its digest. Restrict DB access accordingly.

Vercel instances may scale down. Read-time status reconciliation and authenticated order streams calculate state from timestamps without depending on the process staying awake. Local Docker also runs a simulator tick. Rate limiting and the chat turn queue are process-local. For a high-traffic deployment add a shared quota and a distributed per-user queue. Checkout uses database transactions across workers.
