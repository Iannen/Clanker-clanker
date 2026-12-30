"""The MCP tool channel: declarations on one side, execution on the other."""

from backend.tooling.mcp_client import MCPClient, ToolResult
from backend.tooling import agent_scope
from backend.tooling import document_resolution
from backend.tooling import file_resolution
from backend.tooling import request_context
from backend.tooling import tool_registry

__all__ = [
    "MCPClient",
    "ToolResult",
    "agent_scope",
    "document_resolution",
    "file_resolution",
    "request_context",
    "tool_registry",
]