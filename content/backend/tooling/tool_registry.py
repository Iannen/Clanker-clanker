"""Tool declarations, in one place.

Pure data. Nothing here imports python-mcp, so the registry stays importable
where the library is absent — the normal state for a bare checkout or a test
run. The injection side (what the model is told it may call) and the execution
side (what the proxy dispatches) both read from this module and nowhere else,
so a tool cannot be declared to the model in one shape and dispatched in
another.
"""

from __future__ import annotations

from typing import Any

HELLO_WORLD = "hello_world"

# name -> declaration. `parameters` is a JSON Schema object; hello_world takes
# no arguments, so the schema is an empty property set that also refuses
# unknown keys.
TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    HELLO_WORLD: {
        "name": HELLO_WORLD,
        "description": (
            "Returns a fixed acknowledgement: status \"ok\", the message "
            "\"hello world\", and the current local time as an ISO-8601 "
            "string. Takes no arguments."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
}


def tool_definitions() -> list[dict[str, Any]]:
    """The declaration list in the shape a completions request expects."""
    return [
        {
            "type": "function",
            "function": {
                "name": schema["name"],
                "description": schema["description"],
                "parameters": schema["parameters"],
            },
        }
        for schema in TOOL_SCHEMAS.values()
    ]


def lookup(name: str) -> dict[str, Any] | None:
    """The stored declaration for ``name``, or None if it is not declared."""
    return TOOL_SCHEMAS.get(name)


def is_empty() -> bool:
    return not TOOL_SCHEMAS