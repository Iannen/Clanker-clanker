"""The client side of the MCP tool channel.

``call`` is the only entry point the proxy uses, and it never lets a failure
escape: a failed call is a value the proxy turns into a tool-role message, so
the model can read the reason and decide what to do. An exception reaching the
HTTP layer would instead drop the connection mid-turn, which is the one
outcome this module exists to prevent.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass
from typing import Any

from backend.tooling import tool_registry


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    payload: Any = None
    error: str = ""

    @classmethod
    def failure(cls, message: str) -> "ToolResult":
        return cls(ok=False, error=message)

    def as_tool_content(self) -> str:
        """The text of the tool-role message carrying this outcome."""
        if self.ok:
            return _as_text(self.payload)
        return f"MCP tool call failed: {self.error}"


class MCPClient:
    """Resolves a tool call through an MCP server handle.

    ``channel`` is any object exposing ``call_tool(name, arguments)``. It may
    be synchronous or return an awaitable; both are accepted because the
    transport the handle was built on decides that, not the proxy.
    """

    def __init__(self, channel: Any = None):
        self._channel = channel

    @property
    def channel(self) -> Any:
        return self._channel

    @property
    def available(self) -> bool:
        """Whether a call could be dispatched at all.

        The injection side gates on this: with no channel the outbound body is
        sent unmodified rather than advertising a tool that cannot be run.
        """
        return self._channel is not None

    def call(self, name: str, arguments: dict | None = None) -> ToolResult:
        if not self.available:
            return ToolResult.failure("no MCP server handle is available")

        if tool_registry.lookup(name) is None:
            return ToolResult.failure(f"tool '{name}' is not declared in the registry")

        try:
            raw = self._channel.call_tool(name, arguments or {})
            if inspect.isawaitable(raw):
                raw = asyncio.run(raw)
        except Exception as ex:  # a dispatch failure is data, not a dropped turn
            return ToolResult.failure(f"{type(ex).__name__}: {ex}")

        return ToolResult(ok=True, payload=_normalize(raw))


def _normalize(raw: Any) -> Any:
    """Reduce an MCP result envelope to its text, leaving plain values alone."""
    content = getattr(raw, "content", None)
    if content is None and isinstance(raw, dict):
        content = raw.get("content")

    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type", "text") == "text"
        ]
        if parts:
            return "".join(parts)

    return raw


def _as_text(payload: Any) -> str:
    if isinstance(payload, str):
        return payload
    try:
        return json.dumps(payload)
    except (TypeError, ValueError):
        return str(payload)