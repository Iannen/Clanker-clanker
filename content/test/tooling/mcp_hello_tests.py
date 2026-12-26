"""Behavioural coverage for the tool channel.

Eight tools are declared, and this suite covers what the channel itself owes:
that the declarations and the implementations agree, that every refusal is a
value the model can read, that a missing tree costs the whole channel rather
than a broken one, and that an absent MCP server does not degrade an ordinary
chat turn.

Load-bearing claims, each asserted rather than assumed:

- the registry is the single declaration source. The injection site and the
  client both read it, so a body carrying a declaration is the proof that the
  two sides cannot desync;
- a hand-written declaration and the signature-derived one agree, per tool,
  including the two tools carrying an optional argument (``patch``, ``prefix``)
  where ``required`` is the field that can drift;
- with no disk adapter bound nothing is served. Every declared tool resolves a
  tree through the adapter, so ``active_tools`` is empty and
  ``_start_mcp_server`` returns no handle rather than one whose channel answers
  nothing;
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
  continuation the writer cannot write is not an acceptable failure shape;
- the request config is resolved on the completions path and kept out of the
  box.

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

Two places touch real things, and the split is deliberate:

- ``show`` is covered over a real tree read through the real ``LinuxDiskAdapter``
  — a temporary projects root holding two real repositories and one file outside
  both. A stub adapter would prove the call shape and nothing about containment,
  which is the part worth covering;
- the five git readers have their ``GitCliReader`` patched, not their git. The
  reader itself is covered in ``content/test/executor/git_read_tests.py`` and
  must keep passing unchanged; what this suite owns is the refusals, the
  formatting and the caps, all of which are ours. Patching also makes the two
  readings that are otherwise environment-dependent — a patch over the line cap,
  and the rebase decline hint — deterministic, and stops the suite needing a
  working ``git`` on PATH.

``section_edit`` is covered in ``content/test/tooling/section_edit_tests.py``,
which is where its resolution, refusals and splice live. What stays here is the
part that is about this suite's own subject: the filtering that keeps a
context-dependent declaration off a request that cannot supply the config, and
the tool-set agreement that spans every declared tool.

A tool round reaches the client as frames rather than as absent bytes: one
assistant entry frame per round carrying its calls, and one result frame per
call. Assertions about a call therefore read the frame shape, and assertions
about what the user reads as prose go through ``_display_text``, which excludes
the entry frames. "Not present anywhere in the body" is no longer a claim any
test makes, because the call is meant to be in the body.

The name used for controller-level tool rounds is ``get_repos``. It replaced the
``hello_world`` probe, and unlike that tool it is declared, needs no arguments
and is served by every adapter-bound channel — so the controller assertions
below are unchanged apart from the name they carry.
"""

import importlib.util
import inspect
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import get_args, get_origin, get_type_hints
from unittest import mock

from backend import controller as controller_module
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
    runnable_tool_names,
)
from backend.core.engine_deps import DiffReport, GitOpsError, PreflightReport, RepoStatus
from backend.tooling import MCPClient, tool_registry

import mcp_hello


# The declared tool used wherever a turn needs one to call. Declared, no
# arguments, and served by any adapter-bound channel.
SIMPLE_TOOL = tool_registry.REPO_LIST

# The tools that need a tree, and so are the whole of the declared set.
TREE_TOOLS = (
    tool_registry.SHOW,
    tool_registry.SECTION_EDIT,
    tool_registry.REPO_LIST,
    tool_registry.GIT_STATUS,
    tool_registry.GIT_DIFF,
    tool_registry.GIT_BRANCHES,
    tool_registry.GIT_CAN_MERGE,
    tool_registry.GIT_CAN_REBASE,
)

# What is advertised on a request that cannot supply render config: everything
# declared minus the one context-dependent tool.
NO_CONTEXT_TOOLS = (
    tool_registry.SHOW,
    tool_registry.REPO_LIST,
    tool_registry.GIT_STATUS,
    tool_registry.GIT_DIFF,
    tool_registry.GIT_BRANCHES,
    tool_registry.GIT_CAN_MERGE,
    tool_registry.GIT_CAN_REBASE,
)


@lru_cache(maxsize=1)
def _clank_server_module():
    """Load clank-server.py, whose hyphenated name cannot be imported normally.

    Loading is safe: every module-level statement is a constant, an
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


def _tool_frame(call_id: str, name: str = SIMPLE_TOOL, arguments: str = "{}") -> dict:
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
    """Satisfies the channel surface MCPClient expects.

    The default payload is a plain string, which is what the five git readers
    return and what ``as_tool_content`` passes through untouched.
    """

    def __init__(self, payload=None):
        self.calls: list[tuple[str, dict]] = []
        self._payload = payload if payload is not None else "a reading"

    def call_tool(self, name: str, arguments: dict | None = None):
        self.calls.append((name, arguments or {}))
        return self._payload


class _StubHandle:
    def __init__(self, channel):
        self.channel = channel


class _StubIngestion:
    """Records what the controller asked it to deserialise.

    Enough for the claim under test — that the resolved context reaches the
    tool dispatch — without going through ``Numap``, which ``/api/render-prompt``
    already covers.
    """

    def __init__(self, result=("alpha", {"domain": "d"}, {"prompt": "p"}), raises=None):
        self.requested: list[dict] = []
        self._result = result
        self._raises = raises

    def deserialize_domain_prompt(self, data: dict):
        self.requested.append(data)
        if self._raises is not None:
            raise self._raises
        return self._result


def _controller(channel=None, mcp=True, ingestion=None) -> ClankController:
    handle = _StubHandle(channel) if (mcp and channel is not None) else None
    return ClankController(
        prompt_service=None,
        ingestion=ingestion,
        executor=None,
        gpu_box_url="http://box.invalid",
        mcp_handle=handle,
    )


class _RecordingContextChannel:
    """Stands in for the controller's context wrapper and records what it bound.

    ``_StubChannel`` records ``(name, arguments)`` only, so a context-reaching
    assertion has to be made against something the dispatch actually received.
    The controller builds this wrapper per turn, so patching it here captures the
    binding without changing what the tool call itself carries.
    """

    instances: list["_RecordingContextChannel"] = []

    def __init__(self, channel, context):
        self._channel = channel
        self.context = dict(context) if context else {}
        _RecordingContextChannel.instances.append(self)

    def call_tool(self, name: str, arguments: dict | None = None):
        return self._channel.call_tool(name, arguments)


def _recording_context_channel():
    """The patch, plus the clearing every test using it must do first."""
    _RecordingContextChannel.instances = []
    return mock.patch.object(
        controller_module, "_ContextBoundChannel", _RecordingContextChannel
    )


def _bound_contexts() -> list[dict]:
    """The bindings observed, deduplicated and in first-seen order.

    The controller builds the wrapper twice on a turn that ran a tool round —
    once to inject the declarations and once to dispatch — and both bind the same
    context. The count is therefore not the claim; what the dispatch was bound
    to is.
    """
    seen: list[dict] = []
    for channel in _RecordingContextChannel.instances:
        if channel.context not in seen:
            seen.append(channel.context)
    return seen


def _body_of(open_box, index: int = -1) -> dict:
    """One outbound body, decoded the way the writer serialised it."""
    return json.loads(open_box.call_args_list[index][0][0].data.decode("utf-8"))


def _injected_declarations() -> list[dict]:
    """The declaration list the injection site produces for an unbound request."""
    client = MCPClient(_StubHandle(_StubChannel()))
    return inject_tool_definitions({"messages": []}, client, None)["tools"]


def _frames_in(raw) -> list[dict]:
    """The parsed frames of an SSE body, given bytes or text."""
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
    """The parsed frames of a whole-response body, read in one pass."""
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
    """The content text of a whole-response body."""
    return _content_text(_drain(stream))


def _everything(stream) -> bytes:
    """Every byte the stream yields, relayed prefix and continuation alike."""
    parts = []
    while True:
        chunk = stream.read(1024)
        if not chunk:
            break
        parts.append(chunk)
    return b"".join(parts)


def _reads_until_done(stream) -> list[bytes]:
    """The writer's view of the stream: reads until a falsy chunk ends it."""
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
    under test. Whatever adapter is bound at the time decides the set, because
    registration iterates ``active_tools``.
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


# --- schema agreement, derived rather than restated ----------------------

_JSON_TYPES = {str: "string", bool: "boolean", int: "integer", float: "number"}


def _json_type(hint) -> str | None:
    """The JSON Schema type for one Python annotation.

    ``Optional[X]`` resolves to the type of ``X``: an optional argument is
    still declared with its own type, and reporting it as absent would let the
    hand-written schema carry a type the signature never claimed.
    """
    if get_origin(hint) is not None:
        candidates = [arg for arg in get_args(hint) if arg is not type(None)]
        return _JSON_TYPES.get(candidates[0]) if candidates else None
    return _JSON_TYPES.get(hint)


def _derived_schema(fn) -> dict:
    """The arguments ``server.tool()`` would derive from ``fn``'s signature.

    ``mcp_hello`` uses ``from __future__ import annotations``, so the signature
    carries strings and ``get_type_hints`` resolves them. That is the same
    resolution the library performs, which is what makes the comparison
    meaningful rather than a second guess at the answer.

    ``get_type_hints`` lives in ``typing``, not in ``inspect``: the two share
    ``signature``, which is what invites the mix-up.

    ``required`` comes back in signature order, which is the order the library
    would emit. Callers that mean "the same set" sort it.
    """
    hints = get_type_hints(fn)
    properties: dict[str, str] = {}
    required: list[str] = []
    for name, param in inspect.signature(fn).parameters.items():
        declared = _json_type(hints.get(name))
        if declared is not None:
            properties[name] = declared
        if param.default is inspect.Parameter.empty:
            required.append(name)
    return {"properties": properties, "required": required}


class _FakeAdapter:
    """Just enough adapter for the tool-set assertions, which read no file."""

    def get_project_directories(self) -> list[str]:
        return ["alpha", "beta"]

    def get_project_root(self, repo_name: str) -> str:
        return f"/tmp/{repo_name}"


class _FakeReader:
    """A stand-in ``GitCliReader``, recording the calls it received.

    The reader is patched rather than exercised, so the formatting and caps can
    be asserted against a reading that is fixed — including the two that
    otherwise depend on the git on PATH and its version.

    ``diff`` honours ``include_patch``: a fake that always returned a patch body
    would make "the patch was not requested" unobservable, which is the exact
    field this suite asserts on.
    """

    def __init__(self, *args, **kwargs):
        self.root = args[0] if args else kwargs.get("repo")
        self.calls: list[tuple[str, tuple, dict]] = []

    def _record(self, method, *args, **kwargs):
        self.calls.append((method, args, kwargs))

    def status(self):
        self._record("status")
        return RepoStatus(
            current_branch="dev",
            is_dirty=True,
            has_main=True,
            has_dev=True,
            main_sha="a" * 40,
            dev_sha="b" * 40,
            dev_ahead=2,
            dev_behind=1,
            changed_files=("a.txt", "b.txt"),
            untracked_files=("c.txt",),
            in_progress_op=None,
        )

    def diff(self, base, target, include_patch=False):
        self._record("diff", base, target, include_patch=include_patch)
        patch = "line one\nline two" if include_patch else None
        return DiffReport(base=base, target=target, files=("a.txt",), patch=patch)

    def list_branches(self, prefix=None):
        self._record("list_branches", prefix)
        return ("dev", "dev/feature") if prefix == "dev" else ("main", "dev")

    def can_merge(self, child, parent):
        self._record("can_merge", child, parent)
        return PreflightReport(
            can_apply=True,
            conflicting_files=("a.txt",),
            overlapping_files=("a.txt",),
        )

    def can_rebase(self, child, parent):
        self._record("can_rebase", child, parent)
        return PreflightReport(
            can_apply=True,
            hint="rebase conflict prediction was not attempted",
        )


class _StubbedReader(unittest.TestCase):
    """Binds a fake adapter and a fake reader, and records every root asked for."""

    roots: list[object] = []

    def setUp(self):
        _StubbedReader.roots = []
        self.roots = _StubbedReader.roots
        outer = self

        class _RecordingReader(_FakeReader):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                outer.roots.append(self.root)

        patcher = mock.patch.object(mcp_hello, "GitCliReader", _RecordingReader)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())
        mcp_hello.bind_disk_adapter(_FakeAdapter())


class TestRegistry(unittest.TestCase):

    def test_get_repos_is_declared_with_no_parameters(self):
        parameters = tool_registry.lookup(tool_registry.REPO_LIST)["parameters"]
        self.assertEqual(parameters["properties"], {})
        self.assertFalse(parameters["additionalProperties"])

    def test_hello_world_is_no_longer_declared(self):
        self.assertFalse(hasattr(tool_registry, "HELLO_WORLD"))
        self.assertIsNone(tool_registry.lookup("hello_world"))

    def test_show_is_declared_with_two_required_string_arguments(self):
        parameters = tool_registry.lookup("show")["parameters"]
        self.assertEqual(sorted(parameters["properties"]), ["path", "repo_name"])
        self.assertEqual(
            {name: spec["type"] for name, spec in parameters["properties"].items()},
            {"repo_name": "string", "path": "string"},
        )
        self.assertEqual(sorted(parameters["required"]), ["path", "repo_name"])
        self.assertFalse(parameters["additionalProperties"])

    def test_git_status_takes_a_repository_and_no_ref(self):
        """It reports whatever is checked out, so a ref would mean something else.

        The refusal is structural: ``additionalProperties`` is false and ``ref``
        is not among the properties, so a call carrying one cannot be accepted.
        """
        parameters = tool_registry.lookup(tool_registry.GIT_STATUS)["parameters"]
        self.assertEqual(sorted(parameters["properties"]), ["repo_name"])
        self.assertEqual(sorted(parameters["required"]), ["repo_name"])
        self.assertNotIn("ref", parameters["properties"])
        self.assertFalse(parameters["additionalProperties"])
        self.assertIn("checked out", tool_registry.lookup(tool_registry.GIT_STATUS)["description"])

    def test_the_git_tool_descriptions_state_what_they_compare(self):
        """Each says which refs it compares, or that it reads the checkout."""
        self.assertIn("base", tool_registry.lookup(tool_registry.GIT_DIFF)["description"])
        self.assertIn("target", tool_registry.lookup(tool_registry.GIT_DIFF)["description"])
        # The branch prefix filter is a name filter and is not described as a
        # ref, which is the confusion the declaration exists to prevent.
        branches = tool_registry.lookup(tool_registry.GIT_BRANCHES)["description"]
        self.assertIn("prefix", branches)
        self.assertNotIn("compare `prefix`", branches)
        for name in (tool_registry.GIT_CAN_MERGE, tool_registry.GIT_CAN_REBASE):
            description = tool_registry.lookup(name)["description"]
            self.assertIn("child", description)
            self.assertIn("parent", description)

    def test_the_optional_arguments_are_optional_in_the_declaration(self):
        """``patch`` and ``prefix`` are the two that can drift out of ``required``.

        Neither is listed, and both carry a type — an optional argument whose
        type was dropped would still validate, so the type is asserted too.
        """
        diff = tool_registry.lookup(tool_registry.GIT_DIFF)["parameters"]
        self.assertNotIn("patch", diff["required"])
        self.assertEqual(diff["properties"]["patch"]["type"], "boolean")
        self.assertEqual(
            sorted(diff["required"]), ["base", "repo_name", "target"]
        )

        branches = tool_registry.lookup(tool_registry.GIT_BRANCHES)["parameters"]
        self.assertNotIn("prefix", branches["required"])
        self.assertEqual(branches["properties"]["prefix"]["type"], "string")
        self.assertEqual(sorted(branches["required"]), ["repo_name"])

    def test_the_declaration_shape_is_the_one_a_completions_request_expects(self):
        for entry in tool_registry.tool_definitions():
            self.assertEqual(entry["type"], "function")
            self.assertIn("function", entry)
            self.assertTrue(entry["function"]["name"])

    def test_section_edit_is_the_declared_context_dependent_tool(self):
        """The filtering has one real subject.

        ``section_edit`` behaves as defined by the render's domain and prompt,
        which arrive on the completions body rather than in the tool arguments,
        so it is declared ``requires_context``. None of the repository or git
        tools sets it: they need a tree, not render config, and the repository
        is a model-supplied argument.
        """
        self.assertEqual(
            tool_registry.context_dependent_names(), [tool_registry.SECTION_EDIT]
        )
        schema = tool_registry.lookup(tool_registry.SECTION_EDIT)
        self.assertTrue(schema["requires_context"])
        for name in TREE_TOOLS:
            if name == tool_registry.SECTION_EDIT:
                continue
            self.assertFalse(tool_registry.requires_context(name))

    def test_the_context_dependent_tool_is_the_only_thing_filtering_removes(self):
        """An unbound request loses exactly it; a bound one loses nothing."""
        without = runnable_tool_names(None)
        self.assertNotIn(tool_registry.SECTION_EDIT, without)
        self.assertEqual(without, list(NO_CONTEXT_TOOLS))

        with_context = runnable_tool_names({"domain": {}, "prompt": {}})
        self.assertEqual(with_context, list(tool_registry.TOOL_SCHEMAS))

    def test_a_context_dependent_declaration_is_filtered_only_when_no_context_is_bound(self):
        """The registry is cleared here so the claim is about the marker alone."""
        declared = {
            "doc_edit": {
                "name": "doc_edit",
                "description": "needs a resolved domain and prompt",
                "parameters": {"type": "object", "properties": {}},
                "requires_context": True,
            }
        }
        with mock.patch.dict(tool_registry.TOOL_SCHEMAS, declared, clear=True):
            self.assertEqual(tool_registry.context_dependent_names(), ["doc_edit"])
            self.assertEqual(runnable_tool_names(None), [])
            self.assertEqual(runnable_tool_names({"domain": {}}), ["doc_edit"])

    def test_an_undeclared_name_is_not_refused_on_context_grounds(self):
        self.assertFalse(tool_registry.requires_context("no_such_tool"))

    def test_the_definitions_can_be_restricted_by_name(self):
        restricted = tool_registry.tool_definitions([tool_registry.SHOW])
        self.assertEqual(
            [entry["function"]["name"] for entry in restricted], [tool_registry.SHOW]
        )

    def test_lookup_resolves_a_declared_name_and_refuses_an_unknown_one(self):
        self.assertIsNotNone(tool_registry.lookup(tool_registry.SHOW))
        self.assertIsNotNone(tool_registry.lookup(tool_registry.REPO_LIST))
        self.assertIsNone(tool_registry.lookup("hello_world"))
        self.assertIsNone(tool_registry.lookup("no_such_tool"))

    def test_the_registry_imports_without_python_mcp(self):
        # The registry is pure data; python-mcp is imported inside build_server.
        with mock.patch.dict("sys.modules", {"mcp": None, "mcp.server": None}):
            names = [
                entry["function"]["name"] for entry in tool_registry.tool_definitions()
            ]
            self.assertIn(tool_registry.SHOW, names)
            self.assertIn(tool_registry.REPO_LIST, names)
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
                "mcp.server": server_pkg,
                "mcp.server.mcpserver": None,
            },
        ):
            self.assertFalse(mcp_hello.python_mcp_available())

    @unittest.skipUnless(
        mcp_hello.python_mcp_available(),
        "python-mcp is not importable in this environment",
    )
    def test_the_installed_package_exposes_the_symbol_the_constructor_imports(self):
        """The stub proves the path; this proves the package is really there."""
        import mcp.server.mcpserver as probed

        self.assertTrue(hasattr(probed, "MCPServer"))


class TestDeclarationAgreement(unittest.TestCase):
    """The hand-written schema and the signature-derived one, tool by tool.

    ``build_server`` registers via ``server.tool()``, which derives the wire
    schema from the function signature; ``TOOL_SCHEMAS`` is hand-written. For a
    tool with no arguments the two cannot disagree. For the five that take a
    repository — and for the two carrying an optional argument — they can, so
    agreement is asserted rather than assumed.
    """

    IMPLEMENTATIONS = {
        tool_registry.SHOW: mcp_hello.show,
        tool_registry.SECTION_EDIT: mcp_hello.section_edit,
        tool_registry.REPO_LIST: mcp_hello.get_repos,
        tool_registry.GIT_STATUS: mcp_hello.git_status,
        tool_registry.GIT_DIFF: mcp_hello.git_diff,
        tool_registry.GIT_BRANCHES: mcp_hello.git_branches,
        tool_registry.GIT_CAN_MERGE: mcp_hello.git_can_merge,
        tool_registry.GIT_CAN_REBASE: mcp_hello.git_can_rebase,
    }

    def test_every_declared_tool_has_an_implementation(self):
        self.assertEqual(
            sorted(self.IMPLEMENTATIONS), sorted(tool_registry.TOOL_SCHEMAS)
        )

    def test_the_arguments_agree_with_the_signatures(self):
        for name, fn in self.IMPLEMENTATIONS.items():
            with self.subTest(tool=name):
                declared = tool_registry.lookup(name)["parameters"]
                derived = _derived_schema(fn)

                # Properties are compared as a dict: the argument names and
                # their types are the claim, and dict equality does not care
                # what order either side lists them in.
                self.assertEqual(
                    {
                        key: spec["type"]
                        for key, spec in declared["properties"].items()
                    },
                    derived["properties"],
                )

                # ``required`` is a set in JSON Schema, not an ordered list, so
                # both sides are sorted. This is not a formality the two sides
                # happen to agree on: the declaration lists ``show`` as
                # [repo_name, path] and ``section_edit`` as [doc_name,
                # section_header, content], while a signature-derived list is in
                # signature order. Sorting one side and not the other compares
                # two orderings and fails on tools that agree completely.
                self.assertEqual(
                    sorted(declared.get("required", [])),
                    sorted(derived["required"]),
                )

    def test_get_repos_takes_nothing(self):
        self.assertEqual(_derived_schema(mcp_hello.get_repos), {
            "properties": {},
            "required": [],
        })

    def test_git_status_cannot_be_called_with_a_ref(self):
        """The declaration and the signature refuse it independently.

        The wire schema has no ``ref`` and rejects unknown keys, so the box is
        told not to send one. A model that sends one anyway is refused by the
        call itself, which ``MCPClient`` absorbs into a failed result rather
        than losing the turn.
        """
        self.assertNotIn("ref", inspect.signature(mcp_hello.git_status).parameters)

        mcp_hello.bind_disk_adapter(_FakeAdapter())
        result = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(_FakeAdapter()))
        ).call(
            tool_registry.GIT_STATUS, {"repo_name": "alpha", "ref": "main"}
        )
        self.assertFalse(result.ok)
        self.assertIn("ref", result.error)

    def test_the_two_optional_arguments_are_absent_from_both_sides(self):
        self.assertNotIn(
            "patch", _derived_schema(mcp_hello.git_diff)["required"]
        )
        self.assertIn("patch", _derived_schema(mcp_hello.git_diff)["properties"])
        # prefix is Optional[str]: the type survives even though it is optional.
        self.assertEqual(
            _derived_schema(mcp_hello.git_branches)["properties"]["prefix"], "string"
        )


class TestGitTools(_StubbedReader):
    """The five readers over a patched ``GitCliReader``.

    What is asserted is ours and not the reader's: that an unknown repository is
    refused by name, that a decline reaches the model, that a reading is capped,
    and that a refusal is a string rather than a raise.
    """

    def test_an_unknown_repository_is_refused_by_name_and_the_known_ones_listed(self):
        result = mcp_hello.git_status("no_such_repo")
        self.assertIn("no_such_repo", result)
        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        # Refused before git was consulted at all.
        self.assertEqual(self.roots, [])

    def test_an_empty_repository_name_is_refused_by_name(self):
        self.assertIn("repo_name", mcp_hello.git_status(""))
        self.assertIn("repo_name", mcp_hello.git_diff("  ", "main", "dev"))

    def test_no_bound_adapter_refuses_rather_than_falling_back(self):
        mcp_hello.bind_disk_adapter(None)
        result = mcp_hello.git_status("alpha")
        self.assertIn("no disk adapter", result)

    def test_the_reader_is_constructed_from_the_resolved_project_root(self):
        mcp_hello.git_status("alpha")
        self.assertEqual(len(self.roots), 1)

    def test_git_status_reports_the_checkout_and_says_no_ref_selects_it(self):
        result = mcp_hello.git_status("alpha")
        self.assertIn("branch: dev", result)
        self.assertIn("dirty: yes", result)
        self.assertIn("dev_ahead: 2", result)
        self.assertIn("dev_behind: 1", result)
        self.assertIn("changed_files: a.txt, b.txt", result)
        self.assertIn("untracked_files: c.txt", result)
        self.assertIn("no ref argument selects it", result)
        self.assertIn("</git_status>", result)

    def test_git_diff_echoes_the_refs_the_caller_supplied(self):
        result = mcp_hello.git_diff("alpha", "main", "dev")
        self.assertIn("base: main", result)
        self.assertIn("target: dev", result)
        # Not requested by default, and the output says so rather than omitting
        # the field silently.
        self.assertIn("not requested", result)
        self.assertNotIn("line one", result)

    def test_git_diff_returns_the_patch_body_when_asked(self):
        result = mcp_hello.git_diff("alpha", "main", "dev", patch=True)
        self.assertIn("line one", result)
        self.assertIn("line two", result)
        self.assertNotIn("not requested", result)

    def test_a_patch_over_the_line_cap_is_stated_as_truncated(self):
        """An uncapped patch is a context blow-up, not a useful answer."""
        long_patch = "\n".join(f"line {index}" for index in range(1, 501))

        class _Patching(_FakeReader):
            def diff(self, base, target, include_patch=False):
                return DiffReport(
                    base=base, target=target, files=("a.txt",), patch=long_patch
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Patching):
            result = mcp_hello.git_diff(
                "alpha", "main", "dev", patch=True
            )

        shown = result.split("patch:\n", 1)[1]
        lines = shown.splitlines()
        self.assertEqual(lines[0], "line 1")
        self.assertIn(f"line {mcp_hello.MAX_PATCH_LINES}", lines)
        # Stated, not applied silently.
        self.assertIn("patch truncated", result)
        self.assertIn(str(500 - mcp_hello.MAX_PATCH_LINES), result)
        self.assertIn("of 500 lines omitted", result)

    def test_a_list_of_paths_over_the_cap_is_stated_as_truncated(self):
        many = tuple(f"file_{index}.txt" for index in range(80))

        class _Listing(_FakeReader):
            def diff(self, base, target, include_patch=False):
                return DiffReport(base=base, target=target, files=many)

        with mock.patch.object(mcp_hello, "GitCliReader", _Listing):
            result = mcp_hello.git_diff("alpha", "main", "dev")

        self.assertIn("… and 20 more", result)
        self.assertEqual(mcp_hello.MAX_LISTED_FILES, 60)

    def test_git_branches_passes_the_prefix_as_a_filter(self):
        seen: list[tuple] = []

        class _Recording(_FakeReader):
            def list_branches(self, prefix=None):
                seen.append(prefix)
                return super().list_branches(prefix)

        with mock.patch.object(mcp_hello, "GitCliReader", _Recording):
            mcp_hello.git_branches("alpha", prefix="dev")
            mcp_hello.git_branches("alpha")

        self.assertEqual(seen, ["dev", None])

    def test_a_git_error_reaches_the_model_as_a_string_naming_the_repository(self):
        class _Refusing(_FakeReader):
            def status(self):
                raise GitOpsError(f"'{self.root}' is not a git repository")

        with mock.patch.object(mcp_hello, "GitCliReader", _Refusing):
            result = mcp_hello.git_status("alpha")

        self.assertIsInstance(result, str)
        self.assertIn("not a git repository", result)
        self.assertIn("alpha", result)

    def test_a_hint_on_a_refusal_is_not_dropped(self):
        """The hint is where 'not determined' is distinguished from 'clean'."""

        class _Hinting(_FakeReader):
            def can_merge(self, child, parent):
                raise GitOpsError(
                    "ref 'feature' does not resolve to a commit",
                    hint="the ref may not exist in this repository",
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Hinting):
            result = mcp_hello.git_can_merge("alpha", "feature", "main")

        self.assertIn("does not resolve", result)
        self.assertIn("the ref may not exist in this repository", result)

    def test_can_rebase_surfaces_its_decline_on_every_call(self):
        """It declines unconditionally, and the decline must reach the model."""
        result = mcp_hello.git_can_rebase("alpha", "dev", "main")

        self.assertIn("rebase conflict prediction was not attempted", result)
        self.assertIn("applies nothing", result)
        # can_apply is true on every return path, so it cannot stand alone.
        self.assertIn("recommendation, not a guarantee", result)
        self.assertIn("</git_can_rebase>", result)

    def test_an_empty_conflicting_list_beside_a_hint_is_never_clean(self):
        class _Unsimulated(_FakeReader):
            def can_merge(self, child, parent):
                return PreflightReport(
                    can_apply=True,
                    overlapping_files=("a.txt",),
                    hint="conflicts were not simulated",
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Unsimulated):
            result = mcp_hello.git_can_merge("alpha", "dev", "main")

        self.assertIn("not determined", result)
        self.assertIn("not a clean result", result)
        self.assertIn("conflicts were not simulated", result)
        self.assertNotIn("conflicting_files: (none predicted", result)

    def test_a_predicted_conflict_is_listed_rather_than_dismissed(self):
        result = mcp_hello.git_can_merge("alpha", "dev", "main")
        self.assertIn("conflicting_files: a.txt", result)
        self.assertIn("overlapping_files: a.txt", result)

    def test_a_missing_ref_argument_is_refused_by_name(self):
        self.assertIn("child", mcp_hello.git_can_merge("alpha", "", "main"))
        self.assertIn("parent", mcp_hello.git_can_merge("alpha", "dev", "  "))
        # base is valid here and target is the empty one, so the refusal names
        # target — the argument that failed, not the first one in the signature.
        self.assertIn("target", mcp_hello.git_diff("alpha", "main", ""))
        self.assertIn("base", mcp_hello.git_diff("alpha", "", "dev"))

    def test_a_non_boolean_patch_is_refused_rather_than_truthed(self):
        self.assertIn("boolean", mcp_hello.git_diff("alpha", "main", "dev", patch="yes"))

    def test_the_five_readers_reach_the_model_through_the_client(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())
        client = MCPClient(handle.channel)
        result = client.call(tool_registry.GIT_STATUS, {"repo_name": "alpha"})
        self.assertTrue(result.ok)
        # A formatted string passes through as_tool_content untouched.
        self.assertIn("branch: dev", result.as_tool_content())

    def test_a_refusal_is_not_an_exception_so_the_turn_continues(self):
        client = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(_FakeAdapter()))
        )
        result = client.call(tool_registry.GIT_STATUS, {"repo_name": "nope"})
        self.assertTrue(result.ok)
        self.assertIn("nope", result.as_tool_content())


class TestRepoList(_StubbedReader):

    def test_every_project_is_listed_with_its_branch(self):
        result = mcp_hello.get_repos()
        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        self.assertIn("branch: dev", result)
        self.assertIn("<get_repos>", result)

    def test_a_directory_that_is_not_a_repository_is_reported_not_refused(self):
        class _NotAGitRepo(_FakeReader):
            def status(self):
                raise GitOpsError(f"'{self.root}' is not a git repository")

        with mock.patch.object(mcp_hello, "GitCliReader", _NotAGitRepo):
            result = mcp_hello.get_repos()

        # Both entries still appear: one unusable repository does not fail the
        # list, because hiding it would hide the thing the caller needs.
        self.assertIn("alpha", result)
        self.assertIn("beta", result)
        self.assertIn("not a git repository", result)

    def test_a_repository_whose_root_cannot_be_resolved_does_not_fail_the_list(self):
        class _BrokenAdapter(_FakeAdapter):
            def get_project_root(self, repo_name: str) -> str:
                if repo_name == "beta":
                    raise OSError("no such directory")
                return f"/tmp/{repo_name}"

        mcp_hello.bind_disk_adapter(_BrokenAdapter())
        result = mcp_hello.get_repos()
        self.assertIn("alpha", result)
        self.assertIn("could not be resolved", result)

    def test_a_detached_head_is_stated_rather_than_blank(self):
        class _Detached(_FakeReader):
            def status(self):
                return RepoStatus(
                    current_branch=None,
                    is_dirty=False,
                    has_main=True,
                    has_dev=False,
                    main_sha="a" * 40,
                    dev_sha=None,
                    dev_ahead=0,
                    dev_behind=0,
                )

        with mock.patch.object(mcp_hello, "GitCliReader", _Detached):
            result = mcp_hello.get_repos()
        self.assertIn("(detached head)", result)

    def test_an_empty_projects_root_is_a_stated_empty_list(self):
        class _EmptyAdapter:
            def get_project_directories(self) -> list[str]:
                return []

        mcp_hello.bind_disk_adapter(_EmptyAdapter())
        result = mcp_hello.get_repos()
        self.assertIn("(none)", result)

    def test_no_bound_adapter_is_a_refusal_not_an_empty_list(self):
        mcp_hello.bind_disk_adapter(None)
        result = mcp_hello.get_repos()
        self.assertIn("no disk adapter", result)


class TestShowTool(unittest.TestCase):
    """``show``, over a real tree read through the real adapter."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.projects_root = root / "projects"
        self.asset_root = root / "assets"
        (self.projects_root / "alpha" / "notes").mkdir(parents=True)
        (self.projects_root / "beta").mkdir(parents=True)
        self.asset_root.mkdir(parents=True)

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
        self.assertIn("alpha", result["error"])
        self.assertIn("beta", result["error"])

    def test_a_path_escaping_the_projects_root_is_refused(self):
        result = mcp_hello.show("alpha", "../outside.txt")
        self.assertEqual(result["status"], "error")
        self.assertIn("..", result["error"])
        self.assertNotIn("content", result)

    def test_resolution_never_happens_for_an_escaping_path(self):
        """Refused before the read, not after it."""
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
        handle = mcp_hello.build_channel_handle(self.adapter)
        client = MCPClient(handle.channel)
        result = client.call("show", {"repo_name": "beta", "path": "only.txt"})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["content"], "beta only")

    def test_a_refusal_is_not_an_exception_so_the_turn_continues(self):
        client = MCPClient(
            mcp_hello.InProcessChannel(mcp_hello.build_dispatch(self.adapter))
        )
        result = client.call("show", {"repo_name": "alpha", "path": "../outside.txt"})
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["status"], "error")

    def test_get_repos_over_the_real_tree_lists_the_real_repositories(self):
        result = mcp_hello.get_repos()
        self.assertIn("alpha", result)
        self.assertIn("beta", result)


class TestToolSetAgreement(unittest.TestCase):
    """The endpoint and the proxy must serve the same tools."""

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

    def test_without_an_adapter_the_channel_serves_nothing(self):
        """Every declared tool needs a tree, so the set is empty — not one tool.

        This is the claim the boot log depends on: ``clank-server`` returns no
        handle in this case rather than a handle whose channel serves nothing.
        """
        mcp_hello.bind_disk_adapter(None)
        self.assertEqual(_registered_tool_names(), [])
        self.assertEqual(sorted(mcp_hello.build_dispatch()), [])
        self.assertEqual(mcp_hello.active_tools(), [])

    def test_an_unbound_channel_raises_on_every_declared_name(self):
        mcp_hello.bind_disk_adapter(None)
        channel = mcp_hello.InProcessChannel()
        for name in tool_registry.TOOL_SCHEMAS:
            self.assertRaises(KeyError, channel.call_tool, name, {})

    def test_a_context_dependent_tool_is_still_registered_process_wide(self):
        """``active_tools`` is process-level; request context is per-request."""
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        self.assertIn(tool_registry.SECTION_EDIT, [name for name, _fn in mcp_hello.active_tools()])
        self.assertEqual(
            sorted(_registered_tool_names()),
            sorted(tool_registry.TOOL_SCHEMAS),
        )

    def test_tool_is_used_as_a_decorator_factory(self):
        """The registration line, asserted through the real ``build_server``."""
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

        mcp_hello.bind_disk_adapter(_FakeAdapter())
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
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        self.assertIsNotNone(mcp_hello.build_server())


class TestChannelOnlyHandle(unittest.TestCase):
    """The handle shape that carries a channel and no transport.

    ``build_dispatch`` and the tool implementations import no MCP library, so a
    library or port failure must cost the endpoint, not the tool.
    """

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_the_channel_runs_the_tool_with_no_server_and_no_transport(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())

        self.assertIsNone(handle.server)
        self.assertIsNone(handle.uvicorn_server)
        self.assertIsNone(handle.thread)
        self.assertFalse(handle.running)
        self.assertFalse(handle.has_endpoint)
        self.assertIsNone(handle.url)

        with mock.patch.object(mcp_hello, "GitCliReader", _FakeReader):
            result = MCPClient(handle.channel).call(
                tool_registry.GIT_STATUS, {"repo_name": "alpha"}
            )
        self.assertTrue(result.ok)
        self.assertIn("branch: dev", result.as_tool_content())

    def test_a_handle_built_without_an_adapter_carries_no_tool(self):
        mcp_hello.bind_disk_adapter(None)
        handle = mcp_hello.build_channel_handle()
        self.assertFalse(handle.has_endpoint)
        self.assertRaises(KeyError, handle.channel.call_tool, tool_registry.SHOW, {})

    def test_stop_and_running_are_safe_with_nothing_to_stop(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())
        handle.stop()
        handle.stop()
        self.assertFalse(handle.running)

    def test_the_channel_only_handle_serves_the_proxy_end_to_end(self):
        handle = mcp_hello.build_channel_handle(_FakeAdapter())
        controller = _controller(handle.channel)
        self.assertTrue(controller.tool_channel_active)

        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch.object(mcp_hello, "GitCliReader", _FakeReader), mock.patch(
            "urllib.request.urlopen", side_effect=responses
        ):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )

            # Read inside the ``with``: the switch lands on the first frame, so
            # this read is what runs the tool and issues the second box request.
            self.assertEqual(status, 200)
            self.assertIn("done", _emitted_text(stream))


class TestTransportFailureKeepsTheChannel(unittest.TestCase):

    def tearDown(self):
        self.addCleanup(mcp_hello.bind_disk_adapter, mcp_hello.get_disk_adapter())

    def test_a_transport_that_fails_to_start_still_yields_a_working_channel(self):
        """The failure must originate in the transport, not in build_server.

        ``_start_mcp_server`` calls ``build_server()`` first, so patching only
        ``start_streamable_http`` leaves a live build in front of it.
        ``build_server`` is stubbed here so the patched transport fails.
        """
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(_FakeAdapter())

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
            handle = clank_server._start_mcp_server(_FakeAdapter())

        build.assert_called_once()
        serve.assert_called_once()
        self.assertEqual(len(served_with), 1)

        self.assertIsNotNone(handle)
        self.assertFalse(handle.has_endpoint)
        self.assertFalse(handle.running)
        self.assertIsNone(handle.server)

        with mock.patch.object(mcp_hello, "GitCliReader", _FakeReader):
            result = MCPClient(handle.channel).call(
                tool_registry.GIT_STATUS, {"repo_name": "alpha"}
            )
        self.assertTrue(result.ok)

    def test_a_server_build_failure_also_falls_back_to_the_channel(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(_FakeAdapter())

        with mock.patch.object(
            mcp_hello, "build_server", side_effect=ImportError("no such symbol")
        ) as build, mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            handle = clank_server._start_mcp_server(_FakeAdapter())

        build.assert_called_once()
        serve.assert_not_called()

        self.assertIsNotNone(handle)
        self.assertFalse(handle.has_endpoint)

    def test_no_handle_only_when_even_the_channel_cannot_be_built(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(_FakeAdapter())

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ), mock.patch.object(
            mcp_hello, "start_streamable_http", side_effect=OSError("port taken")
        ), mock.patch.object(
            mcp_hello, "build_channel_handle", side_effect=RuntimeError("no dispatch")
        ):
            handle = clank_server._start_mcp_server(_FakeAdapter())

        self.assertIsNone(handle)

    def test_a_missing_adapter_returns_no_handle_rather_than_an_empty_one(self):
        """The no-adapter branch returns None, so proxy_gpu sends the body as is.

        A handle would be one whose channel serves nothing, which reads as a
        working channel to anything gating on the handle.
        """
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(None)

        with mock.patch.object(mcp_hello, "build_server") as build:
            handle = clank_server._start_mcp_server(None)

        # Nothing was built at all: there is no endpoint to lose either.
        build.assert_not_called()
        self.assertIsNone(handle)

    def test_the_missing_adapter_log_names_the_tool_set_that_is_absent(self):
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(None)

        log = io.StringIO()
        with mock.patch.object(sys, "stdout", log):
            clank_server._start_mcp_server(None)

        text = log.getvalue()
        for name in (
            "show",
            "section_edit",
            "get_repos",
            "git_status",
            "git_diff",
            "git_branches",
            "git_can_merge",
            "git_can_rebase",
        ):
            self.assertIn(name, text)
        # And it must not claim any tool is still served.
        self.assertNotIn("'hello_world' only", text)

    def test_the_disk_adapter_is_handed_to_the_channel_that_is_served(self):
        """Both handle routes receive the adapter, so neither drops the tools."""
        clank_server = _clank_server_module()
        mcp_hello.bind_disk_adapter(None)
        adapter = _FakeAdapter()

        with mock.patch.object(
            mcp_hello, "build_server", return_value=SimpleNamespace(name="stub")
        ), mock.patch.object(
            mcp_hello, "start_streamable_http"
        ) as serve:
            serve.return_value = mcp_hello.ServerHandle.channel_only()
            handle = clank_server._start_mcp_server(adapter)

        self.assertIs(mcp_hello.get_disk_adapter(), adapter)
        self.assertIn(tool_registry.SHOW, mcp_hello.build_dispatch())

        mcp_hello.bind_disk_adapter(None)
        with mock.patch.object(
            mcp_hello, "build_server", side_effect=OSError("no library")
        ), mock.patch.object(
            mcp_hello, "build_channel_handle", wraps=mcp_hello.build_channel_handle
        ) as build_handle:
            clank_server._start_mcp_server(adapter)

        build_handle.assert_called_once_with(disk_adapter=adapter)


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
            runnable_tool_names(None),
        )

    def test_a_context_dependent_tool_is_not_advertised_without_context(self):
        """And is advertised once one is bound.

        The two halves are one claim: filtering that dropped the tool
        unconditionally would pass the first assertion and still be wrong.

        The bound expectation is the declaration order rather than a hand-built
        list, because ``section_edit`` is declared second and not last: the
        filtering preserves registry order, so restating the order here would be
        a second guess at ``TOOL_SCHEMAS`` rather than a claim about filtering.
        """
        declared = {
            "doc_edit": {
                "name": "doc_edit",
                "description": "needs the render's domain and prompt",
                "parameters": {"type": "object", "properties": {}},
                "requires_context": True,
            }
        }
        body = {
            "messages": [{"role": "user", "content": "hi"}],
            "domain": {"domain": "d"},
            "prompt": {"prompt": "p"},
        }
        unbound = list(NO_CONTEXT_TOOLS)

        with mock.patch.dict(tool_registry.TOOL_SCHEMAS, declared):
            without = _controller(_StubChannel())
            with mock.patch("urllib.request.urlopen") as open_box:
                open_box.return_value = _StubSSE([_content_frame("ok")])
                with _recording_context_channel():
                    without.proxy_gpu(body, "/v1/chat/completions")
            self.assertEqual(
                [entry["function"]["name"] for entry in _body_of(open_box, 0)["tools"]],
                unbound,
            )

            with_context = _controller(_StubChannel(), ingestion=_StubIngestion())
            with mock.patch("urllib.request.urlopen") as open_box:
                open_box.return_value = _StubSSE([_content_frame("ok")])
                with _recording_context_channel():
                    with_context.proxy_gpu(body, "/v1/chat/completions")
            self.assertEqual(
                [entry["function"]["name"] for entry in _body_of(open_box, 0)["tools"]],
                list(tool_registry.TOOL_SCHEMAS),
            )

    def test_every_mode_path_injects_too(self):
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

        The registry is populated in exactly this case, so anything gating on
        its contents would advertise a tool nothing could run.
        """
        self.assertFalse(tool_registry.is_empty())
        declared = [
            entry["function"]["name"] for entry in tool_registry.tool_definitions()
        ]
        self.assertIn(tool_registry.SHOW, declared)
        self.assertIn(tool_registry.REPO_LIST, declared)
        self.assertNotIn("hello_world", declared)

        controller = _controller()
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
        controller = _controller()
        with mock.patch("urllib.request.urlopen") as open_box:
            controller._open_box("/v1/chat/completions", {"messages": []})

        open_box.assert_called_once()
        self.assertEqual(
            open_box.call_args.kwargs.get("timeout"), BOX_TIMEOUT_SECONDS
        )


class TestRequestContextOnTheCompletionsPath(unittest.TestCase):

    def test_a_completions_request_carrying_the_three_keys_reaches_tool_dispatch(self):
        channel = _StubChannel()
        ingestion = _StubIngestion(("alpha", {"domain": "d"}, {"prompt": "p"}))
        controller = _controller(channel, ingestion=ingestion)

        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            with _recording_context_channel():
                _status, _ctype, stream = controller.proxy_gpu(
                    {
                        "messages": [{"role": "user", "content": "hi"}],
                        "repo_name": "alpha",
                        "domain": {"domain": "d"},
                        "prompt": {"prompt": "p"},
                    },
                    "/v1/chat/completions",
                )
                _everything(stream)

        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])
        self.assertEqual(len(ingestion.requested), 1)
        self.assertEqual(
            sorted(ingestion.requested[0]),
            ["domain", "messages", "prompt", "repo_name"],
        )
        self.assertEqual(
            _bound_contexts(),
            [{"repo_name": "alpha", "domain": {"domain": "d"}, "prompt": {"prompt": "p"}}],
        )

    def test_the_context_keys_are_absent_from_the_body_the_box_receives(self):
        """On the first call and on the tool-round continuation."""
        controller = _controller(_StubChannel())
        body = {
            "messages": [{"role": "user", "content": "hi"}],
            "repo_name": "alpha",
            "domain": {"domain": "d"},
            "prompt": {"prompt": "p"},
        }
        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            _status, _ctype, stream = controller.proxy_gpu(body, "/v1/chat/completions")
            _everything(stream)

        self.assertEqual(open_box.call_count, 2)
        for index in (0, 1):
            with self.subTest(request=index):
                sent = _body_of(open_box, index)
                for key in ("repo_name", "domain", "prompt"):
                    self.assertNotIn(key, sent)
                self.assertIn("messages", sent)

    def test_a_domain_without_a_prompt_degrades_to_no_context_and_still_answers(self):
        channel = _StubChannel()
        ingestion = _StubIngestion()
        controller = _controller(channel, ingestion=ingestion)

        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            with _recording_context_channel():
                status, _ctype, stream = controller.proxy_gpu(
                    {
                        "messages": [{"role": "user", "content": "hi"}],
                        "domain": {"domain": "d"},
                    },
                    "/v1/chat/completions",
                )
                text = _emitted_text(stream)

        self.assertEqual(status, 200)
        self.assertIn("done", text)
        self.assertEqual(ingestion.requested, [])
        self.assertEqual(_bound_contexts(), [{}])
        self.assertNotIn("domain", _body_of(open_box, 0))

    def test_an_unparseable_domain_degrades_rather_than_returning_500(self):
        channel = _StubChannel()
        ingestion = _StubIngestion(raises=ValueError("Domain/prompt parse failed: [...]"))
        controller = _controller(channel, ingestion=ingestion)

        responses = [_StubSSE([_content_frame("answered anyway")])]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            with _recording_context_channel():
                status, _ctype, stream = controller.proxy_gpu(
                    {
                        "messages": [{"role": "user", "content": "hi"}],
                        "domain": "not a dict",
                        "prompt": {"prompt": "p"},
                    },
                    "/v1/chat/completions",
                )
                text = _emitted_text(stream)

        self.assertEqual(status, 200)
        self.assertIn("answered anyway", text)
        self.assertEqual(len(ingestion.requested), 1)
        self.assertEqual(_bound_contexts(), [{}])

    def test_a_body_with_no_context_behaves_as_it_did(self):
        controller = _controller(_StubChannel(), ingestion=_StubIngestion())
        body = {"messages": [{"role": "user", "content": "hi"}], "stream": True}

        with mock.patch("urllib.request.urlopen") as open_box:
            open_box.return_value = _StubSSE([_content_frame("ok")])
            with _recording_context_channel():
                status, _ctype, _stream = controller.proxy_gpu(body, "/v1/chat/completions")

        self.assertEqual(status, 200)
        self.assertEqual(_body_of(open_box, 0), {**body, "tools": _injected_declarations()})
        self.assertIsNone(controller._resolve_context(body))
        self.assertEqual(_bound_contexts(), [{}])

    def test_a_non_dict_body_never_reaches_ingestion(self):
        controller = _controller(_StubChannel(), ingestion=_StubIngestion())
        self.assertIsNone(controller._resolve_context(None))
        self.assertIsNone(controller._resolve_context("no"))

    def test_no_ingestion_collaborator_degrades_to_no_context(self):
        controller = _controller(_StubChannel())
        self.assertIsNone(
            controller._resolve_context({"domain": {"d": 1}, "prompt": {"p": 1}})
        )

    def test_the_context_never_becomes_part_of_the_tool_arguments(self):
        """The model's arguments and the request's config stay separate.

        An injected argument the model never supplied would be refused by
        ``additionalProperties: false`` — which every git tool sets.
        """
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            with _recording_context_channel():
                _status, _ctype, stream = controller.proxy_gpu(
                    {
                        "messages": [{"role": "user", "content": "hi"}],
                        "repo_name": "alpha",
                        "domain": {"domain": "d"},
                        "prompt": {"prompt": "p"},
                    },
                    "/v1/chat/completions",
                )
                _everything(stream)

        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])

    def test_the_published_context_is_reset_after_the_call(self):
        """A binding must not outlive the delegation."""
        from backend.tooling import request_context

        channel = _StubChannel()
        wrapper = controller_module._ContextBoundChannel(channel, {"domain": {"d": 1}})

        self.assertIsNone(request_context.current())
        wrapper.call_tool(SIMPLE_TOOL, {})
        self.assertIsNone(request_context.current())

    def test_the_published_context_is_reset_when_the_tool_raises(self):
        from backend.tooling import request_context

        def explode(name, arguments):
            raise RuntimeError("transport down")

        wrapper = controller_module._ContextBoundChannel(
            SimpleNamespace(call_tool=explode), {"domain": {"d": 1}}
        )
        with self.assertRaises(RuntimeError):
            wrapper.call_tool(tool_registry.SECTION_EDIT, {})
        self.assertIsNone(request_context.current())


class TestAbsentServerIsSurvivable(unittest.TestCase):

    def test_an_unavailable_server_yields_an_unmodified_body(self):
        controller = _controller()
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
        result = MCPClient(None).call(SIMPLE_TOOL, {})
        self.assertFalse(result.ok)
        self.assertIn("no MCP server handle", result.error)

    def test_an_undeclared_tool_is_refused_by_the_client(self):
        result = MCPClient(_StubChannel()).call("hello_world", {})
        self.assertFalse(result.ok)
        self.assertIn("hello_world", result.error)

    def test_an_unknown_tool_name_yields_a_failed_result_rather_than_raising(self):
        mcp_hello.bind_disk_adapter(_FakeAdapter())
        handle = mcp_hello.build_channel_handle()
        self.assertRaises(KeyError, handle.channel.call_tool, "no_such_tool", {})

        result = MCPClient(handle.channel).call("no_such_tool", {})
        self.assertFalse(result.ok)
        self.assertIn("no_such_tool", result.error)
        self.assertIn("failed", result.as_tool_content())


class TestLazyBuffering(unittest.TestCase):
    """Buffering follows the response, not the handle."""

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
        self.assertNotIsInstance(stream, BufferedStream)

        first = stream.read(1024)
        self.assertIn(b"one", first)
        second = stream.read(1024)
        self.assertIn(b"two", second)
        third = stream.read(1024)
        self.assertIn(b"three", third)

        self.assertGreaterEqual(responses[0].reads, 3)
        self.assertEqual(channel.calls, [])

    def test_a_turn_whose_first_delta_carries_a_tool_call_buffers_from_that_delta(self):
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("final answer")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            text = _everything(stream).decode("utf-8")

        self.assertEqual(status, 200)
        self.assertEqual(open_box.call_count, 2)
        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])
        self.assertIn("final answer", text)

        frames = _frames_in(text)
        calls = _deltas(frames, "tool_calls")
        self.assertEqual([call["function"]["name"] for call in calls], [SIMPLE_TOOL])
        self.assertEqual(
            [result["tool_call_id"] for result in _deltas(frames, "tool_results")],
            ["call_1"],
        )
        self.assertEqual(_display_text(frames), "final answer")

    def test_text_before_a_tool_call_is_streamed_and_the_answer_appended(self):
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )

            relayed = stream.read(1024)
            self.assertIn(b"checking", relayed)
            self.assertNotIn(b"call_1", relayed)

            frames = _frames_in(_everything(stream))

        self.assertEqual(status, 200)
        self.assertEqual(_display_text(frames), "done")
        self.assertNotIn("checking", _display_text(frames))
        self.assertIn("checking", _entry_content(frames))
        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])

    def test_the_relayed_prelude_reaches_the_model_with_the_assistant_message(self):
        channel = _StubChannel()
        controller = _controller(channel)
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            _everything(stream)

        self.assertEqual(open_box.call_count, 2)
        second = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertIn("checking", second["messages"][1]["content"])

    def test_a_pure_text_turn_relays_the_box_frames_unchanged(self):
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
    """The relay must not depend on the transport's chunk boundaries."""

    def test_a_tool_call_frame_split_across_two_reads_is_still_detected(self):
        channel = _StubChannel()
        controller = _controller(channel)

        first = _MisalignedSSE([_tool_frame("call_1")], slice_size=5)
        responses = [first, _StubSSE([_content_frame("final answer")])]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            text = _everything(stream).decode("utf-8")

        self.assertEqual(status, 200)
        self.assertGreater(first.reads, 1)

        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])
        self.assertEqual(open_box.call_count, 2)
        self.assertIn("final answer", text)

        frames = _frames_in(text)
        calls = _deltas(frames, "tool_calls")
        self.assertEqual([call["id"] for call in calls], ["call_1"])
        self.assertEqual([call["function"]["name"] for call in calls], [SIMPLE_TOOL])
        self.assertEqual(
            [result["tool_call_id"] for result in _deltas(frames, "tool_results")],
            ["call_1"],
        )
        self.assertEqual(_display_text(frames), "final answer")

    def test_a_split_prelude_and_tool_call_reaches_the_model_once(self):
        channel = _StubChannel()
        controller = _controller(channel)

        responses = [
            _MisalignedSSE(
                [_content_frame("checking "), _tool_frame("call_1")],
                slice_size=7,
            ),
            _StubSSE([_content_frame("done")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            everything = _everything(stream)

        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])

        second = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        self.assertEqual(second["messages"][1]["content"], "checking ")

        frames = _frames_in(everything)
        self.assertEqual(_display_text(frames), "checking done")
        self.assertIn("checking", _entry_content(frames))

    def test_a_pure_text_turn_survives_a_boundary_with_no_terminator_yet(self):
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
        self.assertNotIn(b"", reads)


class TestContinuationIsWritable(unittest.TestCase):

    def test_a_buffered_stream_continuation_is_drained_not_handed_over(self):
        body = BufferedStream(b"data: {}\n\n")
        self.assertEqual(_as_bytes(body), b"data: {}\n\n")
        self.assertEqual(_as_bytes(b"already bytes"), b"already bytes")
        self.assertEqual(_as_bytes("plain text"), "plain text".encode("utf-8"))

    def test_a_box_failure_on_a_later_round_yields_bytes_the_writer_can_write(self):
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_tool_frame("call_1")]),
            _http_error(b"box said no"),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            chunk = stream.read(1024)

        self.assertEqual(status, 200)
        self.assertIsInstance(chunk, bytes)
        self.assertIn(b"box said no", chunk)

    def test_a_box_outage_on_a_later_round_yields_bytes_from_a_str_body(self):
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_tool_frame("call_1")]),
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
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1")]),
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
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("final answer")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            text = _emitted_text(stream)

        self.assertEqual(status, 200)
        self.assertEqual(channel.calls, [(SIMPLE_TOOL, {})])
        self.assertEqual(open_box.call_count, 2)
        self.assertIn("final answer", text)

        second = json.loads(open_box.call_args[0][0].data.decode("utf-8"))
        roles = [message["role"] for message in second["messages"]]
        self.assertEqual(roles, ["user", "assistant", "tool"])
        self.assertEqual(
            second["messages"][1]["tool_calls"][0]["function"]["name"], SIMPLE_TOOL
        )
        self.assertEqual(second["messages"][2]["tool_call_id"], "call_1")
        self.assertIn("a reading", second["messages"][2]["content"])

    def test_the_emitted_turn_carries_only_final_content(self):
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_content_frame("checking "), _tool_frame("call_1")]),
            _StubSSE([_content_frame("done")]),
        ]
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            _status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            everything = _everything(stream)

        frames = _frames_in(everything)
        self.assertIn("checking ", everything.decode("utf-8"))
        self.assertEqual(_display_text(frames), "checking done")

        self.assertEqual(
            _deltas(frames, "tool_calls")[0]["function"]["name"], SIMPLE_TOOL
        )
        self.assertEqual(_deltas(frames, "tool_results")[0]["tool_call_id"], "call_1")

    def test_a_call_at_the_bound_arrives_with_a_result_saying_it_was_not_executed(self):
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_tool_frame(f"call_{i}")]) for i in range(MAX_TOOL_ROUNDS + 3)
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            frames = _frames_in(_everything(stream))

        self.assertEqual(status, 200)
        self.assertEqual(open_box.call_count, MAX_TOOL_ROUNDS + 1)

        calls = _deltas(frames, "tool_calls")
        results = _deltas(frames, "tool_results")
        self.assertEqual(len(results), len(calls))
        self.assertEqual(
            [result["tool_call_id"] for result in results],
            [call["id"] for call in calls],
        )
        self.assertIn("bound was reached", results[-1]["content"])
        self.assertIn("not run", results[-1]["content"])

    def test_the_bound_is_honoured_when_the_model_keeps_asking(self):
        controller = _controller(_StubChannel())
        responses = [
            _StubSSE([_tool_frame(f"call_{i}")]) for i in range(MAX_TOOL_ROUNDS + 3)
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses) as open_box:
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
            text = _emitted_text(stream)

        self.assertEqual(status, 200)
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
            _StubSSE([_tool_frame("call_1")]),
            _StubSSE([_content_frame("recovered")]),
        ]

        with mock.patch("urllib.request.urlopen", side_effect=responses):
            status, _ctype, stream = controller.proxy_gpu(
                {"messages": [{"role": "user", "content": "hi"}]}, "/v1/chat/completions"
            )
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