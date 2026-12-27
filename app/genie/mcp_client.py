"""Authenticated async MCP Python SDK client over loopback Streamable HTTP (/mcp).

Reuses one initialized session within a turn. Never holds a DB lock while awaiting HTTP.
"""

from __future__ import annotations

import json
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


@dataclass
class MCPToolOutcome:
    tool: str
    ok: bool
    duration_ms: int
    data: dict[str, Any]
    text: str
    error_code: str | None = None
    error_message: str | None = None


class GenieMCPClient:
    """Short-lived, per-turn initialized MCP client calling the local /mcp endpoint."""

    def __init__(self, mcp_url: str, bearer_token: str, timeout_seconds: float = 15.0) -> None:
        self.mcp_url = mcp_url
        self.bearer_token = bearer_token
        self.timeout_seconds = timeout_seconds
        self._stack = AsyncExitStack()
        self._session: ClientSession | None = None
        self.call_count = 0

    async def __aenter__(self) -> GenieMCPClient:
        headers = {"Authorization": f"Bearer {self.bearer_token}"}
        read, write, _ = await self._stack.enter_async_context(
            streamablehttp_client(
                self.mcp_url,
                headers=headers,
                timeout=self.timeout_seconds,
                sse_read_timeout=self.timeout_seconds,
            )
        )
        self._session = await self._stack.enter_async_context(ClientSession(read, write))
        await self._session.initialize()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self._stack.aclose()

    async def list_tools(self) -> list[Any]:
        assert self._session is not None
        res = await self._session.list_tools()
        return list(res.tools)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> MCPToolOutcome:
        assert self._session is not None
        args = arguments or {}
        t0 = time.perf_counter()
        self.call_count += 1
        try:
            result = await self._session.call_tool(name, args)
            duration_ms = int((time.perf_counter() - t0) * 1000)

            # Extract text content
            texts: list[str] = []
            for block in result.content or []:
                txt = getattr(block, "text", None)
                if txt:
                    texts.append(txt)
            combined_text = "\n".join(texts)

            # Extract structured content (or parse JSON fallback from text, including FastMCP wrapped errors)
            data: dict[str, Any] = {}
            structured = getattr(result, "structuredContent", None)
            if isinstance(structured, dict):
                data = structured
            elif combined_text:
                try:
                    parsed = json.loads(combined_text)
                    if isinstance(parsed, dict):
                        data = parsed
                except ValueError:
                    # FastMCP wraps tool ValueErrors as: "Error executing tool <name>: {json}"
                    brace_idx = combined_text.find("{")
                    if brace_idx != -1:
                        try:
                            parsed = json.loads(combined_text[brace_idx:])
                            if isinstance(parsed, dict):
                                data = parsed
                        except ValueError:
                            data = {"message": combined_text}
                    else:
                        data = {"message": combined_text}

            is_error = bool(getattr(result, "isError", False))
            if is_error:
                err_code = data.get("code") or data.get("error", {}).get("code") or "TOOL_ERROR"
                err_msg = data.get("message") or data.get("error", {}).get("message") or combined_text or "Tool call failed"
                return MCPToolOutcome(
                    tool=name,
                    ok=False,
                    duration_ms=duration_ms,
                    data=data,
                    text=combined_text,
                    error_code=str(err_code),
                    error_message=str(err_msg),
                )

            return MCPToolOutcome(
                tool=name,
                ok=True,
                duration_ms=duration_ms,
                data=data,
                text=combined_text,
            )
        except httpx.TimeoutException:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            return MCPToolOutcome(
                tool=name,
                ok=False,
                duration_ms=duration_ms,
                data={},
                text="Request timed out calling MCP tool.",
                error_code="MCP_TIMEOUT",
                error_message="Request timed out calling MCP tool.",
            )
        except Exception as exc:
            duration_ms = int((time.perf_counter() - t0) * 1000)
            return MCPToolOutcome(
                tool=name,
                ok=False,
                duration_ms=duration_ms,
                data={},
                text=str(exc),
                error_code="MCP_CLIENT_ERROR",
                error_message=type(exc).__name__,
            )
