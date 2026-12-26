"""The render context of the request currently being served.

A tool's behaviour can be defined by config the render was assembled from — a
domain and a prompt — and that config arrives on the completions body, not in
the tool arguments the model supplies. The channel therefore publishes the
resolved request config around the delegation, and a tool reads it back here.

A ``contextvar`` rather than module state: ``ThreadingHTTPServer`` gives each
request its own handler thread, and a tool call can nest inside another call's
delegation, so one value per execution context is the only shape that cannot
let two concurrent turns see each other's config.

``current()`` returns None when nothing is bound and never raises. Not
binding is an ordinary state — a call arriving over the streamable-http
endpoint carries no request config — and a tool must be able to state that
rather than have the lookup fail underneath it.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

_RENDER_CONTEXT: ContextVar[dict | None] = ContextVar(
    "clanker_render_context", default=None
)


def publish(context: dict | None) -> Any:
    """Bind ``context`` for the current execution context, returning the token.

    The token is what ``reset`` needs. Binding None is allowed and is how a
    caller that has nothing to bind states that rather than skipping the pair.
    """
    return _RENDER_CONTEXT.set(context)


def reset(token: Any) -> None:
    """Restore whatever was bound before ``publish``. A no-op with no token."""
    if token is None:
        return
    _RENDER_CONTEXT.reset(token)


def current() -> dict | None:
    """The bound context, or None when nothing is bound.

    Never raises: an unbound lookup is a state a caller reports on, not a
    failure to be propagated.
    """
    return _RENDER_CONTEXT.get()