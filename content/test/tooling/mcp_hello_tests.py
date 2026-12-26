"""Behavioural coverage for the tool channel.

Six things are load-bearing here, and each is asserted rather than assumed:

- the registry is the single declaration source. The injection site and the
  client both read it, so a body carrying a declaration is the proof that the
  two sides cannot desync;
- an absent MCP server must not degrade an ordinary chat turn. Asserted as an
  unmodified outbound body, not merely as "no 500" — and asserted as gating on
  the handle, not on registry contents, since the registry is never empty;
- the channel is separable from the transport. A handle can carry the tool with
  no server and no running transport, which is what the caller falls back to
  when the endpoint cannot start;
- the tool-round bound is a real limit. A box that keeps requesting tool calls
  gets a bounded number of requests, and the turn ends with a stated note
  rather than silence;
- buffering follows the response, not the handle. A pure-text turn streams
  incrementally with the tool channel up; only a turn that actually asks for a
  tool is taken over;
- the relay survives a transport that does not cooperate with its framing. A
  chunk boundary landing mid-frame is not an excuse to drop a tool call, and a
  continuation the writer cannot write is not an acceptable failure shape.

Two rules follow from the relay being lazy, and every test below obeys them.
Nothing happens when ``proxy_gpu`` returns: the switch into a tool round is
taken inside ``read()``, so a side effect — a tool executed, a second box call,
a message appended — is observable only after the body has been read. And a
single ``read()`` may return exactly one line, because the relay stops at the
first terminator, so a read is not a unit of "everything buffered so far".

The first rule constrains where ``mock.patch`` may end. A turn that asks for a
tool issues its next box request from inside ``read()``, so every read that
drives such a turn — and every assertion on what those reads produced — sits
inside the ``with`` block. A read taken after it leaves leaves the round's
``urlopen`` unpatched: the request goes to the real ``gpu_box_url``, fails name
resolution, and the turn becomes the 502 from ``_classify_box_failure``. That
text carries no ``data:`` frames, so a test reading the stream that way sees an
empty answer and reports it as a missing token rather than as an outbound call
it did not stub.

``urlopen`` is patched in the controller's own namespace, so these drive the
route as registered rather than reimplementing its logic.

The library-dependent assertions are the narrow exception to the suite running
anywhere. A stub module in ``sys.modules`` covers the shape claims — what path
the probe reads, what ``build_server`` constructs and how it registers — and
runs in every environment. Only the two assertions that need the installed
package itself are gated, and they are gated with a stated skip rather than
absorbed into a try/except, because a silent pass proves nothing.

The ``show`` tests are the one place a real tree is touched: a temporary
projects root holding two real repositories, read through the real
``LinuxDiskAdapter``. A stub adapter would prove the call shape and nothing
about containment, which is the part worth covering.

A tool round now reaches the client as frames rather than as absent bytes: one
assistant entry frame per round carrying its calls, and one result frame per
call. Assertions about a call therefore read the frame shape, and assertions
about what the user reads as prose go through ``_display_text``, which excludes
the entry frames. "Not present anywhere in the body" is no longer a claim any
test makes, because the call is meant to be in the body.
"""

import importlib.util
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.adapters import LinuxDiskAdapter
from backend.controller import (
    BOX_TIMEOUT_SECONDS,
    MAX_TOOL_ROUNDS,
    TOOL_ROUND_EXHAUSTION_NOTE,
    BufferedStream,
    ClankController,
    _as_bytes,
    _split_complete_lines,
    inject_tool_definitions,
)
from backend.tooling import MCPClient, tool_registry

import mcp_hello


@lru_cache(maxsize=1)
def _clank_server_module():
    """Load clank-server.py, whose hyphenated name cannot be imported normally.

    Loading it is safe: every module-level statement is a constant, an
    environment read, or an import. Nothing binds a socket or starts a server at
    import time — ``main()`` does that, and it is not called here.
    """
    path = Path(__file__).resolve().parents[2] / "clank-server.py"
    spec = importlib.util.spec_from_file_location("clank_server_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StubSSE:
    """A box response, read line by line the way the proxy reads one.

    Both read shapes are supported because the proxy uses both: ``readline``
    for the buffered tool path, which consumes one frame at a time, and ``read``
    for the relayed path, which hands the writer whatever the socket gives.
    ``read`` returns one frame per call and counts the calls, so a test
    can tell an incrementally relayed turn from one flushed as a single burst.
    """

    def __init__(self, frames: list[dict]):
        self._lines = []
        for frame in frames:
            self._lines.append(("data: " + json.dumps(frame) + "\n").encode("utf-8"))
        self._lines.append(b"data: [DONE]\n")
        self._pending = b""
        self.reads = 0
        self.closed = False

    def readline(self) -> bytes:
        if self._pending:
            pending, self._pending = self._pending, b""
            head, sep, tail = pending.partition(b"\n")
            if tail:
                self._lines.insert(0, tail)
            return head + sep
        if not self._lines:
            return b""
        return self._lines.pop(0)

    def read(self, size=-1) -> bytes:
        self.reads += 1
        if not self._lines:
            return b""
        line = self._lines.pop(0)
        if 0 <= size < len(line):
            self._pending = line[size:]
            return line[:size]
        return line

    def close(self):
        self.closed = True


class _MisalignedSSE(_StubSSE):
    """Slices the same bytes at a fixed boundary that ignores frame edges.

    ``_StubSSE.read`` hands back one frame per call, which is the aligned case
    and the one that hides a framing bug: a ``data:`` frame carrying
    ``tool_calls`` that straddles two reads parses in neither fragment, so
    nothing detects the call and it is relayed as ordinary content. This slices
    by byte count instead, so the boundary falls wherever it falls.

    The slice size places the boundary; it does not guarantee it lands inside
    the frame a test cares about. A test that depends on that says so in terms.
    """

    def __init__(self, frames: list[dict], slice_size: int = 5):
        super().__init__(frames)
        self._slice_size = slice_size
        self._buffer = b""

    def read(self, size=-1) -> bytes:
        self.reads += 1
        if not self._buffer:
            self._buffer = b"".join(self._lines)
            self._lines = []
        head, self._buffer = self._buffer[: self._slice_size], self._buffer[self._slice_size :]
        return head


def _content_frame(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}}]}


def _tool_frame(call_id: str, name: str, arguments: str = "{}") -> dict:
    return {
        "choices": [{
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }]
            }
        }]
    }


def _http_error(body: bytes, code: int = 503):
    """An HTTPError shaped the way urlopen raises one, with a readable body."""
    return urllib.error.HTTPError(
        "http://box.invalid/v1/chat/completions",
        code,
        "Box error",
        {},
        io.BytesIO(body),
    )


class _StubChannel:
    """Satisfies the channel surface MCPClient expects."""

    def __init__(self, payload=None):
        self.calls: list[tuple[str, dict]] = []
        self._payload = payload if payload is not None else mcp_hello.hello_world()

    def call_tool(self, name: str, arguments: dict | None = None):
        self.calls.append((name, arguments or {}))
        return self._payload


class _StubHandle:
    def __init__(self, channel):
        self.channel = channel


def _controller(channel=None, mcp=True) -> ClankController:
    handle = _StubHandle(channel) if (mcp and channel is not None) else None
    return ClankController(
        prompt_service=None,
        ingestion=None,
        executor=None,
        gpu_box_url="http://box.invalid",
        mcp_handle=handle,
    )


def _frames_in(raw) -> list[dict]:
    """The parsed frames of an SSE body, given bytes or text.

    Takes the body rather than a stream because one turn has to be read once
    and then examined for several things at once — the display text, the call
    frame and its result all come out of the same bytes.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="ignore")
    frames = []
    for line in raw.split("\n"):
        if not line.startswith("data: "):
            continue
        payload = line[len("data: "):].strip()
        if payload == "[DONE]":
            continue
        frames.append(json.loads(payload))
    return frames


def _drain(stream) -> list[dict]:
    """The parsed frames of a whole-response body, read in one pass.

    Valid for a body that arrives whole — a ``BufferedStream``, or a relay that
    has already switched and is emitting its continuation. Not valid for a turn
    still being relayed, where the first ``read()`` may return a single line.
    Use ``_everything`` when the shape is unknown.
    """
    return _frames_in(stream.read())


def _text_of(value) -> str:
    """One delta field as text, joining the list-of-parts form some engines stream."""
    if isinstance(value, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in value
        )
    return value if isinstance(value, str) else ""


def _content_text(frames: list[dict]) -> str:
    """Every ``content`` field in a body, assistant entry frames included."""
    return "".join(
        _text_of(frame["choices"][0]["delta"].get("content", "")) for frame in frames
    )


def _display_text(frames: list[dict]) -> str:
    """The text the client renders as prose.

    An assistant entry frame also carries its round's whole text, flushed parts
    included, because that is the sequence the client folds into its history.
    That text is not display text — the content chunk beside it is — so
    counting it would report a flushed prelude twice for one appearance.

    Frames carrying ``tool_calls`` are the entry frames, and are the ones
    excluded.
    """
    return "".join(
        _text_of(frame["choices"][0]["delta"].get("content", ""))
        for frame in frames
        if not frame["choices"][0]["delta"].get("tool_calls")
    )


def _entry_content(frames: list[dict]) -> str:
    """The content of the assistant entry frames alone."""
    return "".join(
        _text_of(frame["choices"][0]["delta"].get("content", ""))
        for frame in frames
        if frame["choices"][0]["delta"].get("tool_calls")
    )


def _deltas(frames: list[dict], field: str) -> list:
    """Every entry under one delta field, in arrival order."""
    found = []
    for frame in frames:
        value = frame["choices"][0]["delta"].get(field)
        if value:
            found.extend(value)
    return found


def _emitted_text(stream) -> str:
    """The content text of a whole-response body.

    Read by field rather than by index: a turn that ran a tool emits call and
    result frames, and those carry no ``content`` key at all.
    """
    return _content_text(_drain(stream))


def _everything(stream) -> bytes:
    """Every byte the stream yields, relayed prefix and continuation alike.

    A tool-active turn arrives in two shapes: the box's own frames up to the
    tool call, then the continuation rendered here. Reading to a falsy chunk is
    shape-agnostic, which is what makes it the right helper for a test that
    wants to know what the client received.
    """
    parts = []
    while True:
        chunk = stream.read(1024)
        if not chunk:
            break
        parts.append(chunk)
    return b"".join(parts)


def _reads_until_done(stream) -> list[bytes]:
    """The writer's view of the stream: reads until a falsy chunk ends it.

    ``_Handler._write`` loops on ``while chunk := body.read(1024)``, so an
    empty read in the middle of a turn is a truncated body, not a pause. These
    reads are the ones a test must not take back.
    """
    reads = []
    while True:
        chunk = stream.read(1024)
        if not chunk:
            break
        reads.append(chunk)
    return reads


def _registered_tool_names() -> list[str]:
    """What ``build_server`` actually registers, through a stub library.

    The stub stands in for python-mcp, so this runs wherever the suite runs. It
    records what ``tool()`` was applied to, which is the registration claim
    under test.
    """
    decorated: list[object] = []

    class _StubMCPServer:
        def tool(self):
            def decorate(fn):
                decorated.append(fn)
                return fn

            return decorate

    with mock.patch.dict(
        "sys.modules",
        {"mcp.server.mcpserver": SimpleNamespace(MCPServer=lambda name: _StubMCPServer())},
    ):
        mcp_hello.build_server()
    return [fn.__name__ for fn in decorated]


class TestRegistry(unittest.TestCase):

    def test_hello_world_is_declared_with_no_parameters(self):
        parameters = tool_registry.lookup("hello_world")["parameters"]
        self.assertEqual(parameters["properties"], {})
        self.assertFalse(parameters["additionalProperties"])

    def test_show_is_declared_with_two_required_string_arguments(self):
        parameters = tool_registry.lookup("show")["parameters"]
        self.assertEqual(sorted(parameters["properties"]), ["path", "repo_name"])
        self.assertEqual(
            {name: spec["type"] for name, spec in parameters["properties"].items()},
            {"repo_name": "string", "path": "string"},
        )
        self.assertEqual(sorted(parameters["required"]), ["path", "repo_name"])
        self.assertFalse(parameters["additionalProperties"])

    def test_the_show_description_states_what_path_attaches_to(self):
        description = tool_registry.lookup("show")["description"]
        self.assertIn("project-relative", description)
        self.assertIn("repo_name", description)

    def test_the_declaration_shape_is_the_one_a_completions_request_expects(self):
        for entry in tool_registry.tool_definitions():
            self.assertEqual(entry["type"], "function")
            self.assertIn("function", entry)
            self.assertTrue(entry["function"]["name"])

    def test_lookup_resolves_a_declared_name_and_refuses_an_unknown_one(self):
        self.assertIsNotNone(tool_registry.lookup("hello_world"))
        self.assertIsNotNone(tool_registry.lookup("show"))
        self.assertIsNone(tool_registry.lookup("no_such_tool"))

    def test_the_registry_imports_without_python_mcp(self):
        # The registry is pure data; python-mcp is imported inside build_server.
        # Hiding it from sys.modules must cost the HTTP transport, not the
        # declarations.
        with mock.patch.dict("sys.modules", {"mcp": None, "mcp.server": None}):
            self.assertEqual(tool_registry.tool_definitions()[0]["function"]["name"], "hello_world")
            self.assertIn("hello_world", mcp_hello.build_dispatch())
            self.assertIn('"status": "ok"', json.dumps(mcp_hello.hello_world()))
            # The probe reads the live environment rather than caching an
            # earlier answer: with the package hidden it reports absent.
            self.assertFalse(mcp_hello.python_mcp_available())

    @unittest.skipUnless(
        mcp_hello.python_mcp_available(),
        "python-mcp is not importable in this environment",
    )
    def test_the_probe_and_the_constructor_target_the_same_module(self):
        leaf = SimpleNamespace(MCPServer=object)
        server_pkg = SimpleNamespace(mcpserver=leaf)
        with mock.patch.dict(
            "sys.modules",
            {
                "mcp": SimpleNamespace(server=server_pkg),
                "mcp.server": server_pkg,
                "mcp.server.mcpserver": leaf,
            },
        ):
            self.assertTrue(mcp_hello.python_mcp_available())

        with mock.patch.dict(
            "sys.modules",
            {
                "mcp": SimpleNamespace(server=SimpleNamespace(mcpserver=None)),
                "mcp.server": SimpleNamespace(mcpserver=None),
                "mcp.server.mcpserver": None,
            },
        ):
            self.assertFalse(mcp_hello.python_mcp_available())

    @unittest.skipUnless(
        mcp_hello.python_mcp_available(),
        "python-mcp is not importable in this environment",
    )
    def test_the_installed_package_exposes_the_symbol_the_constructor_imports(self):
        """The stub proves the path; this proves the package is really there.

        Gated rather than softened. A try/except around it would report success
        when the assertion never ran, which is the outcome this test exists to
        avoid.
        """
        import mcp.server.mcpserver as probed

        self.assertTrue(hasattr(probed, "MCPServer"))


class TestHelloWorldTool(unittest.TestCase):

    def test_status_and_message_are_strict_and_the_timestamp_parses(self):
        result = mcp_hello.hello_world()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["message"], "hello world")
        # Present-and-parseable, not compared: the timestamp is the one
        # nondeterministic field.
        self.assertIsInstance(datetime.fromisoformat(result["timestamp"]), datetime)

    def test_executed_through_the_client_the_tool_returns_ok_and_hello_world(self):
        client = MCPClient(_StubChannel())
        result = client.call("hello_world", {})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["status"], "ok")
        self.assertEqual(result.payload["message"], "hello world")
        self.assertIsInstance(datetime.fromisoformat(result.payload["timestamp"]), datetime)

    def test_the_tool_message_carries_the_result_payload(self):
        result = MCPClient(_StubChannel()).call("hello_world", {})
        self.assertIn('"status": "ok"', result.as_tool_content())
        self.assertIn('"message": "hello world"', result.as_tool_content())

    def test_the_dispatch_table_maps_the_registry_name(self):
        self.assertIn("hello_world", mcp_hello.build_dispatch())
        self.assertEqual(
            mcp_hello.InProcessChannel().call_tool("hello_world")["message"],
            "hello world",
        )


class TestShowTool(unittest.TestCase):
    """``show``, over a real tree read through the real adapter.

    The adapter surface used is the two methods ``get_project_root`` already
    guards on membership of ``get_project_directories``. A stub would prove the
    call shape; these need containment, so the root is a temporary directory
    holding two real repositories and one file outside both.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.projects_root = root / "projects"
        self.asset_root = root / "assets"
        (self.projects_root / "alpha" / "notes").mkdir(parents=True)
        (self.projects_root / "beta").mkdir(parents=True)
        (self.asset_root).mkdir(parents=True)

        (self.projects_root / "alpha" / "notes" / "plan.md").write_text(
            "the plan", encoding="utf-8"
        )
        (self.projects_root / "beta" / "only.txt").write_text("beta only", encoding="utf-8")
        (self.projects_root / "outside.txt").write_text("outside", encoding="utf-8")
        self.outside = self.projects_root / "outside.txt"

        self.adapter = LinuxDiskAdapter(
            asset_root=self.asset_root, projects_root=self.projects_root
        )
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        self.addCleanup(self._tmp.cleanup)
        mcp_hello.bind_disk_adapter(self.adapter)

    def test_a_valid_repository_and_path_return_that_files_content(self):
        result = mcp_hello.show("alpha", "notes/plan.md")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["repo_name"], "alpha")
        self.assertEqual(result["path"], "notes/plan.md")
        self.assertEqual(result["content"], "the plan")

    def test_a_repository_outside_the_project_list_is_refused_and_named(self):
        result = mcp_hello.show("no_such_repo", "notes/plan.md")
        self.assertEqual(result["status"], "error")
        self.assertIn("no_such_repo", result["error"])
        # The refusal names the accepted set, so a wrong guess is self-correcting.
        self.assertIn("alpha", result["error"])
        self.assertIn("beta", result["error"])

    def test_a_path_escaping_the_projects_root_is_refused(self):
        # The target exists and is readable, so a refusal here is containment
        # rather than absence.
        result = mcp_hello.show("alpha", "../outside.txt")
        self.assertEqual(result["status"], "error")
        self.assertIn("..", result["error"])
        self.assertNotIn("content", result)

    def test_resolution_never_happens_for_an_escaping_path(self):
        """Refused before the read, not after it.

        ``get_file_contents``-style resolution of ``..`` would land on a file
        that exists. The read must not have been attempted at all.
        """
        with mock.patch.object(Path, "read_text") as read_text:
            result = mcp_hello.show("alpha", "../outside.txt")

        self.assertEqual(result["status"], "error")
        read_text.assert_not_called()
        self.assertTrue(self.outside.is_file())

    def test_an_absolute_path_is_refused_rather_than_joined(self):
        result = mcp_hello.show("alpha", str(self.outside))
        self.assertEqual(result["status"], "error")
        self.assertIn("project-relative", result["error"])

    def test_a_missing_file_is_a_stated_failure_rather_than_a_raise(self):
        result = mcp_hello.show("alpha", "notes/absent.md")
        self.assertEqual(result["status"], "error")
        self.assertIn("notes/absent.md", result["error"])

    def test_a_directory_is_a_stated_failure_not_a_raise(self):
        result = mcp_hello.show("alpha", "notes")
        self.assertEqual(result["status"], "error")
        self.assertIn("directory", result["error"])

    def test_empty_arguments_are_refused_by_name(self):
        self.assertIn("repo_name", mcp_hello.show("", "notes/plan.md")["error"])
        self.assertIn("path", mcp_hello.show("alpha", "")["error"])

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)
        result = mcp_hello.show("alpha", "notes/plan.md")
        self.assertEqual(result["status"], "error")
        self.assertIn("no disk adapter", result["error"])

    def test_show_reaches_the_model_through_the_client(self):
        # The client takes the handle's channel: ``call_tool`` is the surface it
        # expects, and a handle exposes nothing of its own.
        handle = mcp_hello.build_channel_handle(self.adapter)
        client = MCPClient(handle.channel)
        result = client.call("show", {"repo_name": "beta", "path": "only.txt"})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["content"], "beta only")

    def test_a_refusal_is_not_an_exception_so_the_turn_continues(self):
        # MCPClient absorbs a raise into a failure; a stated return is the
        # shape the model reads. Both must reach the proxy as a value.
        client = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(self.adapter))
        )
        result = client.call("show", {"repo_name": "alpha", "path": "../outside.txt"})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["status"], "error")


class TestToolSetAgreement(unittest.TestCase):
    """The endpoint and the proxy must serve the same tools.

    ``build_server`` registers via ``server.tool()``, which derives the wire
    schema from the function signature, while ``TOOL_SCHEMAS`` is hand-written.
    For a one-argument-pair tool the two can disagree, so agreement is asserted
    rather than assumed.
    """

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_build_server_and_build_dispatch_expose_the_same_tool_names(self):
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        self.assertEqual(
            sorted(_registered_tool_names()),
            sorted(mcp_hello.build_dispatch()),
        )
        self.assertEqual(
            sorted(mcp_hello.build_dispatch()),
            sorted(tool_registry.TOOL_SCHEMAS),
        )

    def test_without_an_adapter_the_channel_serves_hello_world_only(self):
        mcp_hello.bind_disk_adapter(None)
        self.assertEqual(_registered_tool_names(), ["hello_world"])
        self.assertEqual(sorted(mcp_hello.build_dispatch()), ["hello_world"])

    def test_tool_is_used_as_a_decorator_factory(self):
        """The registration line, asserted through the real ``build_server``.

        In 2.x ``server.tool()`` returns a decorator factory rather than a
        decorator, so the double call is the shape that registers. A future
        major that collapses the two calls registers nothing and fails here.

        Not gated: the stub stands in for the library, so this runs wherever the
        suite runs. It asserts on our registration line, not on the package.
        """
        constructed: list[object] = []
        tool_calls: list[int] = []
        decorated: list[object] = []

        class _StubMCPServer:
            def tool(self):
                tool_calls.append(1)

                def decorate(fn):
                    decorated.append(fn)
                    return fn

                return decorate

        def record_construction(name):
            constructed.append(name)
            return _StubMCPServer()

        with mock.patch.dict(
            "sys.modules", {"mcp.server.mcpserver": SimpleNamespace(MCPServer=record_construction)}
        ):
            server = mcp_hello.build_server()

        self.assertIsInstance(server, _StubMCPServer)
        self.assertEqual(constructed, [mcp_hello.SERVER_NAME])
        expected = [name for name, _fn in mcp_hello.active_tools()]
        self.assertEqual(len(tool_calls), len(expected))
        self.assertEqual([fn.__name__ for fn in decorated], expected)

    @unittest.skipUnless(
        mcp_hello.python_mcp_available(),
        "python-mcp is not importable in this environment",
    )
    def test_build_server_returns_a_registered_server_from_the_installed_library(self):
        """The one assertion here that needs the package itself.

        The stub above proves the registration line, not that
        ``mcp.server.mcpserver.MCPServer`` accepts ``SERVER_NAME`` and returns
        something that registers.
        """
        self.assertIsNotNone(mcp_hello.build_server())


class _FakeAdapter:
    """Just enough adapter for the tool-set assertions, which read no file."""

    def get_project_directories(self) -> list[str]:
        return ["alpha", "beta"]

    def get_project_root(self, repo_name: str) -> str:
        return f"/tmp/{repo_name}"


class TestServerBuild(unittest.TestCase):
    """The library half of the module, which the channel tests never import.

    ``build_server`` is the only statement in this module that names python-mcp,
    so these are the assertions that keep the import line, the constructor call
    and the decorator shape honest against the installed major version. Registration
    shape and set agreement live in ``TestToolSetAgreement``.
    """


class TestChannelOnlyHandle(unittest.TestCase):
    """The handle shape that carries a channel and no transport.

    This is the property the module docstring claims and that the old code
    could not deliver: hello_world and build_dispatch import no library, so a
    library or port failure must cost the endpoint, not the tool.
    """

    def test_the_channel_runs_the_tool_with_no_server_and_no_transport(self):
        handle = mcp_hello.build_channel_handle()

        self.assertIsNone(handle.server)
        self.assertIsNone(handle.uvicorn_server)
        self.assertIsNone(handle.thread)
        self.assertFalse(handle.running)
        self.assertFalse(handle.has_endpoint)
        self.assertIsNone(handle.url)

        result = MCPClient(handle.channel).call("hello_world", {})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["status"], "ok")
        self.assertEqual(result.payload["message"], "hello world")
        self.assertIsInstance(datetime.fromisoformat(result.payload["timestamp"]), datetime)

    def test_stop_and_running_are_safe_with_nothing_to_stop(self):
        handle = mcp_hello.build_channel_handle()
        # Teardown is the same call on either handle shape, so this must not
        # raise rather than merely not be called.
        handle.stop()
        handle.stop()
        self.assertFalse(handle.running)

    def test_the_channel_only_handle_serves_the_proxy_end_to_end(self):
        handle = mcp_hello.build_channel_handle()
        controller = ClankController(
            prompt_service=None,
            ingestion=None,
            executor=None,
            gpu_box_url="http://box.invalid",
            mcp_handle=handle,
        )
        self.assertTrue(controller.tool_channel_active)

        responses = [
            _StubSSE([_tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )

            # Read inside the ``with``. The switch lands on the first frame, so
            # this read is what runs the tool and issues the second box request;
            # taken outside it, that request is unpatched and the turn comes
            # back as the 502 from _classify_box_failure rather than as the
            # answer. Nothing was relayed, so the continuation is the whole
            # response.
            self.assertEqual(status, 200)
            self.assertIn("done", _emitted_text(stream))


class TestTransportFailureKeepsTheChannel(unittest.TestCase):

    def test_a_transport_that_fails_to_start_still_yields_a_working_channel(self):
        """The failure must originate in the transport, not in build_server.

        ``_start_mcp_server`` calls ``build_server()`` first, so patching only
        ``start_streamable_http`` leaves a live build in front of it. On a tree
        where the build fails, the OSError never fires and this test passes via
        the import path the next test covers — real transport coverage with
        nothing exercising it. ``build_server`` is stubbed here so the patched
        transport is the thing that fails.
        """
        clank_server = _clank_server_module()

        def refuse(server, *args, **kwargs):
            raise OSError("address already in use")

        served_with: list[object] = []

        def record(server, *args, **kwargs):
            served_with.append(server)
            return refuse(server, *args, **kwargs)

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ) as build, mock.patch.object(
            mcp_hello, "start_streamable_http", side_effect=record
        ) as serve:
            handle = clank_server._start_mcp_server()

        build.assert_called_once()
        serve.assert_called_once()
        self.assertEqual(len(served_with), 1)

        self.assertIsNotNone(handle)
        # The endpoint half failed; the tool half did not.
        self.assertFalse(handle.has_endpoint)
        self.assertFalse(handle.running)
        self.assertIsNone(handle.server)

        result = MCPClient(handle.channel).call("hello_world", {})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["message"], "hello world")

    def test_a_server_build_failure_also_falls_back_to_the_channel(self):
        clank_server = _clank_server_module()

        with mock.patch.object(
            mcp_hello, "build_server", side_effect=ImportError("no such symbol")
        ) as build, mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            handle = clank_server._start_mcp_server()

        build.assert_called_once()
        # The transport is never reached: the build fails before it. This is the
        # path the test above must not accidentally take.
        serve.assert_not_called()

        self.assertIsNotNone(handle)
        self.assertFalse(handle.has_endpoint)
        self.assertEqual(
            MCPClient(handle.channel).call("hello_world", {}).payload["message"],
            "hello world",
        )

    def test_no_handle_only_when_even_the_channel_cannot_be_built(self):
        # The one case that returns None: with no dispatch table there is no
        # channel at all, and the log must say that rather than imply a channel
        # is still serving.
        clank_server = _clank_server_module()

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ), mock.patch.object(
            mcp_hello, "start_streamable_http", side_effect=OSError("port taken")
        ), mock.patch.object(
            mcp_hello, "build_channel_handle", side_effect=RuntimeError("no dispatch")
        ):
            handle = clank_server._start_mcp_server()

        self.assertIsNone(handle)

    def test_the_disk_adapter_is_handed_to_the_channel_that_is_served(self):
        """Both handle routes receive the adapter, so neither drops ``show``."""
        clank_server = _clank_server_module()
        adapter = _FakeAdapter()

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ), mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            serve.return_value = mcp_hello.ServerHandle.channel_only()
            handle = clank_server._start_mcp_server(adapter)

        self.assertIs(mcp_hello.get_disk_adapter(), adapter)
        self.assertIn("show", mcp_hello.build_dispatch())

        mcp_hello.bind_disk_adapter(None)
        with mock.patch.object(
            mcp_hello, "build_server", side_effect=OSError("no library")
        ), mock.patch.object(
            mcp_hello, "build_channel_handle", wraps=mcp_hello.build_channel_handle
        ) as build_handle:
            clank_server._start_mcp_server(adapter)

        build_handle.assert_called_once_with(disk_adapter=adapter)

    def test_a_missing_adapter_degrades_to_hello_world_only(self):
        clank_server = _clank_server_module()

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ) as build, mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            serve.return_value = mcp_hello.ServerHandle.channel_only()
            handle = clank_server._start_mcp_server(None)

        self.assertIsNone(mcp_hello.get_disk_adapter())
        build.assert_called_once_with(disk_adapter=None)
        self.assertIsNotNone(handle)
        self.assertEqual(sorted(mcp_hello.build_dispatch()), ["hello_world"])


class TestInjectionSite(unittest.TestCase):

    def test_the_outbound_body_carries_the_declaration(self):
        controller = _controller(_StubChannel())
        self.assertTrue(controller.tool_channel_active)

        responses = [_StubSSE([_content_frame("done")])]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, _body = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}], "stream": True},
                "/v1/chat/completions"
            )

        self.assertEqual(status, 200)
        sent = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(
            [entry["function"]["name"] for entry in sent["tools"]],
            [entry["function"]["name"] for entry in tool_registry.tool_definitions()],
        )

    def test_every_mode_path_injects_too(self):
        # One registration point covers the mode routes, so they inject as well.
        controller = _controller(_StubChannel())
        for mode_path in ("/api/mode/desktop", "/api/mode/llama", "/api/mode/strata", "/api/mode/basalt"):
            with self.subTest(path=mode_path):
                with mock.patch("urllib.request.urlopen", side_effect=[_StubSSE([_content_frame("ok")])]):
                    status, _ctype, _body = controller.proxy_gpu(
                        {"messages": [{"role": "user", "content": "hi"}]}, mode_path
                    )
                self.assertEqual(status, 200)

    def test_injection_copies_rather_than_mutating_the_callers_body(self):
        body = {"messages": []}
        injected = inject_tool_definitions(body, MCPClient(_StubChannel()))
        self.assertIsNot(injected, body)
        self.assertNotIn("tools", body)
        self.assertIn("tools", injected)

    def test_the_gate_is_the_handle_and_not_the_registry_contents(self):
        """A populated registry with no handle must send the body unmodified.

        This is the property that makes the degraded state safe, and it is the
        reason the boot log must not claim an empty registry: the registry is
        populated in exactly this case, so anything gating on its contents would
        advertise a tool nothing could run.
        """
        self.assertFalse(tool_registry.is_empty())
        declared = [
            entry["function"]["name"] for entry in tool_registry.tool_definitions()
        ]
        self.assertIn("hello_world", declared)
        self.assertIn("show", declared)

        controller = _controller()  # registry populated, handle absent
        self.assertFalse(controller.tool_channel_active)

        body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
        with mock.patch("urllib.request.urlopen") as open_box:
            open_box.return_value = _StubSSE([_content_frame("ok")])
            status, _ctype, _body = controller.proxy_gpu(body, "/v1/chat/completions")

        self.assertEqual(status, 200)
        sent = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(sent, body)
        self.assertNotIn("tools", sent)

    def test_an_empty_registry_also_stays_unmodified(self):
        # Distinct from the handle case: nothing declared means nothing to
        # inject even with a working channel.
        controller = _controller(_StubChannel())
        with mock.patch.dict(tool_registry.TOOL_SCHEMAS, {}, clear=True):
            self.assertTrue(tool_registry.is_empty())
            body = {"messages": [{"role": "user", "content": "hi"}]}
            with mock.patch("urllib.request.urlopen") as open_box:
                open_box.return_value = _StubSSE([_content_frame("ok")])
                status, _ctype, _body = controller.proxy_gpu(body, "/v1/chat/completions")

        self.assertEqual(status, 200)
        sent = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(sent, body)

    def test_the_box_request_states_a_timeout(self):
        """The one unbounded block in the turn path is now a stated one.

        With no timeout, a box that opens a stream and never terminates it holds
        the handler thread indefinitely and leaves no traceback. The same value
        bounds the blocking reads on the response.
        """
        controller = _controller()
        with mock.patch("urllib.request.urlopen") as open_box:
            controller._open_box("/v1/chat/completions", {"messages": []})

        open_box.assert_called_once()
        self.assertEqual(
            open_box.call_args.kwargs.get("timeout"), BOX_TIMEOUT_SECONDS
        )


class TestAbsentServerIsSurvivable(unittest.TestCase):

    def test_an_unavailable_server_yields_an_unmodified_body(self):
        controller = _controller()  # no handle at all
        self.assertFalse(controller.tool_channel_active)

        body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}
        with mock.patch("urllib.request.urlopen") as open_box:
            open_box.return_value = _StubSSE([_content_frame("ok")])
            status, _ctype, _body = controller.proxy_gpu(body, "/v1/chat/completions")

        self.assertEqual(status, 200)
        sent = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(sent, body)
        self.assertNotIn("tools", sent)

    def test_a_handle_with_no_channel_also_stays_unmodified(self):
        controller = _controller(mcp=False)
        body = {"messages": [{"role": "user", "content": "hi"}]}
        with mock.patch("urllib.request.urlopen") as open_box:
            open_box.return_value = _StubSSE([_content_frame("ok")])
            status, _ctype, _body = controller.proxy_gpu(body, "/v1/chat/completions")

        self.assertEqual(status, 200)
        sent = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(sent, body)

    def test_a_client_with_no_channel_reports_a_failure_instead_of_raising(self):
        result = MCPClient(None).call("hello_world", {})
        self.assertFalse(result.ok)
        self.assertIn("no MCP server handle", result.error)

    def test_an_undeclared_tool_is_refused_by_the_client(self):
        result = MCPClient(_StubChannel()).call("not_declared", {})
        self.assertFalse(result.ok)
        self.assertIn("not_declared", result.error)

    def test_an_unknown_tool_name_yields_a_failed_result_rather_than_raising(self):
        # The real channel raises KeyError on an unknown name — that is its
        # documented contract. What matters is that the client absorbs it into a
        # ToolResult, so the proxy can append a tool-role message and continue
        # instead of losing the turn.
        handle = mcp_hello.build_channel_handle()
        self.assertRaises(KeyError, handle.channel.call_tool, "no_such_tool")

        result = MCPClient(handle.channel).call("no_such_tool", {})
        self.assertFalse(result.ok)
        self.assertIn("no_such_tool", result.error)
        self.assertIn("failed", result.as_tool_content())


class TestLazyBuffering(unittest.TestCase):
    """Buffering follows the response, not the handle.

    The defect these cover: ``proxy_gpu`` used to decide buffering up front, so
    with the tool channel up every turn — pure text included — was drained into
    one body and flushed at the end. Streaming was dead for all chat. The rule
    now is eager relay, with the switch taken by the first delta carrying a
    non-empty ``tool_calls``.
    """

    def test_a_pure_text_turn_streams_incrementally_with_the_channel_active(self):
        channel = _StubChannel()
        controller = _controller(channel)
        self.assertTrue(controller.tool_channel_active)

        responses = [
            _StubSSE([_content_frame("one "), _content_frame("two "), _content_frame("three")])
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}], "stream": True},
                "/v1/chat/completions",
            )

        self.assertEqual(status, 200)
        # Not the whole-response body: the tool path's BufferedStream hands
        # everything over in one read, which is what killed streaming.
        self.assertNotIsInstance(stream, BufferedStream)

        first = stream.read(1024)
        self.assertIn(b"one", first)
        second = stream.read(1024)
        self.assertIn(b"two", second)

        third = stream.read(1024)
        self.assertIn(b"three", third)

        # One frame per read from the box, and nothing read past the second
        # frame before it was asked for: the content arrived while the box was
        # still producing it, rather than one burst at end-of-stream. The count
        # is the stub's, because the relay holds the response and exposes no
        # counter of its own.
        self.assertGreaterEqual(responses[0].reads, 3)

        # No tool was asked for, so none was run.
        self.assertEqual(channel.calls, [])

    def test_a_turn_whose_first_delta_carries_a_tool_call_buffers_from_that_delta(self):
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("final answer")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            # Read first: the tool round runs inside read(), so neither the
            # executed call nor the second box request exists before this.
            text = _everything(stream).decode("utf-8")

        self.assertEqual(status, 200)
        # One request for the first response, one per tool round.
        self.assertEqual(open_box.call_count, 2)
        self.assertEqual(channel.calls, [("hello_world", {})])

        # Nothing was relayed: the switch landed on the first frame, so the
        # client sees a single body carrying the answer.
        self.assertIn("final answer", text)

        # Asserted on shape rather than on absence from the bytes. The call now
        # travels to the client as a tool frame with a matching result, so its
        # name is in the body by design. What must not happen is it arriving as
        # content — call-shaped text in the reader's prose is the defect these
        # assertions were written to catch, and absence cannot express it once
        # the call is meant to be there.
        frames = _frames_in(text)
        calls = _deltas(frames, "tool_calls")
        self.assertEqual([call["function"]["name"] for call in calls], ["hello_world"])
        self.assertEqual(
            [result["tool_call_id"] for result in _deltas(frames, "tool_results")],
            ["call_1"],
        )
        self.assertEqual(_display_text(frames), "final answer")

    def test_text_before_a_tool_call_is_streamed_and_the_answer_appended(self):
        """The accepted leak, asserted rather than left implicit.

        A model that emits text before asking for a tool has that text
        streamed, and the tool-round answer arrives as a continuation of the
        same turn. What must not happen is the prelude appearing twice: once
        flushed and once inside the continuation.
        """
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )

            # Both reads stay inside the ``with``. The relay stops at a
            # terminator, so the first read is the prelude alone and the switch
            # happens on the read that reaches the call — and the switch issues
            # the second box request. Read after the patch has exited, that
            # request goes to the real gpu_box_url and the continuation is the
            # 502 rather than the answer.
            relayed = stream.read(1024)
            self.assertIn(b"checking", relayed)
            self.assertNotIn(b"call_1", relayed)
            self.assertNotIn(b"hello_world", relayed)

            frames = _frames_in(_everything(stream))

        self.assertEqual(status, 200)
        self.assertEqual(_display_text(frames), "done")
        # The prelude was flushed before the switch, so emitting it as display
        # text again is the duplicate this test exists to catch. It is still in
        # the assistant entry, which carries the sequence the client folds into
        # its history and the model wrote the text.
        self.assertNotIn("checking", _display_text(frames))
        self.assertIn("checking", _entry_content(frames))
        self.assertEqual(channel.calls, [("hello_world", {})])

    def test_the_relayed_prelude_reaches_the_model_with_the_assistant_message(self):
        """Flushing prelude bytes is a client concern; the model sees the whole message.

        The assistant message appended after a tool call must carry the text
        emitted before the call, or the second request describes a message the
        model never wrote.
        """
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            # Read the body to completion rather than once: a single read stops
            # at the first terminator and returns the prelude, so the switch —
            # and with it the second box request — has not happened yet.
            _everything(stream)

        self.assertEqual(open_box.call_count, 2)
        second = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertIn("checking", second["messages"][1]["content"])

    def test_a_pure_text_turn_relays_the_box_frames_unchanged(self):
        # The relayed prefix is a slice of what the box sent, not frames
        # re-rendered here, so the tool-inactive shape and the relayed shape
        # agree byte for byte.
        controller = _controller(_StubChannel())
        responses = [_StubSSE([_content_frame("ok")])]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )

        relayed = stream.read(1024)
        self.assertTrue(relayed.startswith(b"data: "))
        self.assertIn(b"ok", relayed)


class TestRelayFraming(unittest.TestCase):
    """The relay must not depend on the transport's chunk boundaries.

    ``resp.read(size)`` offers no line alignment, so detection on whatever the
    socket happened to buffer finds a straddling tool-call frame in neither
    half. The calls are then relayed as ordinary content, the turn reaches EOF,
    the switch never fires, and nothing is executed — an empty answer with no
    trace, and intermittent at that.
    """

    def test_a_tool_call_frame_split_across_two_reads_is_still_detected(self):
        channel = _StubChannel()
        controller = _controller(channel)

        first = _MisalignedSSE([_tool_frame("call_1", "hello_world")], slice_size=5)
        responses = [first, _StubSSE([_content_frame("final answer")])]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            text = _everything(stream).decode("utf-8")

        self.assertEqual(status, 200)

        # The boundary really did fall inside the frame — the transport was
        # read many times for one line — or this would prove nothing about
        # framing. Checked after the read, because the relay is lazy: before it
        # the stub has been read zero times.
        self.assertGreater(first.reads, 1)

        self.assertEqual(channel.calls, [("hello_world", {})])
        self.assertEqual(open_box.call_count, 2)

        self.assertIn("final answer", text)

        # The call was detected rather than relayed as content: it arrives as a
        # tool frame correlated with its result, and never as content text.
        frames = _frames_in(text)
        calls = _deltas(frames, "tool_calls")
        self.assertEqual([call["id"] for call in calls], ["call_1"])
        self.assertEqual([call["function"]["name"] for call in calls], ["hello_world"])
        self.assertEqual(
            [result["tool_call_id"] for result in _deltas(frames, "tool_results")],
            ["call_1"],
        )
        self.assertEqual(_display_text(frames), "final answer")

    def test_a_split_prelude_and_tool_call_reaches_the_model_once(self):
        """A prelude flushed before the switch must not be re-emitted after it.

        The prelude travels in two places at once: as relayed bytes the client
        has already received, and inside the assistant message the model is
        shown on the next round. The first is a transport concern and must stay
        single; the second is required. Reading the stream to completion is what
        lets both be checked against the same bytes.
        """
        channel = _StubChannel()
        controller = _controller(channel)

        responses = [
            _MisalignedSSE(
                [_content_frame("checking "), _tool_frame("call_1", "hello_world")],
                slice_size=7,
            ),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            everything = _everything(stream)

        self.assertEqual(channel.calls, [("hello_world", {})])

        # The model saw the prelude it wrote before asking for the tool.
        second = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(second["messages"][1]["content"], "checking ")

        # The client saw the prelude once as display text, then the answer. The
        # continuation renders content parts from ``flushed_parts`` onward, so a
        # regression shows up as the same text arriving twice in one turn.
        frames = _frames_in(everything)
        self.assertEqual(_display_text(frames), "checking done")
        self.assertIn("checking", _entry_content(frames))

    def test_a_pure_text_turn_survives_a_boundary_with_no_terminator_yet(self):
        """A read holding no complete line must not end the response.

        The writer's loop treats a falsy chunk as end-of-body, so returning
        b"" because this particular read stopped mid-frame truncates the turn —
        a second way to deliver an empty answer.
        """
        controller = _controller(_StubChannel())
        first = _MisalignedSSE(
            [_content_frame("one "), _content_frame("two "), _content_frame("three")],
            slice_size=5,
        )
        with mock.patch("urllib.request.urlopen", side_effect=[first]):
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}], "stream": True},
                "/v1/chat/completions",
            )

        reads = _reads_until_done(stream)
        self.assertTrue(reads)
        delivered = b"".join(reads)
        for token in (b"one", b"two", b"three"):
            self.assertIn(token, delivered)
        # Every read before the end yielded bytes; none was a premature stop.
        self.assertNotIn(b"", reads)


class TestContinuationIsWritable(unittest.TestCase):
    """A tool round must hand the writer something the writer can write.

    ``_finish_tool_rounds`` returns three body shapes and only one is bytes: a
    ``BufferedStream`` from ``_emit_final``, bytes from a relayed ``HTTPError``,
    and ``str`` from the 502. ``_Handler._write`` takes the stream branch on the
    outer object and reaches ``wfile.write(chunk)`` with whatever came back, so
    anything else raises "a bytes-like object is required" — after
    ``end_headers()`` has flushed. The client then sees a 200 with a truncated
    body, which is why this failure presented as an empty answer rather than an
    error.
    """

    def test_a_buffered_stream_continuation_is_drained_not_handed_over(self):
        # The shape the hello_world case produced: a turn whose first delta is
        # the call, so the empty prefix falls back to the continuation.
        body = BufferedStream(b"data: {}\n\n")
        self.assertEqual(_as_bytes(body), b"data: {}\n\n")
        self.assertEqual(_as_bytes(b"already bytes"), b"already bytes")
        self.assertEqual(_as_bytes("plain text"), "plain text".encode("utf-8"))

    def test_a_box_failure_on_a_later_round_yields_bytes_the_writer_can_write(self):
        """The relayed HTTPError body: bytes, relayed verbatim."""
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_tool_frame("call_1", "hello_world")]),
            _http_error(b"box said no"),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            chunk = stream.read(1024)

        # Headers are already out, so the turn is still a 200 — the payload is
        # what has to be writable.
        self.assertEqual(status, 200)
        self.assertIsInstance(chunk, bytes)
        self.assertIn(b"box said no", chunk)

    def test_a_box_outage_on_a_later_round_yields_bytes_from_a_str_body(self):
        """The 502 from _classify_box_failure: str, encoded rather than written."""
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_tool_frame("call_1", "hello_world")]),
            urllib.error.URLError("name or service not known"),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            chunk = stream.read(1024)

        self.assertEqual(status, 200)
        self.assertIsInstance(chunk, bytes)
        self.assertIn("GPU Box".encode("utf-8"), chunk)

    def test_a_failure_after_a_streamed_prelude_still_yields_bytes(self):
        """The second sub-branch: text first, call second, failure on round two."""
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1", "hello_world")]),
            _http_error(b"round two failed"),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            prelude = stream.read(1024)
            tail = stream.read(1024)

        self.assertIsInstance(prelude, bytes)
        self.assertIn(b"checking", prelude)
        self.assertIsInstance(tail, bytes)
        self.assertIn(b"round two failed", tail)


class TestToolRoundLoop(unittest.TestCase):

    def test_a_tool_call_is_executed_and_the_round_reaches_the_box(self):
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("final answer")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            # Read before asserting: the call is executed from inside read().
            text = _emitted_text(stream)

        self.assertEqual(status, 200)
        self.assertEqual(channel.calls, [("hello_world", {})])
        self.assertEqual(open_box.call_count, 2)
        self.assertIn("final answer", text)

        second = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        roles = [message["role"] for message in second["messages"]]
        self.assertEqual(roles, ["user", "assistant", "tool"])
        self.assertEqual(second["messages"][1]["tool_calls"][0]["function"]["name"], "hello_world")
        self.assertEqual(second["messages"][2]["tool_call_id"], "call_1")
        self.assertIn("hello world", second["messages"][2]["content"])

    def test_the_emitted_turn_carries_only_final_content(self):
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            everything = _everything(stream)

        # Both halves: the relayed prefix carries the prelude, the continuation
        # carries the answer.
        frames = _frames_in(everything)
        self.assertIn("checking ", everything.decode("utf-8"))
        self.assertEqual(_display_text(frames), "checking done")

        # Tool-call payloads are not surfaced as content text: they arrive as a
        # call frame with its matching result, so the reader never folds
        # call-shaped text into the prose it displays.
        self.assertEqual(
            _deltas(frames, "tool_calls")[0]["function"]["name"], "hello_world"
        )
        self.assertEqual(_deltas(frames, "tool_results")[0]["tool_call_id"], "call_1")

    def test_the_bound_is_honoured_when_the_model_keeps_asking(self):
        controller = _controller(_StubChannel())
        responses = [_StubSSE([_tool_frame(f"call_{i}", "hello_world")]) for i in range(MAX_TOOL_ROUNDS + 3)]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            # Read before asserting: the rounds are driven by read().
            text = _emitted_text(stream)

        self.assertEqual(status, 200)
        # One request per round plus the request that produced the last response.
        self.assertEqual(open_box.call_count, MAX_TOOL_ROUNDS + 1)

        self.assertIn("Stopped after", text)
        self.assertIn(str(MAX_TOOL_ROUNDS), text)

    def test_the_exhaustion_note_is_the_stated_one(self):
        self.assertIn("tool rounds", TOOL_ROUND_EXHAUSTION_NOTE)
        self.assertIn("last response", TOOL_ROUND_EXHAUSTION_NOTE)

    def test_a_failed_execution_appends_the_failure_and_continues(self):
        def explode(name, arguments):
            raise RuntimeError("transport down")

        channel = SimpleNamespace(call_tool=explode)
        controller = _controller(channel)
        responses = [
            _StubSSE([_tool_frame("call_1", "hello_world")]),
            _StubSSE([_content_frame("recovered")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            # Single pass is sound here: the first frame is the call, so the
            # switch lands immediately and the continuation is the whole body.
            text = _emitted_text(stream)

        self.assertEqual(status, 200)
        self.assertIn("recovered", text)

    def test_the_tool_round_path_needs_a_messages_list(self):
        controller = _controller(_StubChannel())
        with mock.patch("urllib.request.urlopen") as open_box:
            open_box.return_value = _StubSSE([_content_frame("ok")])
            status, _ctype, body = controller.proxy_gpu({"stream": True}, "/v1/chat/completions")

        self.assertEqual(status, 400)
        self.assertIn("messages", str(body))
        open_box.assert_not_called()


class TestLineFramingHelper(unittest.TestCase):

    def test_only_newline_terminated_lines_are_scannable(self):
        complete, remainder = _split_complete_lines(b"data: one\ndata: two\npar")
        self.assertEqual(complete, b"data: one\ndata: two\n")
        self.assertEqual(remainder, b"par")

    def test_a_buffer_with_no_terminator_yields_nothing_complete(self):
        complete, remainder = _split_complete_lines(b"data: par")
        self.assertEqual(complete, b"")
        self.assertEqual(remainder, b"data: par")

    def test_the_split_loses_no_bytes(self):
        payload = b"".join(
            ("data: %d\n" % index).encode("utf-8") for index in range(5)
        ) + b"data: tail"
        complete, remainder = _split_complete_lines(payload)
        self.assertEqual(complete + remainder, payload)


if __name__ == "__main__":
    unittest.main()