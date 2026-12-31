#!/usr/bin/env -S python3 -B
"""Clanker's HTTP entrypoint.

Degradation of the MCP tool channel is survivable, and is logged as what it is.
The channel has three halves that fail or degrade independently:

- the streamable-http endpoint, which needs python-mcp and a bindable port. When
  it cannot start, ``_start_mcp_server`` logs the reason and returns a
  channel-only handle: there is no MCP endpoint, so external clients and
  ``--http`` are unavailable, but the proxy still executes tool calls;
- the disk adapter the tools read through. It is built in ``main()`` and handed
  to ``_start_mcp_server``, which is constructed before that call. Every
  declared tool needs a tree — ``get_repos`` and the five git readers resolve a
  repository through it, ``show`` reads through it, and ``section_edit``
  resolves against documents in it — so without an adapter there is nothing to
  serve. ``_start_mcp_server`` returns None rather than a handle whose channel
  serves nothing, and the boot log names the tool set that is therefore absent;
- the in-process tool channel itself, which needs neither library nor tree.
  When even that cannot be built, no handle is returned and ``proxy_gpu`` sends
  the box body unmodified, so an ordinary chat turn is unaffected.

Neither failure empties the registry: ``tool_registry.TOOL_SCHEMAS`` is
module-level data and is never consulted for availability. What a turn
advertises gates on the handle alone.

That differs deliberately from the bind-host and asset-canary refusals below,
which SystemExit because serving in that shape is worse than not serving. A
missing tool server only costs a tool.

A failure part-way through a turn is handled on its own terms rather than by
this degradation path: see ``_Handler._route`` and ``_Handler._relay_body``.
"""

import ipaddress
import json
import os
import sys
import traceback
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from backend.adapters import LinuxDiskAdapter, RuamelYamlParserAdapter
from backend.asset_ingestion import IngestionServiceImpl
from backend.render_pipeline import PromptServiceImpl
from backend.executor import ExecutorServiceImpl
from backend.controller import ROUTES, ClankController
from backend.core import ClankerAssets, PathTokens

_CODE_ROOT = Path(__file__).resolve().parent
_FRONTEND_DIR = _CODE_ROOT / "web-ui" / "frontend"
CONTAINER_BUILD = os.environ.get("CLANKER_CONTAINER_BUILD") == "1"
GPU_BOX_URL = os.environ.get(
    "CLANKER_GPU_BOX_URL",
    "https://gpuboxd5.tailca68f1.ts.net:8787", 
)
BIND_HOST = os.environ.get("CLANKER_BIND_HOST", "127.0.0.1")
PORT = int(os.environ.get("CLANKER_PORT", "8787"))


class _Handler(SimpleHTTPRequestHandler):
    def __init__(self, controller: ClankController, *args, **kwargs):
        self.controller = controller
        super().__init__(*args, directory=str(_FRONTEND_DIR), **kwargs)


    def do_GET(self):
        parsed = urlsplit(self.path)
        key = ("GET", parsed.path)
        entry = ROUTES.get(key)
        if not entry:
            super().do_GET()
            return
        params = dict(parse_qs(parsed.query))
        status, ctype, body = self._route(entry, self.controller, params, key)
        self._write(status, ctype, body)

    def do_POST(self):
        key = ("POST", self.path)
        entry = ROUTES.get(key)
        if not entry:
            self._write(404, "text/plain", "Not Found")
            return
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else None
        if raw is None:
            # No body was sent – pass None so proxy_gpu can forward bodyless
            body = None
        else:
            try:
                body = json.loads(raw)
            except json.JSONDecodeError as ex:
                self._write(400, "text/plain", f"Malformed JSON body: {ex}")
                return
        # Two arguments: the POST wrapper already closes over the registered
        # path as a default, so it is not passed again here.
        status, ctype, resp = self._route(entry, self.controller, body, key)

        self._write(status, ctype, resp)

    def _route(self, entry, controller, argument, key):
        """Run a route, turning an escaping failure into a stated response.

        An exception here unwinds out of ``do_GET``/``do_POST`` and kills the
        handler thread. For the non-streaming routes that leaves the client with
        a dropped connection and the only record a traceback in the server log;
        for a route whose body is a stream, the status line may already be out,
        and then the client sees a 200 with a truncated body.

        The route call runs before ``_write`` in both handlers, so a failure
        here can still be reported as a status. It cannot cover the other
        failure this handler had, which is a body that raises while being read
        — that is ``_relay_body``, and it cannot change the status line because
        the headers are already flushed by then.
        """
        try:
            return entry(controller, argument)
        except Exception as ex:
            sys.stderr.write(
                f"Route {key[0]} {key[1]} failed: {type(ex).__name__}: {ex}\n"
                + traceback.format_exc()
            )
            return (
                500,
                "text/plain",
                f"Internal error handling {key[0]} {key[1]}: "
                f"{type(ex).__name__}: {ex}",
            )


    def _write(self, status: int, ctype: str, body):
        if hasattr(body, 'read'):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            # Neither Content-Length nor Transfer-Encoding is sent, so the
            # client cannot tell where the body ends and reads until the
            # connection closes. That is only sound while protocol_version stays
            # HTTP/1.0: under HTTP/1.1 a keep-alive response with no length and
            # no chunked framing leaves every reader waiting on a connection
            # that is still open, so bumping protocol_version would hang every
            # streamed turn. Changing that is a transport change, not a fix, and
            # the constraint is recorded here because nothing else states it.
            self.end_headers()
            self._relay_body(body, ctype)
        elif isinstance(body, dict):
            encoded = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        elif isinstance(body, bytes):
            # A relayed box error arrives already encoded from HTTPError.read().
            # bytes has no .encode, so the str branch below would crash here.
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    def _relay_body(self, body, ctype: str) -> None:
        """Write a streamed body, and state the reason if it dies mid-turn.

        The loop's ``body.read`` is the call that raises for a turn that stops
        answering part-way through: ``_open_box`` guards ``urlopen`` with
        ``BOX_TIMEOUT_SECONDS``, but the blocking reads behind it —
        ``_read_box_turn`` and ``_LineSource.readline`` — raise straight out of
        ``read()``. Before this guard the exception reached the handler thread
        after ``end_headers()`` had flushed, so the client got a 200 with a
        truncated body: an assistant message that renders empty, with the only
        record a traceback here.

        The status line cannot be changed at this point, so the stated outcome
        is a termination the client can observe — an explanatory frame on the
        same stream — plus the reason in the server log.

        A client that navigates away mid-turn trips the same handler through a
        broken pipe. That is not a server fault, but it is logged the same way,
        because the log is where the difference is read rather than guessed.
        """
        try:
            while chunk := body.read(1024):
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception as ex:
            sys.stderr.write(
                f"Response stream terminated early: {type(ex).__name__}: {ex}\n"
                + traceback.format_exc()
            )
            self._terminate_stream(ctype, ex)

    def _terminate_stream(self, ctype: str, ex: BaseException) -> None:
        """Tell the client the turn ended, rather than letting it infer that.

        Deliberately not a status change: the headers are out. The note rides
        the response body, in the framing the content type already implies.
        """
        note = (
            f"[clanker] Stream terminated before the answer completed: "
            f"{type(ex).__name__}: {ex}. The reason is in the server log."
        )
        try:
            if "event-stream" in ctype:
                frame = "data: " + json.dumps(
                    {"choices": [{"delta": {"content": "\n\n" + note + "\n"}}]}
                )
                self.wfile.write((frame + "\n\n" + "data: [DONE]\n\n").encode("utf-8"))
            else:
                self.wfile.write((note + "\n").encode("utf-8"))
            self.wfile.flush()
        except Exception as write_ex:
            # The peer is already gone — a broken pipe or a reset. There is
            # nothing left to inform, and the reason above is already logged.
            sys.stderr.write(
                f"Could not report the terminated stream to the client: "
                f"{type(write_ex).__name__}: {write_ex}\n"
            )


class ClankServer(ThreadingHTTPServer):
    def __init__(
        self,
        controller: ClankController,
        host: str = BIND_HOST,
        port: int = PORT,
        mcp_handle=None,
    ):
        super().__init__(
            (host, port),
            lambda *a, **kw: _Handler(controller, *a, **kw),
        )
        self.host = host
        self.port = port
        # Stopped in run()'s finally block: main() starts the handle, so
        # teardown belongs wherever the server's own teardown already lives.
        # May be a channel-only handle, whose stop() is a no-op.
        self.mcp_handle = mcp_handle

    def run(self):
        print(f"Clanker server listening on http://{self.host}:{self.port}")
        try:
            self.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            if self.mcp_handle is not None:
                try:
                    self.mcp_handle.stop()
                except Exception as ex:
                    print(f"MCP server did not stop cleanly: {type(ex).__name__}: {ex}")
            self.server_close()


def _resolve_asset_root(code_root: Path) -> Path:
    """The tree the asset token resolves against.

    Not gated on CONTAINER_BUILD: the image bakes the asset library, so a
    container with no asset mount is valid and must keep booting.
    """
    from_env = os.environ.get("CLANKER_ASSET_ROOT")
    if from_env:
        return Path(from_env).resolve()
    return code_root.parent.resolve()


def _resolve_projects_root(code_root: Path) -> Path:
    from_env = os.environ.get("CLANKER_PROJECTS_ROOT")
    if from_env:
        return Path(from_env).resolve()
    if CONTAINER_BUILD:
        raise SystemExit(
            "CLANKER_PROJECTS_ROOT is unset. Inside the container the projects "
            "root cannot be derived from the code root — mounting it at the "
            "filesystem root would serve a listing of '/'. Mount the projects "
            "tree and set CLANKER_PROJECTS_ROOT to it."
        )
    return code_root.parent.parent


def _is_loopback_host(host: str) -> bool:
    """Whether ``host`` names a loopback interface.

    Recognizes the forms this server documents — "127.0.0.1" and "localhost" —
    plus any other address in 127.0.0.0/8, since the whole range is loopback
    and the container cannot reach any of it.

    IPv6 loopback ("::1") is deliberately not recognized. Nothing elsewhere in
    this module binds a v6 address, and the deployment publishes v4 only, so
    widening the rule would assert about a case that never occurs here. The
    omission is recorded here rather than left silent.
    """
    if host == "localhost":
        return True
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        # Not an address at all — a hostname, an empty string, or something
        # malformed. Only literal loopback addresses are refused.
        return False
    return parsed.version == 4 and parsed.is_loopback


def _assert_bind_host(host: str) -> None:
    """Refuse a bind host no outside client can reach from inside the container.

    Gated on CONTAINER_BUILD: in an IDE or checkout run loopback is the correct
    default and refusing it would break the debug path.
    """
    if not CONTAINER_BUILD:
        return
    if _is_loopback_host(host):
        raise SystemExit(
            f"Refusing to serve: CLANKER_BIND_HOST is {host}, a loopback "
            "address. The container runs in its own network namespace, so a "
            "loopback bind is unreachable from the host even though the "
            "process looks healthy and the published port forwards to it. Set "
            "CLANKER_BIND_HOST to a non-loopback address such as 0.0.0.0 — "
            "compose publishes the container port to the host already."
        )


def _asset_canary_path(asset_root: Path) -> Path:
    """Derive the canary from a shipped asset path rather than restating it."""
    tokenized = ClankerAssets.Configs.sys_cfg.value
    prefix = PathTokens.ALIB + "/"
    if not tokenized.startswith(prefix):
        raise SystemExit(
            f"Asset path {tokenized} does not carry the {prefix.rstrip('/')} token; "
            "cannot derive the asset-root canary."
        )
    return asset_root / tokenized[len(prefix):]


def _assert_topology(code_root: Path, asset_root: Path, projects_root: Path) -> None:
    """Refuse a misconfigured topology before anything is bound or served."""
    if projects_root == Path("/"):
        raise SystemExit(
            f"Refusing to serve: projects root resolved to {projects_root}, the "
            "filesystem root. Set CLANKER_PROJECTS_ROOT to the directory holding "
            "your repositories."
        )
    if not projects_root.is_dir():
        raise SystemExit(
            f"Refusing to serve: projects root {projects_root} is not an existing "
            "directory."
        )
    if CONTAINER_BUILD and code_root.is_relative_to(projects_root):
        raise SystemExit(
            f"Refusing to serve: code root {code_root} is nested under projects "
            f"root {projects_root}. Inside the container the two trees must be "
            f"disjoint — CLANKER_PROJECTS_ROOT must not point at the app tree."
        )
    canary = _asset_canary_path(asset_root)
    if not canary.is_file():
        raise SystemExit(
            f"Refusing to serve: asset-root canary {canary} is missing. The asset "
            f"root {asset_root} must mirror the repository layout, with "
            "content/a_lib/... beneath it. Check the asset mount or "
            "CLANKER_ASSET_ROOT."
        )


def _start_mcp_server(disk_adapter=None):
    """Start the MCP server. Never fatal on any path.

    ``disk_adapter`` is the adapter built in ``main()``. Every declared tool
    reads through it; every handle route below binds it before anything is
    built.

    Returns None in two situations, and each logs a different thing because what
    is missing differs:

    - no adapter was passed. Every declared tool needs a tree — ``get_repos``,
      the five git readers, ``show`` and ``section_edit`` — so there is nothing
      to serve, and a handle would be one whose channel answers nothing. None is
      returned rather than a handle that looks usable and serves nothing;
    - the module itself could not be imported, so there is no dispatch table and
      therefore no channel.

    A handle is otherwise returned in two shapes, and each logs a different
    thing because what still works differs:

    - endpoint plus channel: python-mcp imported and the port bound;
    - channel only, no endpoint: the endpoint half failed. External MCP clients
      and ``--http`` are unavailable; the proxy still executes tool calls.

    In every case the box body is sent unmodified, because ``proxy_gpu`` gates
    on the handle alone.

    The registry is never reported as empty here, because it is not:
    ``tool_registry.TOOL_SCHEMAS`` is module-level data. Availability gates on
    the handle, and the log says so. Boot continues either way; see this
    module's docstring for why that differs from the refusals above.
    """
    try:
        import mcp_hello
    except ImportError as ex:
        # This is mcp_hello failing to import, not python-mcp: mcp_hello keeps
        # the library import inside build_server. Without the module there is no
        # dispatch table, so the channel is genuinely gone.
        print(
            "MCP server not started: mcp_hello could not be imported "
            f"({ex}). No endpoint and no tool channel; the box body is sent "
            "unmodified. Boot continuing."
        )
        return None

    if disk_adapter is None:
        # The missing set is named rather than paraphrased as "degraded", which
        # would read as though some tool were still served. Nothing is: every
        # declared tool resolves a tree through the adapter.
        print(
            "MCP tool channel not started: no disk adapter was passed to "
            "_start_mcp_server, so there is no tree to read from. No tool is "
            "served — not 'show' or 'section_edit', and not the repository or "
            "git readers ('get_repos', 'git_status', 'git_diff', "
            "'git_branches', 'git_can_merge', 'git_can_rebase'). No endpoint "
            "and no tool channel; the box body is sent unmodified. Boot "
            "continuing."
        )
        return None

    mcp_hello.bind_disk_adapter(disk_adapter)

    try:
        server = mcp_hello.build_server(disk_adapter=disk_adapter)
        handle = mcp_hello.start_streamable_http(server)
    except Exception as ex:
        reason = f"{type(ex).__name__}: {ex}"
        try:
            handle = mcp_hello.build_channel_handle(disk_adapter=disk_adapter)
        except Exception as channel_ex:
            print(
                "MCP server not started: "
                f"{reason}. The tool channel could not be built either "
                f"({type(channel_ex).__name__}: {channel_ex}). No endpoint and "
                "no tool channel; the box body is sent unmodified. Boot "
                "continuing."
            )
            return None

        print(
            "MCP endpoint not started: "
            f"{reason}. No endpoint — external MCP clients and --http are "
            "unavailable — but the in-process tool channel still serves the "
            "proxy. Boot continuing."
        )
        return handle

    # Only claimed when there is actually a url to claim.
    if handle.url is not None:
        print(f"MCP server listening on {handle.url}.")
    return handle


def main() -> None:
    asset_root = _resolve_asset_root(_CODE_ROOT)
    projects_root = _resolve_projects_root(_CODE_ROOT)
    _assert_topology(_CODE_ROOT, asset_root, projects_root)
    _assert_bind_host(BIND_HOST)

    files_adapter = LinuxDiskAdapter(
        asset_root=asset_root,
        projects_root=projects_root,
    )
    cfg_ingestor = RuamelYamlParserAdapter()

    ingestion = IngestionServiceImpl(files=files_adapter, cfg_ingestor=cfg_ingestor)
    prompt_service = PromptServiceImpl(files=files_adapter)
    executor = ExecutorServiceImpl(files=files_adapter, cfg_ingestor=cfg_ingestor)

    # Started before the controller is constructed so the handle can be handed
    # in; the same handle is stopped by ClankServer.run()'s finally block.
    # files_adapter is built above, so the MCP tool channel can be handed the
    # same tree every other service reads.
    mcp_handle = _start_mcp_server(files_adapter)

    controller = ClankController(
        prompt_service=prompt_service,
        ingestion=ingestion,
        executor=executor,
        gpu_box_url=GPU_BOX_URL,
        mcp_handle=mcp_handle,
    )
    server = ClankServer(controller, mcp_handle=mcp_handle)
    server.run()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.stderr.write(
            "".join(traceback.format_exception(
                type(sys.exc_info()[0]), sys.exc_info()[1], sys.exc_info()[2]
            ))
        )
        sys.exit(1)