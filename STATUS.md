# Twiggy Genie Status Log

- **Started:** 2026-12-27 17:41 IST (4-hour deadline: 21:41 IST)
- **Elapsed:** ~56 min (well ahead of schedule!)
- **Phase:** Release verification & documentation complete; awaiting browser verification message

## Verified Results
- `python -m scripts.seed`: **PASS** (120 restaurants, 3,000 dishes, 9 closed, 430 `spice_level = 0`)
- `python -m pytest -q`: **20 / 20 passed** in 5.96 s
- `python -m scripts.smoke --base-url http://127.0.0.1:8000`: **PASS** (all 8 tools, 401 unauth `/mcp`, `R001/D0001` full order & idempotent cancel, Sample 01 winner `D2114`)
- `python -m scripts.eval --base-url http://127.0.0.1:8000 --all`: **37 / 40 strict intents** (100% of dataset-feasible rows; rows #05, #15, #29 are genuine dataset infeasibilities kept in strict denominator) + **5 / 5 synthetic checks**

## Real Bug Found & Fixed During Eval
- Run 1: 35/40 intents, 4/5 synthetic (`Intent #20` & `#34` leaked over-budget alternatives; `Synth S5` picked ₹409 `D1817` instead of ₹272 `D1819`).
- Fix: propagated `max_total`, `max_eta_minutes`, `diet`, `exclude_allergens` into alternative fallback search and preferred `price <= old_unit_price` on same-restaurant swaps in `app/genie/controller.py`.
- Run 2: **37/40 intents**, **5/5 synthetic**.

## Working Commands
```powershell
.\.venv\Scripts\python.exe -m scripts.seed
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
.\.venv\Scripts\python.exe -m scripts.smoke --base-url http://127.0.0.1:8000
.\.venv\Scripts\python.exe -m scripts.eval --base-url http://127.0.0.1:8000 --all
```

## Remaining Blockers / Operator Steps
- `.env]` (trailing bracket) contains `GROQ_API_KEY` and `GROQ_MODEL`; left untouched per rules. Rename to `.env` if you want to enable optional live Groq `interpret_request` calls.
- Public GitHub repo creation/push and public HTTPS hosting deployment require operator credentials/authorization.
