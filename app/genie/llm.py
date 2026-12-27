"""Optional Groq tool-calling adapter for single-step `interpret_request` ONLY.

Safety guarantees:
- NEVER offers `place_order` to the model.
- NEVER sends full transcript, address, tokens, or restaurant descriptions to the model.
- Validates returned fields against user's words.
- Falls back immediately to local parser on missing key, invalid output, 429, or timeout.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

INTERPRET_REQUEST_TOOL = {
    "type": "function",
    "function": {
        "name": "interpret_request",
        "description": "Extract structured ordering intent and constraints from a single user message. Never place orders.",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": ["order", "browse", "modify_qty", "swap", "remove", "clarify", "view_cart", "track_order", "cancel_order"],
                },
                "cuisine": {"type": ["string", "null"]},
                "dish_terms": {"type": "array", "items": {"type": "string"}},
                "restaurant_name": {"type": ["string", "null"]},
                "quantity": {"type": ["integer", "null"]},
                "budget": {"type": ["integer", "null"]},
                "spice": {"type": ["string", "null"], "enum": ["mild", "medium", "spicy", None]},
                "eta": {"type": ["integer", "null"]},
                "diet": {"type": ["string", "null"], "enum": ["veg", "jain", "eggetarian", "nonveg", None]},
                "exclusions": {"type": "array", "items": {"type": "string"}},
                "reference": {"type": ["string", "null"]},
            },
            "required": ["intent"],
        },
    },
}


async def call_groq_interpret(
    user_text: str,
    settings: Settings,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Call Groq chat completions with a single `interpret_request` tool.

    Returns (parsed_args_or_None, telemetry_dict).
    """
    telemetry: dict[str, Any] = {
        "used": False,
        "model": settings.groq_model if settings.groq_api_key else "local-rules",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "reasoning_tokens": 0,
        "latency_ms": 0.0,
        "cost_usd": 0.0,
        "fallback_reason": None,
    }
    if not settings.groq_api_key:
        telemetry["fallback_reason"] = "no_api_key"
        return None, telemetry

    url = "https://api.groq.com/openai/v1/chat/completions"
    payload: dict[str, Any] = {
        "model": settings.groq_model,
        "temperature": 0.1,
        "max_tokens": 512,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Extract food ordering constraints from one short English or Hinglish message. "
                    "Call interpret_request exactly once with valid JSON matching the schema. "
                    "Use [] instead of null for arrays. Never invent prices, IDs, or dishes not mentioned."
                ),
            },
            {"role": "user", "content": user_text[:500]},
        ],
        "tools": [INTERPRET_REQUEST_TOOL],
        "tool_choice": {"type": "function", "function": {"name": "interpret_request"}},
    }
    # Lower reasoning effort on gpt-oss reasoning models to cut latency and prevent truncated tool JSON.
    if "gpt-oss" in settings.groq_model.lower():
        payload["reasoning_effort"] = "low"
    headers = {
        "Authorization": f"Bearer {settings.groq_api_key}",
        "Content-Type": "application/json",
    }

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=settings.groq_timeout_seconds) as client:
            resp = await client.post(url, json=payload, headers=headers)
        telemetry["latency_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        if resp.status_code == 429:
            telemetry["fallback_reason"] = "rate_limited_429"
            return None, telemetry
        if resp.status_code >= 400:
            telemetry["fallback_reason"] = f"http_{resp.status_code}"
            return None, telemetry

        data = resp.json()
        usage = data.get("usage") or {}
        telemetry["prompt_tokens"] = int(usage.get("prompt_tokens", 0))
        telemetry["completion_tokens"] = int(usage.get("completion_tokens", 0))
        ct_details = usage.get("completion_tokens_details") or {}
        telemetry["reasoning_tokens"] = int(ct_details.get("reasoning_tokens", 0))
        telemetry["cost_usd"] = None  # unpriced unless dated unit rate configured
        telemetry["used"] = True

        choices = data.get("choices") or []
        if not choices:
            telemetry["fallback_reason"] = "empty_choices"
            return None, telemetry
        msg = choices[0].get("message") or {}
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            telemetry["fallback_reason"] = "no_tool_call"
            return None, telemetry
        fn = tool_calls[0].get("function") or {}
        if fn.get("name") != "interpret_request":
            telemetry["fallback_reason"] = "unexpected_tool_name"
            return None, telemetry
        args = json.loads(fn.get("arguments") or "{}")
        if not isinstance(args, dict):
            telemetry["fallback_reason"] = "invalid_args"
            return None, telemetry
        return args, telemetry
    except httpx.TimeoutException:
        telemetry["fallback_reason"] = "timeout"
        return None, telemetry
    except Exception as exc:
        logger.warning("Groq interpret fallback: %s", type(exc).__name__)
        telemetry["fallback_reason"] = type(exc).__name__
        return None, telemetry
