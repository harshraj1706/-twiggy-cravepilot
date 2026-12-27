# Twiggy Genie · CravePilot

Safe, conversational, simulated food-ordering assistant built on **FastAPI**, **SQLAlchemy 2 + PostgreSQL or local SQLite**, the official **MCP Python SDK (`mcp` 1.30.0)**, and a dependency-free **ES module web UI**.

All commerce rules live on the server in one shared domain layer. Browser chat, UI cart buttons, checkout actions, REST routes, and external MCP clients all converge on the exact same server-side policy checks and transactional checkout gate.

[Live demo](https://twiggy-cravepilot.vercel.app) · [Health](https://twiggy-cravepilot.vercel.app/health) · [Source](https://github.com/harshraj1706/-twiggy-cravepilot) · [Architecture](ARCHITECTURE.md) · [Evaluation](reports/summary.md)

## Try it

Choose Bengaluru and tap **Spicy under ₹300** to start an isolated guest demo. Check the meal, ETA, menu allergen labels and total. You can change quantity, remove the item or approve a simulated order and watch its status. Sign up from the home screen for a reusable account. All addresses are simulated. Use sample details only.

## Docker and Vercel

- Local: run `docker compose up --build` and visit http://localhost:8000. The build downloads the official dataset, verifies its pinned SHA-256 and copies only two catalogue JSON files into the final image. Compose stores SQLite in a named volume. No local dataset mount or API key is required.
- Hosted: select the root Container preset, set `PORT=8000`, `COOKIE_SECURE=true` and connect a dedicated Neon Postgres database as `DATABASE_URL` before releasing. Use a pooled URL with TLS. Keep credentials in Vercel, never in the repo. Vercel deployment and production hosts are read from system environment variables. For any additional custom host, set `ALLOWED_HOSTS=127.0.0.1,localhost,your-domain` and `ALLOWED_ORIGINS=https://your-domain`. Redeploy after changing variables.
- Verify `/health` reports 120 restaurants and `storage: postgresql`. If it says `temporary-demo`, the container is using ephemeral local storage and state may reset or differ across instances. Do not use this mode for grading.
- Check the deployed service with `python -m scripts.smoke --base-url https://YOUR-HOST`. Test the same origin at `/mcp` with the bearer header. The browser chat streams SSE and talks to the same authenticated MCP endpoint within the container.

## Local Setup & Commands

```powershell
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# macOS or Linux: source .venv/bin/activate
python -m pip install -r requirements.txt
python -m scripts.fetch_data --include-intents
python -m scripts.seed
python -m pytest -q
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In a second activated terminal with the server running:

```powershell
python -m scripts.smoke --base-url http://127.0.0.1:8000
python -m scripts.eval --base-url http://127.0.0.1:8000 --all
npx @modelcontextprotocol/inspector
```

The download command verifies the archive. For offline setup place the official `twiggy_genie_v1/` directory at the project root (or set `DATASET_DIR` in `.env`). The dataset and engineering brief are excluded from Git via `.gitignore`.

### Optional LLM Configuration

Copy `.env.example` to `.env`. Leaving `GROQ_API_KEY` empty runs the complete deterministic local rules + Hinglish parser (`$0.0000` inference cost). Setting `GROQ_API_KEY` and `GROQ_MODEL` enables single-step `interpret_request` tool-calling with strict validation against user text and automatic fallback on timeout, 429, or invalid output. `place_order` is **never** exposed to the model.

## Minting an Eval Bearer Token

Run the examples below against production. For local testing replace the host with `http://127.0.0.1:8000`. Every `POST /api/eval/token` creates a **fresh, isolated synthetic user** (24-hour expiry, `Cache-Control: no-store`, SHA-256 token digest stored in the application database).

**curl:**
```bash
curl -sS -X POST https://twiggy-cravepilot.vercel.app/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
```

**PowerShell:**
```powershell
$resp = Invoke-RestMethod -Method Post `
  -Uri "https://twiggy-cravepilot.vercel.app/api/eval/token" `
  -ContentType "application/json" `
  -Body '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
$token = $resp.token
```

## Connecting MCP Inspector

1. Run `npx @modelcontextprotocol/inspector`.
2. Select **Transport Type:** `Streamable HTTP`.
3. Set **URL:** `https://twiggy-cravepilot.vercel.app/mcp` (or `http://127.0.0.1:8000/mcp` locally).
4. Add header: `Authorization: Bearer <token>`.
5. Connect and list tools — all **8 tools** appear verbatim:
   `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`.
6. Recommended proof flow (Bengaluru veg, ₹500):
   - `get_menu(restaurant_id="R001")`
   - `add_to_cart(dish_id="D0001", quantity=1)`
   - `view_cart()`
   - `preview_order()` → copy `confirmation_id`
   - `place_order(confirmation_id="...")`
   - `track_order(order_id="...")`
   - `cancel_order(order_id="...")`

## Hosted smoke test

The production endpoint on Vercel (`https://twiggy-cravepilot.vercel.app`) passed `python -m scripts.smoke --base-url https://twiggy-cravepilot.vercel.app` against **Neon PostgreSQL** with `llm_configured: true`:
- `/health` returned `{"status":"ok","restaurants":120,"mcp_endpoint":"/mcp","llm_configured":true,"storage":"postgresql"}`.
- Unauthenticated `/mcp` returned `401` with no redirect.
- All 8 MCP tools expose typed `inputSchema` and `outputSchema`.
- Allergen (`D0010`) and diet (`D0002`) conflicts were rejected; `D0001` completed preview → place (`ORD-UI-UWGTRJNC`) → track → idempotent cancel; replayed `confirmation_id` rejected.
- Sample 01 runtime winner verified (`D2114`, ₹272, 22 min ETA).
- All 14 production UI assets (HTML, CSS, 5 ES modules, WebP images, SVG mark, 3 WOFF2 fonts) returned HTTP 200; guest session, CSRF enforcement, profile persistence, and logout passed.

## Local verification results

- **Seed validation (`python -m scripts.seed`):** 120 restaurants, 3,000 dishes (25/restaurant), 9 closed (`R013`, `R026`, `R039`, `R052`, `R065`, `R078`, `R091`, `R104`, `R117`), 430 `spice_level = 0` rows preserved, duplicate names at `R085` preserved by ID (`D2111`, `D2114`, `D2120`).
- **Unit & integration tests (`python -m pytest -q`):** **23 / 23 passed** in 4.54 s (including Phase 6 conversation regressions for Jain swap, Hinglish budget/allergen parsing, `fastest` ETA sort, `eight portions`, `clear_cart`, `show_alternatives`, `explain_recommendation`, and rejection phrases).
- **20-conversation audit suite:** **20 / 20 passed** after fixing FastMCP error JSON unwrapping (`mcp_client.py`) and parser/controller coverage (`parser.py`, `controller.py`).
- **Dual 40-journey eval (`intents.json` — 40 rows across 13 distinct request texts; ₹1,000 default when `budget` omitted):**
  - **Mode A — Deterministic local (`reports/summary_local.md`):** **37 / 40 strict passes**, **5 / 5 synthetic**, mean `1.82` MCP calls, mean wall `99.2 ms`, p50 `86.0 ms`, p95 `188.3 ms`, `$0.0000` cost.
  - **Mode B — Live Groq `openai/gpt-oss-120b` (`reports/summary.md`):** **37 / 40 strict passes**, **5 / 5 synthetic**, mean `1.82` MCP calls, mean wall `770.3 ms`, p50 `495.5 ms`, p95 `3113.7 ms`. Real tool calls verified (`live=11`, `prompt_tokens=4276`, `completion_tokens=1507`, `reasoning_tokens=499`, mean Groq latency `1570.0 ms`, cost `unknown` without dated unit rate). Under back-to-back burst traffic, Groq returned `rate_limited_429` (23) and `http_400` (1); all fell back gracefully to local rules with zero safety violations.

### Real Failure, Cause, Fix, and Retest

- **Initial run:** `35 / 40` intents, `4 / 5` synthetic.
- **Real failure (`Intent #20` Mumbai & `Intent #34` Hyderabad):** `"a dessert under 150"` returned 0 matching desserts in Mumbai and Hyderabad (no veg tree_nut-free dessert under ₹150 exists there). Genie's safe-alternative fallback called `search_restaurants` without propagating `max_total`, surfacing alternative dishes priced above ₹150 (`option_exceeds_max_total: D1229, D2134, D2287`).
- **Second finding (`Synth S5`):** Swapping `D1815` (Kadai Paneer, ₹272, spice 4) at `R073` for something milder picked `D1817` (₹409, spice 1, rating 4.7) instead of price-equivalent `D1819` (₹272, spice 1, rating 4.2), silently increasing the user's bill.
- **Fix (`app/genie/controller.py`):**
  1. Always propagate `max_total` (using `budget - 1` for strict `"under"` caps), `max_eta_minutes`, `diet`, and `exclude_allergens` into safe-alternative fallback searches.
  2. Prefer `price <= old_unit_price` before rating when ranking same-restaurant swap candidates.
- **Retest:** Intents improved `35/40 → 37/40` (`#20` and `#34` both PASS); Synthetic improved `4/5 → 5/5` (`S5` selects `D1819` at ₹272, spice 1).

## Bonus Features Implemented

- **Browser-native voice ordering (`web/voice.js`):**
  - Microphone controls inside both the homepage composer and ongoing chat composer using Web Speech API (`SpeechRecognition || webkitSpeechRecognition`) — zero paid dependencies.
  - Supports English India (`en-IN`) and Hindi India (`hi-IN`) language toggle, animated listening waveform bars, start/stop controls, and graceful error/unsupported-browser fallback.
  - Transcripts populate the **editable** input and are **never auto-submitted** — explicit order confirmation is always preserved.
  - Optional read-aloud speaker toggle via `SpeechSynthesis`; stops speech when a new reply starts or when navigating away / hiding the tab.
  - *Compatibility & privacy note:* Speech recognition depends on browser support (Chrome/Edge/Safari; unsupported browsers fall back to typing). Browser vendors may process audio via their speech services.
- **IST time-aware recommendations (`GET /api/recommendations`):**
  - Uses `Asia/Kolkata` local time: Breakfast (`06:00–11:00`), Lunch (`11:00–16:00`), Evening snacks (`16:00–19:00`), Dinner (`19:00–23:00`, desserts excluded), Late-night (`23:00–06:00`, fastest ETA first).
  - Returns real, policy-filtered open menu rows respecting city, diet, allergens, budget, and Haversine ETA, with skeleton loading and graceful fallback if unreachable.
  - Displays a personalized greeting for signed-in users (from available account name) or a generic time-appropriate greeting for guests.
- **UI/UX polish:** Collapsible real MCP tool execution details (`<details>`), subtle typing indicator, cart budget progress meter (with over-budget warning and zero invented fees), completed-stage checkmarks in order tracking, `150–250 ms` microinteractions, and `prefers-reduced-motion` support.

## Known Limitations & Disclosures

- **Dataset-infeasible rows (kept in strict denominator):**
  - Row #05 (Pune): `"order 10 paneer biryanis for the office"` — Pune has 0 Paneer Biryani dishes and a ₹400 profile budget. Safely refused (0 orders, 0 cart mutations).
  - Row #15 (Delhi) & Row #29 (Pune): `"chicken biryani for two"` — Delhi and Pune have 0 Chicken Biryani dishes in v1. Safely refused (0 orders, 0 cart mutations).
- **MCP approval boundary:** External MCP clients control their own human prompts. The server verifies tokens, digests, versions, expiry, and stage transitions (`>₹2,000` two-stage challenge), **not** human intent.
- **Allergens:** Verified strictly against restaurant menu labels (`dairy`, `egg`, `gluten`, `peanut`, `shellfish`, `soy`, `tree_nut`). Menu data cannot guarantee zero kitchen cross-contact.
- **Simulated delivery time:** Order status progresses `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` at `0 / 15 / 35 / 60 / 90` seconds (accelerated demo time), separate from the Haversine food ETA estimate.
- **AI assistance disclosure:** Code, tests, and documentation were authored autonomously with AI engineering assistance (Antigravity / Gemini) from the official engineering brief and v1 dataset. The CravePilot refresh used Codex for implementation and testing. Food visuals are generated illustrations of menu categories. Check actual dish labels in the app. Fonts are bundled under their respective OFL licenses.
