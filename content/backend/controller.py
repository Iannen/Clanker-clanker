import json
import urllib.error
import urllib.request
from dataclasses import asdict
from typing import Any, Callable

from backend.core import engine_deps as d
from backend.asset_ingestion.stream_monitor import StreamMonitor
from backend.tooling import MCPClient, request_context, tool_registry

ROUTES: dict[tuple[str, str], Callable] = {}

MODES: tuple[str, ...] = (
    "/api/mode/desktop",
    "/api/mode/llama",
    "/api/mode/strata",
    "/api/mode/basalt",
)

CONTEXT_KEYS: tuple[str, ...] = ("repo_name", "domain", "prompt", "agent")

MAX_TOOL_ROUNDS = 5

TOOL_ROUND_EXHAUSTION_NOTE = (
    "\n\n[clanker] Stopped after "
    f"{MAX_TOOL_ROUNDS} tool rounds: the model kept requesting tool calls. "
    "The last response is shown as received."
)

TOOL_ROUND_UNEXECUTED_NOTE = (
    "[clanker] The tool-round bound was reached before this call could be "
    "executed. It was not run, so there is no result."
)

BOX_TIMEOUT_SECONDS = 60.0

_RELAY_READ_SIZE = 65536

_BOX_MISCONFIG_MARKERS = (
    "certificate",
    "ssl",
    "hostname",
    "nodename nor servname",
    "name or service not found",
    "nodename nor servname provided",
    "getaddrinfo",
)


def _classify_box_failure(reason: str) -> str:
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
        f"misconfiguration."
    )


def _strip_context(body: dict | None) -> tuple[dict | None, bool]:
    if not isinstance(body, dict):
        return body, False
    if not any(key in body for key in CONTEXT_KEYS):
        return body, False
    stripped = {key: value for key, value in body.items() if key not in CONTEXT_KEYS}
    return stripped, True


def inject_system_message(body: dict | None, agent) -> dict | None:
    """Prepend the agent's system instruction to the outbound messages.

    Copies rather than mutates, like inject_tool_definitions. A client that
    already sent a system message keeps it: the agent's instruction is a
    default, not an override. No agent, no instruction, or no messages list
    means the body goes out as it was.
    """
    if body is None:
        return body
    system_text = getattr(agent, "system", None)
    if not system_text:
        return body
    messages = body.get("messages")
    if not isinstance(messages, list):
        return body
    if any(isinstance(m, dict) and m.get("role") == "system" for m in messages):
        return body
    injected = dict(body)
    injected["messages"] = [{"role": "system", "content": system_text}] + messages
    return injected


def inject_tool_definitions(
    body: dict | None,
    client: MCPClient | None,
    context: dict | None = None,
) -> dict | None:
    if body is None or client is None or not client.available:
        return body
    if tool_registry.is_empty():
        return body

    agent = (context or {}).get("agent")
    names = tool_registry.permitted_names(agent)
    definitions = tool_registry.tool_definitions(names)

    injected = dict(body)
    if definitions:
        injected["tools"] = definitions
        return injected

    if names is None:
        return body

    injected["tools"] = []
    return injected


def _response_status(resp) -> int:
    status = getattr(resp, "status", None)
    if status is None:
        status = getattr(resp, "code", None)
    return status if isinstance(status, int) else 200


def _response_content_type(resp) -> str:
    headers = getattr(resp, "headers", None)
    getter = getattr(headers, "get", None) if headers is not None else None
    content = getter("Content-Type", "text/event-stream") if getter else None
    return content or "text/event-stream"


def _as_bytes(body: dict | None) -> bytes:
    if isinstance(body, bytes):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    if callable(getattr(body, "read", None)):
        raw = body.read()
        if isinstance(raw, bytes):
            return raw
        if isinstance(raw, str):
            return raw.encode("utf-8")
    raise TypeError(
        "a tool-round continuation body must be bytes, str, or expose read(); "
        f"got {type(body).__name__}"
    )


def _merge_tool_call(target: dict[int, dict], fragment: dict) -> None:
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
    if isinstance(function, dict):
        if function.get("name"):
            entry["name"] += function["name"]
        if function.get("arguments"):
            entry["arguments"] += function["arguments"]


def _parse_arguments(call: dict) -> dict:
    raw = call.get("arguments")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


class _BoxTurn:
    def __init__(self):
        self.content_parts: list[str] = []
        self.reasoning_parts: list[str] = []
        self.tool_calls: dict[int, dict] = {}
        self.finish_reason: str | None = None
        self.flushed_parts: int = 0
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
    return choices[0] if choices else {}


def _delta_of(frame: dict) -> dict:
    choice = _choice_of(frame)
    return choice.get("delta") or {}


def _line_carries_tool_call(line: bytes) -> bool:
    fragments = _delta_of(_frame(line)).get("tool_calls")
    return isinstance(fragments, list) and bool(fragments)


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return "".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict)
        )
    return content if isinstance(content, str) else ""


def _content_of(data: bytes) -> str:
    parts = [
        _text_of(_delta_of(_frame(line)).get("content"))
        for line in data.splitlines()
    ]
    return "".join(parts)


def _reasoning_of(data: bytes) -> str:
    parts = [
        _text_of(
            _delta_of(_frame(line)).get("reasoning_content")
            or _delta_of(_frame(line)).get("reasoning")
        )
        for line in data.splitlines()
    ]
    return "".join(parts)


def _split_complete_lines(data: bytes) -> tuple[bytes, bytes]:
    index = data.rfind(b"\n")
    if index == -1:
        return b"", data
    return data[: index + 1], data[index + 1 :]


def _split_at_first_tool_call(chunk: bytes) -> tuple[bytes, list[bytes]]:
    lines = chunk.splitlines(keepends=True)
    total = 0
    for index, line in enumerate(lines):
        if _line_carries_tool_call(line):
            return chunk[:total], lines[index:]
        total += len(line)
    return chunk, []


def _read_box_turn(resp) -> _BoxTurn:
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

        reasoning = _text_of(
            delta.get("reasoning_content") or delta.get("reasoning")
        )
        if reasoning:
            turn.reasoning_parts.append(reasoning)

        fragments = delta.get("tool_calls") or []
        if isinstance(fragments, list):
            for fragment in fragments:
                _merge_tool_call(turn.tool_calls, fragment)

        finish_reason = choice.get("finish_reason")
        if finish_reason:
            turn.finish_reason = finish_reason

    return turn


def _render_sse(chunks: list[dict]) -> bytes:
    lines = ["data: " + json.dumps(chunk) for chunk in chunks]
    lines.append("data: [DONE]")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


def _content_chunk(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}}]}


def _reasoning_chunk(text: str) -> dict:
    return {"choices": [{"delta": {"reasoning_content": text}}]}


def _tool_call_frame(call_id: str, name: str, arguments: str) -> dict:
    return {
        "choices": [{
            "delta": {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": arguments or "{}",
                        },
                    }
                ]
            }
        }]
    }


def _assistant_entry_chunk(entry: dict) -> dict:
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
    def __init__(self, data: bytes):
        self._data = data
        self._sent = False

    def read(self, size=-1) -> bytes:
        if self._sent:
            return b""
        self._sent = True
        return self._data


class _LineSource:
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
        self._pending = b""
        self._relayed_parts: list[str] = []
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
        buffer = self._pending
        while b"\n" not in buffer:
            chunk = self._response.read(size)
            if not chunk:
                break
            buffer += chunk
        return buffer

    def _switch_on(self, chunk: bytes) -> bytes:
        prefix, tail = _split_at_first_tool_call(chunk)

        turn = _BoxTurn()

        current = _content_of(prefix)
        if current:
            self._relayed_parts.append(current)
        prelude = "".join(self._relayed_parts)
        if prelude:
            turn.content_parts.append(prelude)
            turn.flushed_parts = 1

        current_reasoning = _reasoning_of(prefix)
        if current_reasoning:
            self._relayed_reasoning_parts.append(current_reasoning)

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

        return prefix if prefix else self._flush_continuation()

    def _flush_continuation(self) -> bytes:
        if self._continuation is None:
            return b""
        pending, self._continuation = self._continuation, None
        return pending

    def _close_response(self):
        close = getattr(self._response, "close", None)
        if close:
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
        self.mcp_handle = mcp_handle

    @property
    def mcp_channel(self):
        return getattr(self.mcp_handle, "channel", None)

    @property
    def disk_adapter(self):
        ingestion = getattr(self.ingestion, "files", None)
        return ingestion if ingestion is not None else None

    def _turn_client(self, context: dict | None) -> MCPClient | None:
        channel = self.mcp_channel
        if channel is None:
            return None
        return MCPClient(
            _ContextBoundChannel(channel, context),
            agent=(context or {}).get("agent"),
            adapter=self.disk_adapter,
        )

    @property
    def tool_channel_active(self) -> bool:
        return self.mcp_channel is not None and not tool_registry.is_empty()

    def _resolve_context(self, body: dict | None) -> dict | None:
        ingestion = getattr(self, "ingestion", None)
        if ingestion is None or not isinstance(body, dict):
            return None

        context: dict[str, Any] = {}

        try:
            agent = ingestion.deserialize_agent(body)
        except Exception:
            agent = None
        if agent is not None:
            context["agent"] = agent

        if body.get("domain") is not None and body.get("prompt") is not None:
            try:
                repo_name, domain, prompt, _agent = ingestion.deserialize_domain_prompt(body)
            except Exception:
                return context or None

            context["domain"] = domain
            context["prompt"] = prompt
            if repo_name is not None:
                context["repo_name"] = repo_name

        return context or None

    @GET("/api/boot")
    def boot(self, params: dict) -> tuple[int, str, str | dict]:
        try:
            result = self.ingestion.get_projects_boot_map()
        except Exception as ex:
            return (500, "text/plain", f"Boot failed: {ex}")
        return (200, "application/json", {
            "agent": asdict(result["agent"]) if result["agent"] is not None else None,
            "projects": {dirname: asdict(br) for dirname, br in result["projects"].items()},
        })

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
            repo_name, domain, prompt, _agent = self.ingestion.deserialize_domain_prompt(body)
        except ValueError as ex:
            return (400, "text/plain", str(ex))
        except Exception as ex:
            return (500, "text/plain", str(ex))

        try:
            result = self.prompt_service.render_from_entities(repo_name, domain, prompt)
            return (200, "application/json", asdict(result))
        except Exception as ex:
            return (500, "text/plain", str(ex))

    def _open_box(self, path: str, body: dict | None):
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
            return urllib.request.urlopen(req, timeout=BOX_TIMEOUT_SECONDS), None
        except urllib.error.HTTPError as err:
            return None, (
                err.code,
                err.headers.get("Content-Type", "text/plain"),
                err.read(),
            )
        except urllib.error.URLError as err:
            reason = getattr(err.reason, "strerror", None) or str(err.reason)
            return None, (502, "text/plain", _classify_box_failure(reason))
        except TimeoutError as ex:
            return None, (502, "text/plain", _classify_box_failure(f"timed out waiting for the box: {ex}"))

    def _outbound(self, base_body: dict, messages: list) -> dict:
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
        emitted = _BoxTurn()
        entries: list[dict] = []
        rounds = 0
        client = self._turn_client(context)

        while turn.calls:
            if rounds >= MAX_TOOL_ROUNDS:
                break
            rounds += 1

            emitted.content_parts.extend(turn.content_parts[turn.flushed_parts:])
            emitted.reasoning_parts.extend(turn.reasoning_parts[turn.flushed_reasoning:])

            entries.append({
                "kind": "assistant",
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
                if close:
                    close()

        emitted.content_parts.extend(turn.content_parts[turn.flushed_parts:])
        emitted.reasoning_parts.extend(turn.reasoning_parts[turn.flushed_reasoning:])

        if turn.calls:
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
        note: str | None = None,
        entries: list[dict] | None = None,
    ) -> tuple[int, str, Any]:
        chunks: list[dict] = []

        reasoning = turn.reasoning
        if reasoning:
            chunks.append(_reasoning_chunk(reasoning))

        if entries is None:
            chunks.extend(_content_chunk(part) for part in turn.content_parts)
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
        resolved_context = self._resolve_context(body)
        base_body, carried_context = _strip_context(body)
        base_body = inject_system_message(base_body, (resolved_context or {}).get("agent"))

        if body is None or not self.tool_channel_active:
            resp, failure = self._open_box(path, base_body)
            if failure is not None:
                return failure

            monitor = StreamMonitor()
            managed_stream = ManagedStream(resp, monitor)
            return (
                _response_status(resp),
                _response_content_type(resp),
                managed_stream,
            )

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


for _mode_path in MODES:
    POST(_mode_path)(ClankController.proxy_gpu)
