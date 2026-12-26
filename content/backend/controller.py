import json
import urllib.error
import urllib.request
from dataclasses import asdict
from typing import Any, Callable

from backend.core import engine_deps as d
from backend.asset_ingestion.stream_monitor import StreamMonitor
from backend.tooling import MCPClient, request_context, tool_registry

ROUTES: dict[tuple[str, str], Callable] = {}

# Every mode path the GPU Box spec declares. Adding a mode is a single edit
# here; registration below fans this out over proxy_gpu.
MODES: tuple[str, ...] = (
    "/api/mode/desktop",
    "/api/mode/llama",
    "/api/mode/strata",
    "/api/mode/basalt",
)

# The completions body keys carrying the request config: the repository a call
# attaches to and the domain/prompt pair a document-family tool is defined by.
# They belong to this proxy, not to the GPU Box — the box's spec declares none
# of them — so they are resolved and then stripped before anything goes out.
CONTEXT_KEYS: tuple[str, ...] = ("repo_name", "domain", "prompt")

# Tool rounds permitted in one turn. A model that keeps asking past this gets
# the last response and a stated note: an unbounded loop against a box that
# never stops requesting is an outage, not a feature.
MAX_TOOL_ROUNDS = 5

# Appended, verbatim, when the bound is exhausted rather than left silent.
TOOL_ROUND_EXHAUSTION_NOTE = (
    "\n\n[clanker] Stopped after "
    f"{MAX_TOOL_ROUNDS} tool rounds: the model kept requesting tool calls. "
    "The last response is shown as received."
)

# The per-call result written when the bound was reached before a call could
# run. Emitted rather than omitted: an assistant message carrying a tool_call
# with no matching role: "tool" reply is a malformed history, and the next
# request would be rejected by the box rather than answered. One per call,
# since correlation is per id.
TOOL_ROUND_UNEXECUTED_NOTE = (
    "[clanker] The tool-round bound was reached before this call could be "
    "executed. It was not run, so there is no result."
)

# Stated timeout for every outbound call to the box, in seconds.
#
# This path had none. urlopen() with no timeout blocks for as long as the OS
# keeps retrying, and the two readers downstream — _read_box_turn and
# _LineSource.readline — block on the socket for the same reason. A box that
# opens a stream and never terminates it therefore held a handler thread
# indefinitely, with no traceback to explain the missing turn.
#
# One value covers all three because they are one interaction: the socket
# timeout applies per blocking operation, so a box that is steadily producing
# frames is not cut off, while a box that goes quiet mid-stream is.
#
# ThreadingHTTPServer means a hung handler does not stop other requests, so a
# whole-server halt does not originate here.
BOX_TIMEOUT_SECONDS = 60.0

# Read size for the relay's internal buffering. The writer asks for whatever it
# asks for; the relay may need several of those to accumulate a whole line, so
# it reads at its own granularity and hands back complete lines.
_RELAY_READ_SIZE = 65536

# Markers that turn a URLError into "clanker is pointed at something that
# cannot answer as itself" — a TLS handshake against the Tailscale name, or a
# name the resolver could not resolve. Both raise URLError, so the distinction
# is drawn from the message text rather than the exception type.
_BOX_MISCONFIG_MARKERS = (
    "certificate",
    "ssl",
    "hostname",
    "nodename nor servname",
    "name or service not known",
    "temporary failure in name resolution",
    "getaddrinfo",
)


def _classify_box_failure(reason: str) -> str:
    """Stated reason for a 502, separating misconfiguration from outage."""
    lowered = reason.lower()
    if any(marker in lowered for marker in _BOX_MISCONFIG_MARKERS):
        return (
            "GPU Box misconfiguration: the TLS handshake or hostname lookup "
            f"failed before any response was received ({reason}). Check the "
            "MagicDNS name, the Tailscale state and CLANKER_GPU_BOX_URL."
        )
    return (
        f"GPU Box unreachable: no response was received before the connection "
        f"failed ({reason}). This is an outage on the box side, not a "
        "misconfiguration."
    )


def _strip_context(body: dict | None) -> tuple[dict | None, bool]:
    """A copy of ``body`` without the request-config keys, and whether any rode along.

    One strip covers the first box call and every tool-round continuation,
    because ``_outbound`` rebuilds from this copy. The flag is separate from the
    resulting dict: an empty result is what an ordinary chat turn looks like too.
    """
    if not isinstance(body, dict):
        return body, False
    if not any(key in body for key in CONTEXT_KEYS):
        return body, False
    stripped = {key: value for key, value in body.items() if key not in CONTEXT_KEYS}
    return stripped, True


def runnable_tool_names(context: dict | None) -> list[str]:
    """The declared tools this request can serve, filtered by what it carries.

    A tool declared ``requires_context`` behaves as defined by config the render
    was assembled from, which only arrives on the completions body. Without it
    the tool would refuse every call, and advertising that to the model is worse
    than not declaring it.
    """
    return [
        name
        for name in tool_registry.TOOL_SCHEMAS
        if not tool_registry.requires_context(name) or context is not None
    ]


def inject_tool_definitions(
    body: dict | None,
    client: MCPClient | None,
    context: dict | None = None,
) -> dict | None:
    """A copy of ``body`` carrying the declarations this request can serve.

    Returns ``body`` itself, unmodified, when there is nothing to inject: no
    registry entries, no usable server handle, or no body. A missing MCP server
    must never degrade an ordinary chat turn, so this never raises and never
    replaces the caller's dict.
    """
    if body is None or client is None or not client.available:
        return body
    if tool_registry.is_empty():
        return body

    definitions = tool_registry.tool_definitions(runnable_tool_names(context))
    if not definitions:
        return body

    injected = dict(body)
    injected["tools"] = definitions
    return injected


def _response_status(resp) -> int:
    """The relayed status, falling back to 200 when the response carries none.

    A status that is not an int is treated as absent rather than raised on:
    the pass-through must not turn an unexpected response shape into a dropped
    connection.
    """
    status = getattr(resp, "status", None)
    if status is None:
        status = getattr(resp, "code", None)
    return status if isinstance(status, int) else 200


def _response_content_type(resp) -> str:
    """The relayed content type, falling back to text/event-stream when absent."""
    headers = getattr(resp, "headers", None)
    getter = getattr(headers, "get", None)
    if getter is None:
        return "text/event-stream"
    return getter("Content-Type", "text/event-stream") or "text/event-stream"


def _as_bytes(body) -> bytes:
    """Normalise a tool-round continuation body to bytes.

    ``_finish_tool_rounds`` has three return shapes and exactly one of them is
    bytes:

    - ``_emit_final`` returns a ``BufferedStream``, whose ``read()`` yields the
      rendered SSE;
    - a relayed ``HTTPError`` body is the bytes of ``err.read()``;
    - the 502 from ``_classify_box_failure`` is ``str``.

    Normalising here, at the one point the relay reads the tuple, keeps a second
    return shape out of ``_finish_tool_rounds``. Leaving it unnormalised fails
    in the writer rather than here: ``_Handler._write`` takes the stream branch
    on the outer object and reaches ``wfile.write(chunk)`` with whatever came
    back, so a ``BufferedStream`` or a ``str`` raises "a bytes-like object is
    required" — after ``end_headers()`` has already flushed. The client then
    sees a 200 with a truncated body, i.e. an empty answer, not an error.

    Anything outside those three shapes is a programming error, so it raises
    with the type named rather than being silently coerced.
    """
    read = getattr(body, "read", None)
    if callable(read):
        body = read()
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    raise TypeError(
        "a tool-round continuation body must be bytes, str, or expose read(); "
        f"got {type(body).__name__}"
    )


def _merge_tool_call(target: dict[int, dict], fragment: dict) -> None:
    """Fold one streamed tool_calls fragment into the call it belongs to.

    Engines split a call across deltas: the id and function name arrive first,
    the arguments arrive as many small pieces. Index is the only key that ties
    them together.
    """
    if not isinstance(fragment, dict):
        return
    try:
        index = int(fragment.get("index", 0))
    except (TypeError, ValueError):
        index = 0

    entry = target.setdefault(index, {"id": "", "name": "", "arguments": ""})

    call_id = fragment.get("id")
    if call_id:
        entry["id"] = call_id

    function = fragment.get("function")
    if not isinstance(function, dict):
        return
    if function.get("name"):
        entry["name"] += function["name"]
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        entry["arguments"] += arguments


def _parse_arguments(call: dict) -> dict:
    """Tool arguments as a dict, tolerating an empty or malformed fragment."""
    raw = call.get("arguments")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class _BoxTurn:
    """One response as seen by the proxy: content, reasoning and tool calls."""

    def __init__(self):
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        # How many leading content parts the client has already received. A
        # turn read by the lazy relay path may start with one: its prelude was
        # forwarded verbatim before the tool call was noticed, and re-emitting
        # it in the continuation would put the same text in the one turn twice.
        self.flushed_parts: int = 0
        # The same, for reasoning: how many leading reasoning parts were
        # streamed live by the relay. Counted in parts rather than characters
        # because the relay accumulates one part per read that carried some,
        # which is the granularity it can attribute.
        self.flushed_reasoning: int = 0

    @property
    def content(self) -> str:
        return "".join(self.content_parts)

    @property
    def reasoning(self) -> str:
        return "".join(self.reasoning_parts)

    @property
    def calls(self) -> list[dict]:
        return [self.tool_calls[index] for index in sorted(self.tool_calls)]

    def as_message(self) -> dict:
        """The assistant message as issued.

        Every content part, flushed ones included. The model has to see the
        message it sent; whether the client already received part of it is a
        transport question and belongs to ``flushed_parts``, not here.
        """
        message: dict[str, Any] = {"role": "assistant"}
        message["content"] = self.content or None
        if self.calls:
            message["tool_calls"] = [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": call["arguments"] or "{}",
                    },
                }
                for call in self.calls
            ]
        return message


def _frame(line: bytes) -> dict:
    """The parsed payload of one SSE line, or {} when the line carries none.

    Shared by the buffered reader and the relay's tool-call check so the two
    cannot disagree about what counts as a frame.
    """
    text = line.decode("utf-8", errors="ignore").strip()
    if not text.startswith("data:"):
        return {}

    payload = text[len("data:"):].strip()
    if not payload or payload == "[DONE]":
        return {}

    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return {}

    return data if isinstance(data, dict) else {}


def _choice_of(frame: dict) -> dict:
    choices = frame.get("choices") or []
    if not choices:
        return {}
    choice = choices[0]
    return choice if isinstance(choice, dict) else {}


def _delta_of(frame: dict) -> dict:
    delta = _choice_of(frame).get("delta")
    return delta if isinstance(delta, dict) else {}


def _line_carries_tool_call(line: bytes) -> bool:
    fragments = _delta_of(_frame(line)).get("tool_calls")
    return isinstance(fragments, list) and bool(fragments)


def _text_of(content: Any) -> str:
    """Content as text, joining the list-of-parts form some engines stream."""
    if isinstance(content, list):
        return "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return content if isinstance(content, str) else ""


def _content_of(data: bytes) -> str:
    """The content text of one chunk of frames, joined as the reader joins it."""
    parts = []
    for line in data.splitlines():
        text = _text_of(_delta_of(_frame(line)).get("content"))
        if text:
            parts.append(text)
    return "".join(parts)


def _reasoning_of(data: bytes) -> str:
    """The reasoning text of one chunk of frames.

    The relay tracks reasoning for exactly the reason it tracks content: what
    it forwarded live cannot be forwarded again in the continuation. Both
    spellings engines use are read here and in ``_read_box_turn``, which is why
    this is a helper rather than an inline expression.
    """
    parts = []
    for line in data.splitlines():
        delta = _delta_of(_frame(line))
        reasoning = delta.get("reasoning_content")
        if not reasoning:
            reasoning = delta.get("reasoning")
        text = _text_of(reasoning)
        if text:
            parts.append(text)
    return "".join(parts)


def _split_complete_lines(data: bytes) -> tuple[bytes, bytes]:
    """Split off the newline-terminated lines, holding the remainder.

    ``resp.read(size)`` returns no line alignment, so a frame carrying
    ``tool_calls`` can straddle two reads. Scanning each fragment on its own
    finds the call in neither half: both halves fail to parse, the frames are
    relayed as ordinary content, the turn reaches EOF, the switch never fires,
    and the tool call is dropped without trace — an empty answer, and a second
    independent route to the same symptom as the unnormalised continuation.

    So the unit of detection is a complete line, not whatever the socket
    buffered. ``StreamMonitor`` already applies this discipline via its own
    ``line_buffer``; the relay now does too.
    """
    last = data.rfind(b"\n")
    if last == -1:
        return b"", data
    return data[: last + 1], data[last + 1 :]


def _split_at_first_tool_call(chunk: bytes) -> tuple[bytes, list[bytes]]:
    """Split a chunk at the first frame carrying a tool call.

    Returns (relayable prefix, lines from the tool-call frame onward). The
    prefix is a slice of the original chunk rather than re-rendered frames, so
    what the client receives is byte for byte what the box sent. The remainder
    starts *at* the tool-call line: that frame must not be relayed, but it must
    still be read, because it is the call this turn has to execute.

    The second element is a **list** of lines, each already newline-terminated
    by ``splitlines(keepends=True)``. Callers handing it to something expecting
    bytes must join it first — see ``_switch_on``.

    ``chunk`` is one relayed read, which may be a single line. It is not the
    whole response, and not even everything relayed before the switch: the
    relay's accumulated prelude lives in ``_LazyToolStream._relayed_parts``, not
    in this chunk.

    Callers must hand it newline-terminated lines only — see
    ``_split_complete_lines``.
    """
    lines = chunk.splitlines(keepends=True)
    total = 0
    for index, line in enumerate(lines):
        if _line_carries_tool_call(line):
            return chunk[:total], lines[index:]
        total += len(line)
    return chunk, []


def _read_box_turn(resp) -> _BoxTurn:
    """Consume one SSE response from the box into a single turn.

    Tool-call payloads are deliberately kept out of ``content``: they are not
    text for the client to read, they are instructions to execute.

    The reads here block on the socket; they are bounded by
    ``BOX_TIMEOUT_SECONDS`` rather than unbounded.
    """
    turn = _BoxTurn()

    while True:
        line = resp.readline()
        if not line:
            break

        frame = _frame(line)
        if not frame:
            continue

        choice = _choice_of(frame)
        delta = _delta_of(frame)

        content = _text_of(delta.get("content"))
        if content:
            turn.content_parts.append(content)

        reasoning = delta.get("reasoning_content")
        if not reasoning:
            reasoning = delta.get("reasoning")
        if isinstance(reasoning, str) and reasoning:
            turn.reasoning_parts.append(reasoning)

        fragments = delta.get("tool_calls") or []
        if isinstance(fragments, list):
            for fragment in fragments:
                _merge_tool_call(turn.tool_calls, fragment)

        finish_reason = choice.get("finish_reason")
        if isinstance(finish_reason, str) and finish_reason:
            turn.finish_reason = finish_reason

    return turn


def _render_sse(chunks: list[dict]) -> bytes:
    """Frames the client's SSE reader expects: one delta per chunk, then done."""
    lines = ["data: " + json.dumps(chunk) for chunk in chunks]
    lines.append("data: [DONE]")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _content_chunk(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}}]}


def _reasoning_chunk(text: str) -> dict:
    """Reasoning as the client already knows how to read it.

    ``api-client.js`` routes ``delta.reasoning_content`` to ``onReasoning``;
    nothing new is needed on the far side for the proxy's own reasoning to
    reach the user.
    """
    return {"choices": [{"delta": {"reasoning_content": text}}]}


def _tool_call_frame(call_id: str, name: str, arguments: str) -> dict:
    """A frame shaped the way a box streams a tool call: name and id first,
    arguments in pieces."""
    return {
        "choices": [{
            "delta": {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }
                ]
            }
        }]
    }


def _assistant_entry_chunk(entry: dict) -> dict:
    """One assistant entry as the client folds it into its turn sequence.

    Two things travel in this frame, and they are read differently on the far
    side:

    - ``tool_calls``, one fragment per call with its own ``index``, folded by
      index exactly as ``_merge_tool_call`` folds a streamed call;
    - ``content``, the round's **full** text, including anything the relay
      already streamed live. It belongs to the entry, not to the display
      aggregate: the prelude was forwarded byte for byte when it arrived, so
      sending it as a content chunk again would show it twice in one bubble.

    The text the client has not yet seen is sent separately, as an ordinary
    content chunk, immediately before this frame.
    """
    delta: dict[str, Any] = {
        "tool_calls": [
            {
                "index": index,
                "id": call["id"],
                "type": "function",
                "function": {
                    "name": call["name"],
                    "arguments": call["arguments"] or "{}",
                },
            }
            for index, call in enumerate(entry["tool_calls"])
        ]
    }
    content = entry.get("content") or ""
    if content:
        delta["content"] = content
    return {"choices": [{"delta": delta}]}


def _tool_result_chunk(entry: dict) -> dict:
    """One executed call's result, correlated by id.

    ``tool_results`` on the delta is a sibling of ``content``, not a new event
    type: the client's reader already tolerates unknown delta fields, and an
    ordinary chat turn never sends one.
    """
    return {
        "choices": [{
            "delta": {
                "tool_results": [{
                    "tool_call_id": entry["tool_call_id"],
                    "name": entry["name"],
                    "content": entry.get("content") or "",
                }]
            }
        }]
    }


class BufferedStream:
    """A whole response body handed to the writer in one read.

    Used when a turn ran tool rounds: the client reads a single response body
    to completion, so that turn arrives whole rather than incrementally.
    """

    def __init__(self, data: bytes):
        self._data = data
        self._sent = False

    def read(self, size=-1) -> bytes:
        if self._sent:
            return b""
        self._sent = True
        return self._data


class _LineSource:
    """The remainder of one response: bytes already in hand, then the socket.

    The relay reads by chunk and the tool reader reads by line. When the relay
    switches it has already split part of a chunk, so it hands over the bytes
    from the tool-call frame onward — including any unterminated tail beyond it.
    This buffers across whatever read granularity the response offers, so the
    rest of the first response is read exactly once, in order, and with no
    dependence on a frame arriving in one piece.
    """

    def __init__(self, response, initial: bytes = b""):
        self._response = response
        self._pending = initial

    def readline(self) -> bytes:
        while b"\n" not in self._pending:
            chunk = self._response.read(_RELAY_READ_SIZE)
            if not chunk:
                break
            self._pending += chunk

        if not self._pending:
            return b""

        head, sep, tail = self._pending.partition(b"\n")
        self._pending = tail
        return head + sep


class _ContextBoundChannel:
    """A turn's channel: the handle's channel, plus that turn's request config.

    ``MCPClient``'s contract is a channel exposing ``call_tool(name,
    arguments)``, so the context rides here rather than in a new argument on
    ``call``. The tool signature is what the model sees, and it cannot carry
    something the model never supplied.

    The config is published into ``request_context`` around the delegation,
    which is how a document-family tool reaches the domain and prompt it is
    defined by without the model supplying them. The whole dict is published,
    ``repo_name`` included when present — ``_resolve_context`` omits that key on
    the path where domain and prompt are present, so a caller must not assume
    it.

    A ``contextvar`` is safe here: ``ThreadingHTTPServer`` gives each request its
    own handler thread, and this instance is per turn via ``_turn_client``. The
    reset is in a finally block so a raising tool cannot leave the binding
    standing for whatever runs next on this thread.
    """

    def __init__(self, channel, context: dict | None):
        self._channel = channel
        self.context = dict(context) if context else {}

    def call_tool(self, name: str, arguments: dict | None = None):
        token = request_context.publish(self.context)
        try:
            return self._channel.call_tool(name, arguments)
        finally:
            request_context.reset(token)


class _LazyToolStream:
    """Relays a tool-active turn as it arrives, and buffers once it asks.

    The buffering decision belongs to the response, not to the handle. An
    earlier version buffered every turn whenever the tool channel was up, which
    cost streaming for ordinary chat; this relays eagerly and switches only
    when a frame carries a non-empty ``tool_calls``.

    Detection is line-based: reads are accumulated until a newline-terminated
    line exists, and only complete lines are scanned. A boundary that lands
    mid-frame is therefore harmless rather than fatal. Two consequences follow
    and are handled below — a single ``read()`` may return exactly one line, so
    nothing downstream may assume it consumed everything the box had buffered;
    and a turn that emits text before asking for a tool spans several reads, so
    the prelude is accumulated rather than read off the final chunk.

    On switch: the bytes already relayed stay relayed, the rest of the first
    response is drained, the tool rounds run, and the final answer is emitted as
    a continuation of the same turn. A model that calls a tool immediately — the
    hello_world case — leaks nothing, because the switch lands on the first
    frame. A model that emits text first has that text streamed and the answer
    appended.

    What the relay forwarded live is recorded — content in ``_relayed_parts``,
    reasoning in ``_relayed_reasoning_parts`` — and handed over as flushed so
    the continuation does not repeat it. The model still receives all of it in
    the assistant message; flushing is about the client's screen only.

    The continuation is normalised to bytes via ``_as_bytes`` before it is
    handed to the writer, because the tool-round path's bodies are not all
    bytes.

    ``StreamMonitor`` still sees ``delta.content`` only. Tool-call detection
    lives here, in the controller, rather than as an extension of the monitor:
    the monitor's job is envelope close tags, and it has no business knowing
    what a tool call looks like.
    """

    def __init__(
        self,
        controller,
        response,
        monitor,
        path: str,
        body: dict,
        messages: list,
        context: dict | None = None,
    ):
        self._controller = controller
        self._response = response
        self._monitor = monitor
        self._path = path
        self._body = body
        self._messages = messages
        self._context = context
        self._switched = False
        self._continuation: bytes | None = None
        # Bytes read but not yet attributable to a complete line. Held until
        # its terminator arrives; never scanned, never relayed.
        self._pending = b""
        # Content relayed so far, one entry per read that carried some. The
        # client has seen all of it, so the continuation must not repeat any of
        # it — and the model must see all of it in the assistant message, so it
        # cannot be dropped either.
        self._relayed_parts: list[str] = []
        # The same record for reasoning, at the same granularity: one entry per
        # relayed read that carried some.
        self._relayed_reasoning_parts: list[str] = []

    def read(self, size=-1) -> bytes:
        if self._switched:
            return self._flush_continuation()

        data = self._read_relayed(size)
        if not data:
            self._switched = True
            self._close_response()
            return b""

        complete, remainder = _split_complete_lines(data)
        self._pending = remainder

        if not complete:
            # EOF on an unterminated tail. Nothing can be detected in a frame
            # that never terminated, and holding the bytes back would end the
            # response before the continuation — so relay what arrived. No tool
            # round can follow, so the prelude is not consulted.
            self._switched = True
            self._close_response()
            return data

        if _split_at_first_tool_call(complete)[1]:
            return self._switch_on(complete)

        if self._monitor.process_chunk(complete):
            print(f"Halting generation: detected {self._monitor.detected_tags}")
            self._switched = True
            self._close_response()
            return complete

        relayed = _content_of(complete)
        if relayed:
            self._relayed_parts.append(relayed)
        reasoned = _reasoning_of(complete)
        if reasoned:
            self._relayed_reasoning_parts.append(reasoned)
        return complete

    def _read_relayed(self, size: int) -> bytes:
        """Read until a whole line is buffered, or the box is done.

        Looping here rather than returning early matters: the writer treats a
        falsy chunk as end-of-response, so handing back b"" because this read
        happened to hold no terminator would truncate the turn.
        """
        buffer = self._pending
        while b"\n" not in buffer:
            chunk = self._response.read(size)
            if not chunk:
                break
            buffer += chunk
        return buffer

    def _switch_on(self, chunk: bytes) -> bytes:
        """Stop relaying at the tool call, and take over the turn."""
        prefix, tail = _split_at_first_tool_call(chunk)

        turn = _BoxTurn()

        # The prelude is every content byte relayed before the call, not just
        # the ones in ``prefix``. The relay hands back one line at a time, so a
        # model that emits text and then asks for a tool spans several reads,
        # and the earlier ones are already gone from here. Deriving the prelude
        # from this chunk alone produced an assistant message with no content —
        # the model shown a message it never wrote, and its own text lost from
        # the conversation the next round continues.
        current = _content_of(prefix)
        if current:
            self._relayed_parts.append(current)
        prelude = "".join(self._relayed_parts)
        if prelude:
            # The client has this text; the continuation must not repeat it.
            # One joined part, so ``flushed_parts`` is one.
            turn.content_parts.append(prelude)
            turn.flushed_parts = 1

        # Reasoning before the call is recorded the same way, and handed over as
        # flushed for the same reason: the client already has it on screen.
        current_reasoning = _reasoning_of(prefix)
        if current_reasoning:
            self._relayed_reasoning_parts.append(current_reasoning)

        # ``tail`` starts at the tool-call frame, so that frame is read rather
        # than relayed. It arrives as a list of newline-terminated lines from
        # ``_split_at_first_tool_call``, so it is joined into bytes to match the
        # buffer ``_LineSource`` expects; joining loses nothing because each
        # line already carries its terminator. Any bytes of the frame after it
        # that arrived in the same read are in ``self._pending``, which goes
        # after — that is the order they were read in.
        source = _LineSource(self._response, initial=b"".join(tail) + self._pending)
        self._pending = b""

        drained = _read_box_turn(source)
        turn.content_parts.extend(drained.content_parts)
        turn.reasoning_parts = self._relayed_reasoning_parts + drained.reasoning_parts
        turn.flushed_reasoning = len(self._relayed_reasoning_parts)
        turn.tool_calls = drained.tool_calls
        turn.finish_reason = drained.finish_reason

        self._switched = True
        self._close_response()
        _status, _ctype, body = self._controller._finish_tool_rounds(
            self._path,
            self._body,
            self._messages,
            turn,
            context=self._context,
        )
        self._continuation = _as_bytes(body)

        # An empty prefix must not yield b"": the writer reads until a falsy
        # chunk, and that would end the response before the continuation.
        return prefix if prefix else self._flush_continuation()

    def _flush_continuation(self) -> bytes:
        if self._continuation is None:
            return b""
        pending, self._continuation = self._continuation, None
        return pending

    def _close_response(self) -> None:
        close = getattr(self._response, "close", None)
        if close is not None:
            close()


def GET(path: str):
    def deco(fn):
        ROUTES[("GET", path)] = fn
        return fn
    return deco


def POST(path: str):
    def deco(fn):
        def wrapper(controller, body, _path=path):
            return fn(controller, body, _path)
        ROUTES[("POST", path)] = wrapper
        return fn
    return deco


class ManagedStream:
    def __init__(self, response, monitor: StreamMonitor):
        self.response = response
        self.monitor = monitor
        self._cut_off = False

    def read(self, size=-1):
        if self._cut_off:
            return b""

        chunk = self.response.read(size)
        if not chunk:
            self._cut_off = True
            self.response.close()
            return b""

        if self.monitor.process_chunk(chunk):
            print(f"Halting generation: detected {self._monitor.detected_tags}")
            self._cut_off = True
            self.response.close()
            return chunk

        return chunk


class ClankController:
    def __init__(
        self,
        prompt_service,
        ingestion,
        executor,
        gpu_box_url: str,
        mcp_handle=None,
    ):
        self.prompt_service = prompt_service
        self.ingestion = ingestion
        self.executor = executor
        self.gpu_box_url = gpu_box_url
        # Any object exposing .channel is enough; None keeps the tool path off.
        self.mcp_handle = mcp_handle

    @property
    def mcp_channel(self):
        """The handle's dispatch surface, or None with no handle.

        Not an instance attribute. The client is built per turn, because it has
        to carry that turn's request config, and the handle outlives every turn.
        """
        return getattr(self.mcp_handle, "channel", None)

    def _turn_client(self, context: dict | None) -> MCPClient | None:
        """The client this turn dispatches through, bound to its context."""
        channel = self.mcp_channel
        if channel is None:
            return None
        return MCPClient(_ContextBoundChannel(channel, context))

    @property
    def tool_channel_active(self) -> bool:
        """Whether this turn may advertise and execute tools.

        Both halves are required. An empty registry means nothing to declare;
        an unavailable handle means a declared tool could not be run.
        """
        return self.mcp_channel is not None and not tool_registry.is_empty()

    def _resolve_context(self, body: dict | None) -> dict | None:
        """The request config this turn carries, or None.

        Same call ``process_message`` makes, and it is the only route from the
        body's dicts back to the entities a document-family tool acts on.

        Never raises. Absent keys, a non-dict body and a parse failure all mean
        no context, and the turn proceeds as an ordinary chat turn would: a
        completions request that happens to carry a half-written prompt is not
        an error response, and degrading it into a 500 would take down plain
        chat for a field nothing on this path requires.
        """
        ingestion = getattr(self, "ingestion", None)
        if ingestion is None or not isinstance(body, dict):
            return None
        if body.get("domain") is None or body.get("prompt") is None:
            return None

        try:
            repo_name, domain, prompt = ingestion.deserialize_domain_prompt(body)
        except Exception:
            return None

        context: dict[str, Any] = {"domain": domain, "prompt": prompt}
        # Absent while domain and prompt are present: deserialize reads it with
        # .get, and nothing on this path needs the repository.
        if repo_name is not None:
            context["repo_name"] = repo_name
        return context

    @GET("/api/boot")
    def boot(self, params: dict) -> tuple[int, str, str | dict]:
        # Wrapped like every sibling route: an escaping exception would drop the
        # connection, and setup() would then list zero repos rather than show a reason.
        try:
            result = self.ingestion.get_projects_boot_map()
        except Exception as ex:
            return (500, "text/plain", f"Boot failed: {ex}")
        return (200, "application/json", {dirname: asdict(boot_res) for dirname, boot_res in result.items()})

    @POST("/api/clankerize")
    def clankerize(self, body: dict, path: str) -> tuple[int, str, dict | str]:
        repo_name = body.get("repo_name")
        if not repo_name:
            return (400, "text/plain", "Missing 'repo_name'")

        result = self.ingestion.initialize_workspace(repo_name)
        return (200, "application/json", asdict(result))

    @POST("/api/render-prompt")
    def render_prompt(self, body: dict, path: str) -> tuple[int, str, dict | str]:
        try:
            repo_name, domain, prompt = self.ingestion.deserialize_domain_prompt(body)
        except ValueError as ex:
            return (400, "text/plain", str(ex))
        except Exception as ex:
            return (500, "text/plain", str(ex))

        try:
            result = self.prompt_service.render_from_entities(repo_name, domain, prompt)
            return (200, "application/json", asdict(result))
        except Exception as ex:
            return (500, "text/plain", str(ex))

    @POST("/api/ingest")
    def ingest(self, body: dict, path: str) -> tuple[int, str, dict]:
        try:
            repo_name, domain, prompt, tree, error_count = self.ingestion.process_message(body)
            call_result, updated_error_count = self.executor.execute(repo_name, domain, prompt, tree, error_count)
            harness_reply = self.prompt_service.generate_harness_reply(repo_name, call_result)

        except Exception as ex:
            return (500, "text/plain", f"Ingest failed: {ex}")

        # 4. Dispatch
        return (200, "application/json", {
            "harness_reply": harness_reply,
            "error_count": updated_error_count,
            "repo_name": repo_name,
            "domain": asdict(domain) if domain is not None else None,
            "prompt": asdict(prompt) if prompt is not None else None,
        })

    def _open_box(self, path: str, body: dict | None):
        """One outbound request to the box. Returns (resp, None) or (None, failure)."""
        req_headers: dict[str, str] = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            self.gpu_box_url + path,
            data=data,
            headers=req_headers,
            method="POST",
        )

        try:
            # Stated timeout: see BOX_TIMEOUT_SECONDS. The same value bounds the
            # blocking reads on the response, so a box that opens a stream and
            # never terminates it cannot hold this handler thread forever.
            return urllib.request.urlopen(req, timeout=BOX_TIMEOUT_SECONDS), None
        except urllib.error.HTTPError as err:
            # The box answered. Relay its status and body verbatim rather than
            # letting the failure present as a dropped connection. err.read()
            # is bytes; the writer's bytes branch carries the length.
            return None, (
                err.code,
                err.headers.get("Content-Type", "application/json"),
                err.read(),
            )
        except urllib.error.URLError as err:
            reason = getattr(err.reason, "strerror", None) or str(err.reason)
            return None, (502, "text/plain", _classify_box_failure(reason))
        except TimeoutError as err:
            return None, (
                502,
                "text/plain",
                _classify_box_failure(f"timed out waiting for the box: {err}"),
            )

    def _outbound(self, base_body: dict, messages: list) -> dict:
        """The box body for a tool round: the caller's body, messages replaced."""
        outbound = dict(base_body)
        outbound["messages"] = messages
        return outbound

    def _finish_tool_rounds(
        self,
        path: str,
        base_body: dict,
        messages: list,
        turn: _BoxTurn,
        context: dict | None = None,
    ) -> tuple[int, str, Any]:
        """Run the tool rounds starting from a response that has already been read.

        Every iteration either ends with a turn carrying no tool call, or
        appends the assistant message as issued plus one tool-role message per
        call and calls the box again. A failed execution appends the failure
        text and continues — the model decides what to do next, and the turn is
        not aborted. When the bound is exhausted the last response is emitted
        with a stated note.

        Content accumulates across rounds. The rounds are one assistant turn as
        the client sees it, so text the model emitted before asking for a tool
        is not discarded by the answer that follows it. Content parts already
        flushed are skipped rather than dropped: the model still receives them
        in the assistant message, and the client still has them in the stream.
        Reasoning is treated identically, via ``flushed_reasoning``, rather than
        by a second mechanism.

        Alongside the messages the box receives, this builds the ordered
        sequence the client receives: one assistant entry per round and one tool
        entry per call, in arrival order. Text written between two rounds
        therefore cannot be merged into one assistant message.

        The sequence is rendered here rather than returned. The tuple is read by
        ``_as_bytes``, which takes the third element and nothing else, so a
        fourth would either be ignored or break every caller; the caller that
        needs the frames gets them as SSE, which is the only thing it can act on.

        The third element of the tuple is not necessarily bytes — a
        ``BufferedStream`` from ``_emit_final``, bytes from a relayed
        ``HTTPError``, ``str`` from the 502. Callers normalise through
        ``_as_bytes`` rather than this function growing a second shape.

        Takes ``turn`` as an argument so the relay path can hand over the first
        response it read itself, rather than opening the box a second time.
        """
        emitted = _BoxTurn()
        entries: list[dict] = []
        rounds = 0
        client = self._turn_client(context)

        while turn.calls:
            # Tested before incrementing, so the bound means "at most
            # MAX_TOOL_ROUNDS executed rounds" and the break below is the only
            # way out with calls still outstanding.
            if rounds >= MAX_TOOL_ROUNDS:
                break
            rounds += 1

            emitted.content_parts.extend(turn.content_parts[turn.flushed_parts:])
            emitted.reasoning_parts.extend(turn.reasoning_parts[turn.flushed_reasoning:])

            entries.append({
                "kind": "assistant",
                # The round's whole text, flushed parts included: the client's
                # history has to match what the model wrote, not what it still
                # had to see. What the client has not seen travels separately.
                "content": turn.content,
                "display": "".join(turn.content_parts[turn.flushed_parts:]),
                "tool_calls": turn.calls,
            })
            messages.append(turn.as_message())
            for call in turn.calls:
                result = (
                    client.call(call["name"], _parse_arguments(call))
                    if client is not None
                    else MCPClient(None).call(call["name"], _parse_arguments(call))
                )
                content = result.as_tool_content()
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": content,
                })
                entries.append({
                    "kind": "tool",
                    "tool_call_id": call["id"],
                    "name": call["name"],
                    "content": content,
                })

            resp, failure = self._open_box(path, self._outbound(base_body, messages))
            if failure is not None:
                return failure
            try:
                turn = _read_box_turn(resp)
            finally:
                close = getattr(resp, "close", None)
                if close is not None:
                    close()

        # The final round's text belongs to the same turn whether the loop
        # ended on an answer or on the bound.
        emitted.content_parts.extend(turn.content_parts[turn.flushed_parts:])
        emitted.reasoning_parts.extend(turn.reasoning_parts[turn.flushed_reasoning:])

        if turn.calls:
            # The bound was reached with calls outstanding. Those calls are
            # emitted as frames — the model asked for them and the client is
            # entitled to see what it asked for — and each is answered with a
            # stated per-call result, because an unanswered tool_call is a
            # malformed history rather than an incomplete one.
            entries.append({
                "kind": "assistant",
                "content": turn.content,
                "display": "".join(turn.content_parts[turn.flushed_parts:]),
                "tool_calls": turn.calls,
            })
            for call in turn.calls:
                entries.append({
                    "kind": "tool",
                    "tool_call_id": call["id"],
                    "name": call["name"],
                    "content": TOOL_ROUND_UNEXECUTED_NOTE,
                })
            note = TOOL_ROUND_EXHAUSTION_NOTE
        else:
            # An answer with nothing outstanding. No frame is emitted for it:
            # the display chunk below is what the client reads, and it opens the
            # entry itself when the sequence is already mid-turn.
            entries.append({
                "kind": "assistant",
                "content": turn.content,
                "display": "".join(turn.content_parts[turn.flushed_parts:]),
                "tool_calls": [],
            })
            note = None

        return self._emit_final(emitted, note=note, entries=entries)

    def _emit_final(
        self,
        turn: _BoxTurn,
        note: str | None,
        entries: list[dict] | None = None,
    ) -> tuple[int, str, Any]:
        chunks: list[dict] = []

        # Reasoning first: it precedes the text it produced. Parts already
        # streamed by the relay are not in ``emitted``, so this cannot repeat
        # them.
        reasoning = turn.reasoning
        if reasoning:
            chunks.append(_reasoning_chunk(reasoning))

        if entries is None:
            chunks.extend(_content_chunk(part) for part in turn.content_parts if part)
        else:
            for entry in entries:
                if entry["kind"] == "tool":
                    chunks.append(_tool_result_chunk(entry))
                    continue
                display = entry.get("display") or ""
                if display:
                    chunks.append(_content_chunk(display))
                if entry["tool_calls"]:
                    chunks.append(_assistant_entry_chunk(entry))

        if note:
            chunks.append(_content_chunk(note))
        if not chunks:
            chunks.append(_content_chunk(""))
        return (200, "text/event-stream", BufferedStream(_render_sse(chunks)))

    @POST("/v1/chat/completions")
    def proxy_gpu(self, body: dict | None, path: str) -> tuple[int, str, Any]:
        # Resolved before anything else: which tools may be advertised depends
        # on it, and the keys must not travel outbound to a box whose spec declares
        # none of them. Stripping once here covers the first box call and every
        # continuation, because _outbound rebuilds from this copy.
        resolved_context = self._resolve_context(body)
        base_body, carried_context = _strip_context(body)

        if body is None or not self.tool_channel_active:
            resp, failure = self._open_box(path, base_body)
            if failure is not None:
                return failure

            monitor = StreamMonitor()
            managed_stream = ManagedStream(resp, monitor)
            # Status and content type are read defensively: an absent MCP
            # server must not degrade an ordinary chat turn, so an unexpected
            # response shape is relayed with a fallback rather than raised on.
            return (
                _response_status(resp),
                _response_content_type(resp),
                managed_stream,
            )

        # Tools are declared, so a tool call may still arrive — but that is no
        # reason to buffer the whole turn. The response is relayed as it arrives
        # and only a turn that actually asks for a tool is taken over, so
        # pure-text chat keeps streaming with the MCP handle up.
        client = self._turn_client(resolved_context)
        outbound = inject_tool_definitions(base_body, client, resolved_context)
        messages = outbound.get("messages")
        if not isinstance(messages, list):
            return (400, "text/plain", "Tool rounds require a 'messages' list in the request body.")

        resp, failure = self._open_box(path, outbound)
        if failure is not None:
            return failure

        monitor = StreamMonitor()
        return (
            _response_status(resp),
            _response_content_type(resp),
            _LazyToolStream(
                self, resp, monitor, path, outbound, list(messages), resolved_context
            ),
        )


# One registration per declared mode, so a new mode is added to MODES alone.
# Unknown /api/mode/<name> paths are not registered here and therefore miss
# ROUTES, where do_POST already answers them with 404.
#
# Every mode path fans out to proxy_gpu, and proxy_gpu merges the registry's
# schema list into the outbound body, so this one registration point covers
# tool injection on /v1/chat/completions and on all four /api/mode/* routes.
for _mode_path in MODES:
    POST(_mode_path)(ClankController.proxy_gpu)