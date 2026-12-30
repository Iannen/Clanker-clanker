from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import dataclass
from typing import Any

from backend.tooling import agent_scope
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
        if self.ok:
            return _as_text(self.payload)
        return f"MCP tool call failed: {self.error}"


class MCPClient:
    def __init__(self, channel: Any = None, agent: Any = None, adapter: Any = None):
        self._channel = channel
        self._agent = agent
        self._adapter = adapter

    @property
    def channel(self) -> Any:
        return self._channel

    @property
    def agent(self) -> Any:
        return self._agent

    @property
    def adapter(self) -> Any:
        return self._adapter

    @property
    def available(self) -> bool:
        return self._channel is not None

    def call(self, name: str, arguments: dict | None = None) -> ToolResult:
        if not self.available:
            return ToolResult.failure("no MCP server handle is available")

        if tool_registry.lookup(name) is None:
            return ToolResult.failure(f"tool '{name}' is not declared in the registry")

        if not tool_registry.permits(self._agent, name):
            return ToolResult.failure(
                f"tool '{name}' is not permitted for this agent"
            )

        scope = agent_scope.scope_refusal(
            self._agent, self._adapter, name, arguments or {}
        )
        if scope is not None:
            return ToolResult.failure(scope)

        try:
            raw = self._channel.call_tool(name, arguments or {})
            if inspect.isawaitable(raw):
                raw = asyncio.run(raw)
        except Exception as ex:
            return ToolResult.failure(f"{type(ex).__name__}: {ex}")

        return ToolResult(ok=True, payload=_normalize(raw))


def _normalize(raw: Any) -> Any:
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