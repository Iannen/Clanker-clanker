"""The MCP tool channel: declarations on one side, execution on the other."""

from backend.tooling.mcp_client import MCPClient, ToolResult
from backend.tooling import tool_registry

__all__ = ["MCPClient", "ToolResult", "tool_registry"]