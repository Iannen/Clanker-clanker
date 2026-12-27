import io
import json
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from backend import controller as controller_module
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
from backend.tooling import MCPClient, tool_registry

import mcp_hello

from stubs import (
    NO_CONTEXT_TOOLS,
    SIMPLE_TOOL,
    _FakeAdapter,
    _FakeReader,
    _StubChannel,
    _StubHandle,
)


class _StubSSE:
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
    return urllib.error.HTTPError(
        "http://box.invalid/v1/chat/completions",
        code,
        "Box error",
        {},
        io.BytesIO(body),
    )


class _StubIngestion:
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
    instances: list["_RecordingContextChannel"] = []

    def __init__(self, channel, context):
        self._channel = channel
        self.context = dict(context) if context else {}
        _RecordingContextChannel.instances.append(self)

    def call_tool(self, name: str, arguments: dict | None = None):
        return self._channel.call_tool(name, arguments)


def _recording_context_channel():
    _RecordingContextChannel.instances = []
    return mock.patch.object(
        controller_module, "_ContextBoundChannel", _RecordingContextChannel
    )


def _bound_contexts() -> list[dict]:
    seen: list[dict] = []
    for channel in _RecordingContextChannel.instances:
        if channel.context not in seen:
            seen.append(channel.context)
    return seen


def _body_of(open_box, index: int = -1) -> dict:
    return json.loads(open_box.call_args_list[index][0][0].data.decode("utf-8"))


def _injected_declarations() -> list[dict]:
    client = MCPClient(_StubHandle(_StubChannel()))
    return inject_tool_definitions({"messages": []}, client, None)["tools"]


def _frames_in(raw) -> list[dict]:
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
    return _frames_in(stream.read())


def _text_of(value) -> str:
    if isinstance(value, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in value
        )
    return value if isinstance(value, str) else ""


def _content_text(frames: list[dict]) -> str:
    return "".join(
        _text_of(frame["choices"][0]["delta"].get("content", "")) for frame in frames
    )


def _display_text(frames: list[dict]) -> str:
    return "".join(
        _text_of(frame["choices"][0]["delta"].get("content", ""))
        for frame in frames
        if not frame["choices"][0]["delta"].get("tool_calls")
    )


def _entry_content(frames: list[dict]) -> str:
    return "".join(
        _text_of(frame["choices"][0]["delta"].get("content", ""))
        for frame in frames
        if frame["choices"][0]["delta"].get("tool_calls")
    )


def _deltas(frames: list[dict], field: str) -> list:
    found = []
    for frame in frames:
        value = frame["choices"][0]["delta"].get(field)
        if value:
            found.extend(value)
    return found


def _emitted_text(stream) -> str:
    return _content_text(_drain(stream))


def _everything(stream) -> bytes:
    parts = []
    while True:
        chunk = stream.read(1024)
        if not chunk:
            break
        parts.append(chunk)
    return b"".join(parts)


def _reads_until_done(stream) -> list[bytes]:
    reads = []
    while True:
        chunk = stream.read(1024)
        if not chunk:
            break
        reads.append(chunk)
    return reads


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


class TestLazyBuffering(unittest.TestCase):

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


class TestUnmodifiedBodyOnFailurePaths(unittest.TestCase):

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


class TestChannelOnlyHandleServesProxy(unittest.TestCase):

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

            self.assertEqual(status, 200)
            self.assertIn("done", _emitted_text(stream))


if __name__ == "__main__":
    unittest.main()