"""The clanker MCP server.

Two tools, declared once in ``tool_registry.TOOL_SCHEMAS`` and served through
one list here: ``hello_world``, which proves the channel, and ``show``, which
reads one project-relative file.

``show`` needs somewhere to read from, so the module gains a bound disk
adapter. It is bound by ``build_server`` / ``build_channel_handle`` when the
caller passes one — ``clank-server.py`` hands in the adapter it built in
``main()``. With nothing bound, ``show`` refuses rather than falling back to
the asset root or the projects root, and ``active_tools`` drops it so it is
not advertised as callable.

Proves the channel only: one tool, no arguments, one nondeterministic field
(the timestamp). Anything asserting on a response checks ``status`` and
``message`` strictly and treats the timestamp as present-and-parseable rather
than comparing its value.

Three surfaces, all built from the same tool list:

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

``build_server`` registers via ``server.tool()``, which derives the wire
schema from the function signature. ``TOOL_SCHEMAS`` is hand-written. Nothing
here reconciles them; the tests assert the two agree.
"""

from __future__ import annotations

import argparse
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable

from backend.tooling.tool_registry import HELLO_WORLD, SHOW

if TYPE_CHECKING:  # typing only: keeps the module importable when the backend is absent
    from backend.core.engine_deps import DiskPort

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

# The disk adapter ``show`` reads through. Bound by the caller before the
# channel is built, because a call arrives long after construction and carries
# no adapter of its own. Module state rather than a per-call argument because
# the channel surface is ``call_tool(name, arguments)`` and the tool's
# signature is what the model sees.
_DISK_ADAPTER: "DiskPort | None" = None


def bind_disk_adapter(adapter: "DiskPort | None") -> None:
    """Bind the adapter ``show`` reads through. None unbinds it."""
    global _DISK_ADAPTER
    _DISK_ADAPTER = adapter


def get_disk_adapter() -> "DiskPort | None":
    return _DISK_ADAPTER


def hello_world() -> dict[str, Any]:
    """The tool itself. Fixed output plus one ISO-8601 timestamp."""
    return {
        "status": "ok",
        "message": "hello world",
        "timestamp": datetime.now().astimezone().isoformat(),
    }


def _failure(message: str, path: str | None = None) -> dict[str, Any]:
    """A stated per-call failure.

    Deliberately a return value and not an exception. ``MCPClient`` turns a
    raise into a failed ``ToolResult`` either way, but a refusal is the answer
    to the call, not a transport fault, and the model has to be able to read
    which argument it got wrong.
    """
    payload: dict[str, Any] = {"status": "error", "error": message}
    if path is not None:
        payload["path"] = path
    return payload


def _path_string(path: Any) -> str:
    """The path as the caller supplied it, for echoing in a failure."""
    return path if isinstance(path, str) else ""


def _containment_refusal(path: str) -> str | None:
    """Why ``path`` may not be resolved, or None if it may be attempted.

    Checked on the supplied string, before any join and before the filesystem
    is consulted. A ``..`` component or a leading slash is refused here rather
    than resolved out of the repository's directory and rejected afterwards,
    which would mean a path outside the project had already been read.
    """
    if path.startswith("/"):
        return "path must be project-relative; an absolute path was refused"
    if ".." in PurePosixPath(path.replace("\\", "/")).parts:
        return (
            "path must stay inside the repository; a '..' component was "
            "refused rather than resolved"
        )
    return None


def show(repo_name: str, path: str) -> dict[str, Any]:
    """Read one file from one project.

    Returns ``{status, repo_name, path, content}`` on success, or a stated
    failure. One path per call: reading five files costs five calls.

    Resolve order is validate both arguments, then containment, then read. The
    repository check reuses ``get_project_directories``' membership guard, the
    same one ``get_project_root`` applies, so the accepted set cannot drift
    from the projects the render names.
    """
    adapter = _DISK_ADAPTER
    if adapter is None:
        return _failure(
            "no disk adapter is bound to the tool channel, so there is no "
            "tree to read from",
            _path_string(path),
        )

    if not isinstance(repo_name, str) or not repo_name.strip():
        return _failure(
            "repo_name is required and must be a non-empty string naming one "
            "of the projects the render named",
            _path_string(path),
        )
    if not isinstance(path, str) or not path.strip():
        return _failure(
            "path is required and must be a non-empty project-relative string",
            _path_string(path),
        )

    refusal = _containment_refusal(path)
    if refusal is not None:
        return _failure(refusal, path)

    try:
        directories = adapter.get_project_directories()
    except Exception as ex:
        return _failure(
            f"the project list could not be read: {type(ex).__name__}: {ex}",
            path,
        )

    if repo_name not in directories:
        known = ", ".join(sorted(directories)) or "(none)"
        return _failure(
            f"repository '{repo_name}' is not a project of this channel; "
            f"known repositories: {known}",
            path,
        )

    try:
        root = Path(adapter.get_project_root(repo_name))
        target = root / path
        # A directory is its own stated case rather than a generic unreadable
        # path: the model asked for a file and is told the path names a
        # directory, which is what lets it correct the path instead of
        # retrying it. ``IsADirectoryError`` below cannot catch this, because
        # nothing has been opened at the point the check runs.
        if target.is_dir():
            return _failure(
                f"path is a directory, not a file: {repo_name}/{path}", path
            )
        if not target.is_file():
            return _failure(f"not a readable file: {root.name}/{path}", path)
        content = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _failure(f"no such file: {repo_name}/{path}", path)
    except IsADirectoryError:
        return _failure(f"path is a directory, not a file: {repo_name}/{path}", path)
    except UnicodeDecodeError:
        return _failure(
            f"{repo_name}/{path} is not valid UTF-8 text, so it cannot be returned",
            path,
        )
    except OSError as ex:
        return _failure(
            f"{repo_name}/{path} could not be read: {type(ex).__name__}: {ex}",
            path,
        )

    return {"status": "ok", "repo_name": repo_name, "path": path, "content": content}


# The one list that names every tool. ``build_server`` and ``build_dispatch``
# both iterate it, so the endpoint and the in-process channel cannot serve
# different tool sets.
TOOLS: list[tuple[str, Callable[..., Any]]] = [
    (HELLO_WORLD, hello_world),
    (SHOW, show),
]


def active_tools() -> list[tuple[str, Callable[..., Any]]]:
    """The tools this process can serve right now.

    ``show`` drops out when no adapter is bound: advertising a tool that
    refuses every call would put it in front of the model for nothing. That is
    the degraded shape ``clank-server.py`` describes as hello_world only.
    """
    if _DISK_ADAPTER is None:
        return [entry for entry in TOOLS if entry[0] == HELLO_WORLD]
    return list(TOOLS)


def build_dispatch(disk_adapter: "DiskPort | None" = None) -> dict[str, Callable[..., Any]]:
    """The call table the in-process channel dispatches through.

    Deliberately independent of python-mcp: a missing library costs the HTTP
    transport, not the ability to run the tool.
    """
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)
    return {name: fn for name, fn in active_tools()}


def python_mcp_available() -> bool:
    """Whether the server library is importable.

    Probes the module ``build_server`` imports, not some other one that happens
    to sit nearby. ``mcp.server.mcpserver`` is the v1 path and in 2.x is a stub
    whose body raises on import, so probing it would report the library absent
    for a reason unrelated to availability.
    """
    try:
        import mcp.server.mcpserver  # noqa: F401
    except ImportError:
        return False
    return True


def build_server(disk_adapter: "DiskPort | None" = None):
    """The MCP server, registered but not started.

    The caller owns the lifecycle: ``clank-server.py`` starts it during
    ``main()`` and stops it in ``ClankServer.run()``'s finally block.

    Pass ``disk_adapter`` to register ``show`` alongside ``hello_world``.

    Returns None-ness is not a signal here — this raises when the library is
    absent, which the caller treats as losing the endpoint only.
    """
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)

    from mcp.server.mcpserver import MCPServer

    server = MCPServer(SERVER_NAME)
    for _name, fn in active_tools():
        server.tool()(fn)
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


def build_channel_handle(disk_adapter: "DiskPort | None" = None) -> ServerHandle:
    """The channel-only route to ``InProcessChannel``.

    Exists because the only handle factory used to be ``start_streamable_http``,
    which needs ``build_server`` — so a library failure took the tool down even
    though neither ``hello_world`` nor ``build_dispatch`` imports the library.

    Pass ``disk_adapter`` so the degraded channel still serves ``show``; without
    it the handle carries ``hello_world`` only.
    """
    if disk_adapter is not None:
        bind_disk_adapter(disk_adapter)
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
    parser = argparse.ArgumentParser(description="clanker MCP server")
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve streamable-http instead of the stdio default",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    # No adapter is bound on this manual path, so this serves hello_world only.
    # Wiring a tree here would need --projects-root and friends, which the
    # manual check does not have.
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