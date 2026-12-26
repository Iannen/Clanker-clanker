"""Tool declarations, in one place.

Pure data. Nothing here imports python-mcp, so the registry stays importable
where the library is absent — the normal state for a bare checkout or a test
run. The injection side (what the model is told it may call) and the execution
side (what the proxy dispatches) both read from this module and nowhere else,
so a tool cannot be declared to the model in one shape and dispatched in
another.

The declarations are hand-written. ``build_server`` in ``mcp_hello`` registers
via ``server.tool()``, which derives the wire schema from the function
signature instead. For ``hello_world`` the two cannot disagree, but for a tool
taking named string arguments they can, so the pair is kept in agreement by
the tests in ``content/test/tooling/mcp_hello_tests.py``.
"""

from __future__ import annotations

from typing import Any

HELLO_WORLD = "hello_world"
SHOW = "show"

# name -> declaration. `parameters` is a JSON Schema object; both tools refuse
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
    SHOW: {
        "name": SHOW,
        "description": (
            "Reads one file and returns its contents. `path` is "
            "project-relative and attaches to `repo_name`, so it is resolved "
            "against that repository's directory and nothing else. `repo_name` "
            "must be one of the projects named in the repository section of "
            "the render; any other value is refused by name. Exactly one path "
            "per call. A path escaping the repository is refused rather than "
            "resolved, and a missing or unreadable file is reported as a "
            "stated failure rather than raised."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "repo_name": {
                    "type": "string",
                    "description": (
                        "The repository the path attaches to. Must be one of "
                        "the projects the render named."
                    ),
                },
                "path": {
                    "type": "string",
                    "description": (
                        "Project-relative path of the file to read. Resolved "
                        "against repo_name; must not be absolute and must not "
                        "contain '..'."
                    ),
                },
            },
            "required": ["repo_name", "path"],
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