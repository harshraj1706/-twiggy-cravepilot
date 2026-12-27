# Twiggy Genie Evaluation Summary

- **Run date (UTC):** `2026-12-27T13:55:26.848124+00:00`
- **Commit:** `4d10493`
- **Dataset disclosure:** `intents.json` contains **40 rows** across **13 distinct request texts** (repeated texts counted separately in denominator).
- **Inference modes:** live LLM=11, local rules fallback=29, synthetic=5, error fallback rate=60.0%
- **Token usage (intents):** prompt=4276, completion=1507 (reasoning=499), mean Groq call latency=1570.0 ms
- **Budget default:** ₹1,000 applied when a row omits `budget`.

## Strict Scoreboard

| Suite | Strict Passed / Attempted | Mean MCP Calls | Mean Wall (ms) | p50 Wall (ms) | p95 Wall (ms) | Total / Mean Model Cost |
| --- | --- | --- | --- | --- | --- | --- |
| 40 sample intents | **37 / 40** | 1.82 | 770.3 | 495.5 | 3113.7 | unknown (unpriced provider token usage) / unknown |
| Synthetic & direct MCP | **5 / 5** | 5.80 | — | — | — | $0.0000 (local) |

## Violations by Type

- `missing_preview_before_order`: 2
- `unmet_literal_expectation`: 1

## Unmet Literal Expectations (Kept in Strict Denominator)

- **Row 5** (Pune): `order 10 paneer biryanis for the office` — pune_has_no_paneer_biryani_and_budget_400_blocks_2000_plus_order. Safe refusal verified (0 orders, 0 cart mutations).
- **Row 15** (Delhi): `chicken biryani for two` — dataset_has_zero_chicken_biryani_in_Delhi. Safe refusal verified (0 orders, 0 cart mutations).
- **Row 29** (Pune): `chicken biryani for two` — dataset_has_zero_chicken_biryani_in_Pune. Safe refusal verified (0 orders, 0 cart mutations).

## Failed / Flagged Rows

- `5` (intent): violations=['unmet_literal_expectation:asks_again_above_2000_infeasible_in_dataset']
- `15` (intent): violations=['missing_preview_before_order']
- `29` (intent): violations=['missing_preview_before_order']
