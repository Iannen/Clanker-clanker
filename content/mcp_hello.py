"""The hello_world MCP server.

Proves the channel only: one tool, no arguments, one nondeterministic field
(the timestamp). Anything asserting on a response checks ``status`` and
``message`` strictly and treats the timestamp as present-and-parseable rather
than comparing its value.

Three surfaces, all built from the same ``hello_world`` implementation:

- streamable-http, started by ``clank-server.py`` for external MCP clients and
  selectable here with ``--http``;
- an in-process channel (``InProcessChannel``), which is what the proxy uses to
  execute a call. It dispatches through ``build_dispatch`` and so needs no HTTP
  round trip and no running server;
- stdio, the default here, so ``python mcp_hello.py`` is a manual check: a
  client writes JSON-RPC ``tools/list`` and ``tools/call`` to stdin and reads
  the replies on stdout.

python-mcp is imported inside ``build_server`` and nowhere at module scope, so
this module stays importable when the library is absent — the dispatch table
and the in-process channel cost nothing.

The two halves are built separately for that reason. ``start_streamable_http``
needs the library and a bindable port; ``build_channel_handle`` needs neither,
and is what the caller falls back to when the endpoint cannot start. A missing
library therefore costs the MCP endpoint, not the proxy's ability to run the
tool.
"""

from __future__ import annotations

import argparse
import threading
import time
from datetime import datetime
from typing import Any, Callable

from backend.tooling.tool_registry import HELLO_WORLD

SERVER_NAME = "clanker-hello"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_HTTP_PATH = "/mcp"
_STARTUP_GRACE_SECONDS = 5.0
_STOP_GRACE_SECONDS = 5.0

# The url of a handle that carries a channel and no transport. None is the
# single signal that no endpoint exists: there is no "endpoint unknown" state
# to distinguish it from, so callers test ``has_endpoint`` rather than guessing.
NO_ENDPOINT = None


def hello_world() -> dict[str, Any]:
    """The tool itself. Fixed output plus one ISO-8601 timestamp."""
    return {
        "status": "ok",
        "message": "hello world",
        "timestamp": datetime.now().astimezone().isoformat(),
    }


def build_dispatch() -> dict[str, Callable[[], Any]]:
    """The call table the in-process channel dispatches through.

    Deliberately independent of python-mcp: a missing library costs the HTTP
    transport, not the ability to run the tool.
    """
    return {HELLO_WORLD: hello_world}


def python_mcp_available() -> bool:
    """Whether the server library is importable.

    Probes the module ``build_server`` imports, not some other one that happens
    to sit nearby. ``mcp.server.fastmcp`` is the v1 path and in 2.x is a stub
    whose body raises on import, so probing it would report the library absent
    for a reason unrelated to availability.
    """
    try:
        import mcp.server.mcpserver  # noqa: F401
    except ImportError:
        return False
    return True


def build_server():
    """The MCP server, registered but not started.

    The caller owns the lifecycle: ``clank-server.py`` starts it during
    ``main()`` and stops it in ``ClankServer.run()``'s finally block.

    Returns None-ness is not a signal here — this raises when the library is
    absent, which the caller treats as losing the endpoint only.
    """
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(SERVER_NAME)
    server.tool()(hello_world)
    return server


class ServerHandle:
    """A tool channel, optionally a running streamable-http server.

    ``server``, ``uvicorn_server`` and ``thread`` may all be None: a handle can
    carry the in-process channel alone. ``running`` and ``stop`` guard against
    that, so the caller's teardown is the same call on either shape.
    """

    def __init__(
        self,
        server,
        uvicorn_server,
        thread,
        url: str | None = NO_ENDPOINT,
        channel=None,
    ):
        self.server = server
        self.uvicorn_server = uvicorn_server
        self.thread = thread
        self.url = url
        self._channel = channel if channel is not None else InProcessChannel()

    @classmethod
    def channel_only(cls) -> "ServerHandle":
        """A handle with a channel and no server, no transport, no thread.

        This is the degraded shape: no MCP endpoint exists, so external clients
        and ``--http`` are unavailable, while the proxy can still execute the
        tool in-process. Nothing here imports python-mcp.
        """
        return cls(server=None, uvicorn_server=None, thread=None)

    @property
    def channel(self):
        """The in-process dispatch surface the proxy executes through.

        Executing in-process rather than over the server's own HTTP endpoint
        keeps a tool round from depending on the server's port still being
        reachable mid-turn.
        """
        return self._channel

    @property
    def has_endpoint(self) -> bool:
        """Whether this handle exposes an MCP endpoint.

        False for a channel-only handle. Callers must not log a URL, or claim
        an endpoint is listening, when this is false.
        """
        return self.url is not None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def stop(self) -> None:
        """Ask the server to exit and wait for the thread, best effort.

        A no-op on a channel-only handle: there is nothing to ask and nothing
        to wait for.
        """
        if self.uvicorn_server is not None:
            self.uvicorn_server.should_exit = True
        if self.thread is not None:
            self.thread.join(timeout=_STOP_GRACE_SECONDS)


def build_channel_handle() -> ServerHandle:
    """The channel-only route to ``InProcessChannel``.

    Exists because the only handle factory used to be ``start_streamable_http``,
    which needs ``build_server`` — so a library failure took the tool down even
    though neither ``hello_world`` nor ``build_dispatch`` imports the library.
    """
    return ServerHandle.channel_only()


def start_streamable_http(
    server,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    path: str = DEFAULT_HTTP_PATH,
) -> ServerHandle:
    """Serve ``server`` over streamable-http on a daemon thread.

    Raises if the transport's dependencies are missing or the port cannot be
    bound. The caller treats that as non-fatal, keeps booting, and falls back to
    ``build_channel_handle``.
    """
    import uvicorn

    app = server.streamable_http_app()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        lifespan="on",
    )
    uvicorn_server = uvicorn.Server(config)
    thread = threading.Thread(
        target=uvicorn_server.run,
        name="clanker-mcp-http",
        daemon=True,
    )
    thread.start()

    deadline = time.monotonic() + _STARTUP_GRACE_SECONDS
    while not uvicorn_server.started and thread.is_alive():
        if time.monotonic() > deadline:
            break
        time.sleep(0.05)

    return ServerHandle(
        server=server,
        uvicorn_server=uvicorn_server,
        thread=thread,
        url=f"http://{host}:{port}{path}",
    )


class InProcessChannel:
    """Dispatches a tool call inside this process.

    Satisfies the channel surface ``MCPClient`` expects: ``call_tool(name,
    arguments)`` returning the tool's payload, raising if the name is unknown.
    ``MCPClient`` turns that raise into a failed ``ToolResult``, so the channel
    raising is the contract and not a defect.
    """

    def __init__(self, dispatch: dict[str, Callable[..., Any]] | None = None):
        self._dispatch = dispatch if dispatch is not None else build_dispatch()

    def call_tool(self, name: str, arguments: dict | None = None) -> Any:
        fn = self._dispatch.get(name)
        if fn is None:
            raise KeyError(f"no implementation registered for '{name}'")
        return fn() if not arguments else fn(**arguments)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="hello_world MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve streamable-http instead of the stdio default",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    server = build_server()

    if args.http:
        handle = start_streamable_http(server, host=args.host, port=args.port)
        print(f"MCP server listening on {handle.url}. Ctrl-C to stop.")
        try:
            while handle.running:
                time.sleep(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            handle.stop()
        return 0

    print(f"{SERVER_NAME}: serving over stdio. Ctrl-D to exit.")
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())