"""OpenAI-compatible chat adapter with streaming, reasoning and tool calls.

Configuration comes from the environment so no credential is written to a file:

* ``OI_WEB_BASE_URL``       default ``http://127.0.0.1:3425/v1``
* ``OI_WEB_MODEL``          default ``group/auto-balance``
* ``OI_WEB_API_KEY``        optional; omitted for local gateways
* ``OI_WEB_TIMEOUT``        optional request timeout in seconds
* ``OI_WEB_REASONING``      reasoning effort: low / medium / high / auto
* ``OI_WEB_STREAM``         ``0`` disables streaming; default on
"""
from __future__ import annotations

import json
import math
import os
from email.utils import parsedate_to_datetime
import queue
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Mapping, Sequence

from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.model_capabilities import (
    ModelCapabilities,
    capabilities_from_catalog,
    catalog_entry,
    resolve_model_capabilities,
)

DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_MODEL = "group/auto-balance"
DEFAULT_OUTPUT_TOKENS = 4096

TOOL_DESCRIPTIONS = {
    "bash": "Run a shell command in the workspace and return stdout/stderr.",
    "read_file": "Read a UTF-8 text file inside the workspace.",
    "write_file": "Write a UTF-8 text file inside the workspace. "
                  "Pass expected_sha256 to guard an overwrite.",
    "list_dir": "List entries of a directory inside the workspace.",
}

# The kernel validates these as numbers. Declaring them as strings makes models
# send "120" and the call is rejected before the executor ever sees it.
INTEGER_ARGUMENTS = frozenset({
    "timeout", "max_chars", "max_turns",
    "max_request_attempts", "max_model_tokens",
})

ARGUMENT_DESCRIPTIONS = {
    "command": "Shell command to run.",
    "timeout": "Timeout in seconds (integer, 1-300); default 60.",
    "path": "Path inside the workspace.",
    "content": "UTF-8 text to write.",
    "max_chars": "Maximum characters to return (integer, default 20000).",
    "expected_sha256": "Expected SHA-256 of the current file; "
                       "use 'missing' for a new file.",
    "task": "Task for the child agent.",
    "label": "Short label for the child.",
    "max_turns": "Maximum model turns for the child (integer).",
    "max_request_attempts": "Maximum model request attempts for the child (integer).",
    "max_model_tokens": "Maximum model tokens for the child (integer).",
}

DeltaCallback = Callable[[str, str], None]


def _clean_text(value: Any) -> str:
    """Drop lone surrogates so the string is safe for UTF-8 files and logs."""
    text = str(value or "")
    return text.encode("utf-8", "replace").decode("utf-8")


def tool_schemas(specs: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build OpenAI function schemas from kernel ToolSpec objects."""
    schemas: list[dict[str, Any]] = []
    for name, spec in specs.items():
        properties = {}
        for field in (*spec.required, *spec.optional):
            entry = {"type": "integer" if field in INTEGER_ARGUMENTS else "string"}
            if field in ARGUMENT_DESCRIPTIONS:
                entry["description"] = ARGUMENT_DESCRIPTIONS[field]
            properties[field] = entry
        schemas.append({
            "type": "function",
            "function": {
                "name": name,
                "description": TOOL_DESCRIPTIONS.get(name, name),
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": list(spec.required),
                },
            },
        })
    return schemas


# 429 is retried by the core control loop so its attempt budget stays exact.
# The adapter owns only the 5xx retry window before a stream emits any delta.
RETRYABLE_STATUS = frozenset({500, 502, 503, 504})
MAX_RETRY_DELAY = 8.0


def _retry_after_seconds(value) -> float | None:
    """Parse numeric or HTTP-date Retry-After values, bounded to our wait cap."""
    if value is None:
        return None
    text = str(value).strip()
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(text)
            if retry_at.tzinfo is None:
                return None
            seconds = retry_at.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(seconds, MAX_RETRY_DELAY)


def _retry_delay(attempt: int, retry_after: float | None) -> float:
    delay = min(MAX_RETRY_DELAY, float(2 ** attempt))
    if retry_after:
        delay = max(delay, retry_after)
    return delay


def _sleep_with_cancel(seconds: float, cancel_event) -> None:
    deadline = time.monotonic() + seconds
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ModelRequestError("request cancelled by user",
                                    kind=ModelErrorKind.UNKNOWN, retryable=False)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.05, remaining))


def _coerce_kind(status: int) -> tuple[ModelErrorKind, bool]:
    """Map an HTTP status to a typed failure kind and retryability."""
    if status == 401 or status == 403:
        return ModelErrorKind.AUTHENTICATION, False
    if status == 429:
        return ModelErrorKind.RATE_LIMIT, True
    if status >= 500:
        return ModelErrorKind.SERVER, True
    if status == 408:
        return ModelErrorKind.TIMEOUT, True
    return ModelErrorKind.INVALID_REQUEST, False


class OpenAIChatAdapter:
    """One request per call; streams deltas while assembling a ModelResponse."""

    def __init__(self, *, base_url: str | None = None, model: str | None = None,
                 api_key: str | None = None, timeout: float | None = None,
                 max_output_tokens: int | None = None,
                 tool_specs: Mapping[str, Any] | None = None,
                 stream: bool | None = None,
                 reasoning_effort: str | None = None,
                 on_delta: DeltaCallback | None = None) -> None:
        self.base_url = (base_url or os.environ.get("OI_WEB_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("OI_WEB_MODEL") or DEFAULT_MODEL
        self.api_key = api_key if api_key is not None else os.environ.get("OI_WEB_API_KEY", "")
        self.timeout = float(timeout or os.environ.get("OI_WEB_TIMEOUT") or 180.0)
        self.retries = max(1, int(os.environ.get("OI_WEB_RETRIES", "3")))
        self._explicit_output_limit = max_output_tokens is not None
        self.output_token_limit = max_output_tokens or DEFAULT_OUTPUT_TOKENS
        self.tool_schemas = tool_schemas(tool_specs) if tool_specs else []
        self.capabilities: ModelCapabilities | None = None
        self.endpoint = "/chat/completions"
        self.extra_headers: dict[str, str] = {}
        if stream is None:
            stream = os.environ.get("OI_WEB_STREAM", "1").strip() not in {"0", "false", "off"}
        self.stream = bool(stream)
        self.reasoning_effort = (
            reasoning_effort if reasoning_effort is not None
            else os.environ.get("OI_WEB_REASONING", "")).strip()
        self.on_delta = on_delta
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_ttft: float | None = None
        self.last_payload: dict[str, Any] | None = None
        self.last_request_messages: list[dict[str, Any]] = []
        self.last_streamed = False
        # The HTTP response currently being read. Closing it from another
        # thread is the only way to unblock a stream that sends no chunks.
        self._active_lock = threading.Lock()
        self._active_response: Any | None = None

    def _track_response(self, response: Any) -> None:
        with self._active_lock:
            self._active_response = response

    def _untrack_response(self, response: Any) -> None:
        with self._active_lock:
            if self._active_response is response:
                self._active_response = None

    def interrupt(self) -> bool:
        """Close the in-flight HTTP response; a stalled read unblocks at once.

        ``response.close()`` alone can block on the buffered reader's lock held
        by the reading thread.  Closing the raw socket bypasses that lock and
        makes the pending ``recv`` return immediately; the reading thread's own
        context manager then closes the response.
        """
        with self._active_lock:
            response = self._active_response
            self._active_response = None
        if response is None:
            return False
        try:
            sock = response.fp.raw._sock
            sock.close()
        except Exception:
            try:
                response.close()
            except Exception:
                pass
        return True

    # -- catalog ------------------------------------------------------
    def _get_json(self, path: str) -> dict[str, Any]:
        request = urllib.request.Request(f"{self.base_url}{path}", method="GET")
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        with urllib.request.urlopen(request, timeout=min(self.timeout, 30.0)) as response:
            return json.loads(response.read().decode("utf-8"))

    def discover(self) -> ModelCapabilities | None:
        """Read /v1/models and adopt this model's advertised capabilities."""
        try:
            body = self._get_json("/models")
        except Exception:
            return None
        entry = catalog_entry(body, self.model)
        if entry is None:
            return None
        extracted = capabilities_from_catalog(entry)
        if not extracted:
            return None
        capabilities = resolve_model_capabilities(catalog=extracted)
        self.apply_capabilities(capabilities)
        return capabilities

    def apply_capabilities(self, capabilities: ModelCapabilities) -> None:
        self.capabilities = capabilities
        limit = capabilities.max_output_tokens
        if limit and not self._explicit_output_limit:
            self.output_token_limit = limit

    # -- transport ----------------------------------------------------
    def _open(self, payload: Mapping[str, Any], path: str | None = None,
              cancel_event: Any | None = None,
              attempt_guard: Callable[[], bool] | None = None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", **self.extra_headers}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request_path = path or self.endpoint
        url = f"{self.base_url}{request_path}"
        retry_allowed = request_path == self.endpoint
        attempts = self.retries if retry_allowed else 1
        last_error: ModelRequestError | None = None
        for attempt in range(attempts):
            if attempt > 0 and attempt_guard is not None and not attempt_guard():
                raise ModelRequestError(
                    "model request attempt budget exhausted",
                    kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False)
            if cancel_event is not None and cancel_event.is_set():
                raise ModelRequestError("request cancelled by user",
                                        kind=ModelErrorKind.UNKNOWN, retryable=False)
            request = urllib.request.Request(url, data=data,
                                             headers=headers, method="POST")
            try:
                return urllib.request.urlopen(request, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                kind, retryable = _coerce_kind(exc.code)
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:400]
                except Exception:
                    pass
                retry_after = _retry_after_seconds(
                    exc.headers.get("Retry-After") if exc.headers else None)
                last_error = ModelRequestError(
                    f"HTTP {exc.code}: {detail}", kind=kind,
                    retryable=retryable, status_code=exc.code,
                    retry_after=retry_after)
                if (exc.code not in RETRYABLE_STATUS
                        or attempt + 1 >= attempts):
                    raise last_error from exc
                _sleep_with_cancel(
                    _retry_delay(attempt, retry_after), cancel_event)
            except TimeoutError as exc:
                raise ModelRequestError(
                    "request timed out", kind=ModelErrorKind.TIMEOUT,
                    retryable=True) from exc
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", exc)
                timed_out = (isinstance(reason, TimeoutError)
                             or "timed out" in str(reason))
                raise ModelRequestError(
                    f"connection failed: {reason}",
                    kind=(ModelErrorKind.TIMEOUT if timed_out
                          else ModelErrorKind.CONNECTION),
                    retryable=True) from exc
        if last_error is not None:
            raise last_error
        raise ModelRequestError("request failed", kind=ModelErrorKind.UNKNOWN)

    def _post(self, payload: Mapping[str, Any],
              path: str | None = None,
              cancel_event: Any | None = None,
              attempt_guard: Callable[[], bool] | None = None) -> dict[str, Any]:
        with self._open(payload, path, cancel_event, attempt_guard) as response:
            self._track_response(response)
            try:
                return json.loads(response.read().decode("utf-8"))
            finally:
                self._untrack_response(response)

    def _stream_chunks(self, payload: Mapping[str, Any], cancel_event: Any | None = None,
                       attempt_guard: Callable[[], bool] | None = None):
        """Yield decoded SSE chunks; a non-SSE reply is yielded as one blocking body.

        Reads happen on a helper thread so the consumer can poll for
        cancellation even when the server sends no bytes for a long time.
        """
        items: queue.Queue[tuple[str, Any]] = queue.Queue()
        stop = threading.Event()

        def read() -> None:
            try:
                with self._open(payload, cancel_event=cancel_event,
                                 attempt_guard=attempt_guard) as response:
                    self._track_response(response)
                    try:
                        content_type = (response.headers.get("Content-Type") or "").lower()
                        if "text/event-stream" not in content_type:
                            body = json.loads(response.read().decode("utf-8"))
                            items.put(("chunk", {"__blocking__": body}))
                            return
                        for raw in response:
                            if stop.is_set():
                                return
                            line = raw.decode("utf-8", "replace").strip()
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                return
                            try:
                                chunk = json.loads(data)
                            except ValueError:
                                continue
                            if isinstance(chunk, Mapping):
                                items.put(("chunk", chunk))
                    finally:
                        self._untrack_response(response)
            except BaseException as exc:
                items.put(("error", exc))
            finally:
                items.put(("done", None))

        reader = threading.Thread(target=read, daemon=True,
                                  name="web-chat-stream")
        reader.start()
        try:
            while True:
                try:
                    kind, value = items.get(timeout=0.2)
                except queue.Empty:
                    self._raise_if_cancelled(cancel_event)
                    continue
                if kind == "chunk":
                    yield value
                elif kind == "error":
                    raise value
                else:
                    return
        finally:
            stop.set()

    def _emit_delta(self, stream: str, text: str) -> None:
        if self.on_delta is None or not text:
            return
        try:
            self.on_delta(stream, text)
        except Exception:
            pass

    @staticmethod
    def _raise_if_cancelled(cancel_event: Any) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise ModelRequestError("request cancelled by user",
                                    kind=ModelErrorKind.UNKNOWN, retryable=False)

    # -- protocol -----------------------------------------------------
    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._complete(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context) -> ModelResponse:
        cancel_event = getattr(request_context, "cancel_event", None)
        self._raise_if_cancelled(cancel_event)
        reserve = getattr(request_context, "reserve_attempt", None)
        if callable(reserve) and not reserve():
            # The kernel's budget callback returned False: no request may be
            # sent, and the failure is terminal rather than retryable.
            raise ModelRequestError(
                "model request attempt budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False)
        limit = getattr(request_context, "max_output_tokens", None)
        effort = getattr(request_context, "reasoning_effort", None)
        allow_tool_calls = getattr(request_context, "allow_tool_calls", True)
        self._raise_if_cancelled(cancel_event)
        return self._complete(messages, limit, effort=effort,
                              cancel_event=cancel_event,
                              attempt_guard=reserve if callable(reserve) else None,
                              allow_tool_calls=allow_tool_calls)

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_tokens: int | None,
                  effort: str | None = None,
                  cancel_event: Any | None = None,
                  attempt_guard: Callable[[], bool] | None = None,
                  allow_tool_calls: bool = True) -> ModelResponse:
        self._raise_if_cancelled(cancel_event)
        started = time.monotonic()
        requested = max_tokens or self.output_token_limit
        ceiling = self.capabilities.max_output_tokens if self.capabilities else None
        if ceiling:
            requested = min(requested, ceiling)
        payload = {
            "model": self.model,
            "messages": [dict(item) for item in messages],
            "max_tokens": requested,
        }
        self.last_request_messages = payload["messages"]
        supports_tools = (self.capabilities.supports_tools
                          if self.capabilities is not None else True)
        if self.tool_schemas and supports_tools and allow_tool_calls:
            payload["tools"] = self.tool_schemas
            payload["tool_choice"] = "auto"
        selected_effort = effort if effort is not None else self.reasoning_effort
        if selected_effort and selected_effort != "auto":
            payload["reasoning_effort"] = selected_effort
        if not self.stream:
            if attempt_guard is None:
                return self._blocking_response(
                    payload, started, cancel_event=cancel_event)
            return self._blocking_response(
                payload, started, cancel_event=cancel_event,
                attempt_guard=attempt_guard)
        if attempt_guard is None:
            return self._stream_response(
                payload, started, cancel_event=cancel_event)
        return self._stream_response(
            payload, started, cancel_event=cancel_event,
            attempt_guard=attempt_guard)

    def _blocking_response(self, payload: Mapping[str, Any],
                           started: float,
                           cancel_event: Any | None = None,
                           attempt_guard: Callable[[], bool] | None = None) -> ModelResponse:
        self._raise_if_cancelled(cancel_event)
        if attempt_guard is None:
            body = self._post(payload, cancel_event=cancel_event)
        else:
            body = self._post(payload, cancel_event=cancel_event,
                              attempt_guard=attempt_guard)
        self._raise_if_cancelled(cancel_event)
        elapsed = time.monotonic() - started
        self.last_payload = body
        self.last_streamed = False
        return self._response_from_blocking(body, elapsed)

    def _stream_response(self, payload: Mapping[str, Any],
                         started: float,
                         cancel_event: Any | None = None,
                         attempt_guard: Callable[[], bool] | None = None) -> ModelResponse:
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        stream_payload["stream_options"] = {"include_usage": True}
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        finish_reason = ""
        first_chunk_at: float | None = None
        self.last_streamed = True
        chunks = (self._stream_chunks(stream_payload, cancel_event=cancel_event)
                  if attempt_guard is None else
                  self._stream_chunks(stream_payload, cancel_event=cancel_event,
                                      attempt_guard=attempt_guard))
        for chunk in chunks:
            self._raise_if_cancelled(cancel_event)
            if "__blocking__" in chunk:
                elapsed = time.monotonic() - started
                self.last_payload = chunk["__blocking__"]
                self.last_streamed = False
                return self._response_from_blocking(chunk["__blocking__"], elapsed)
            if first_chunk_at is None:
                first_chunk_at = time.monotonic()
            if isinstance(chunk.get("usage"), Mapping):
                usage = dict(chunk["usage"])
            for choice in chunk.get("choices") or []:
                if not isinstance(choice, Mapping):
                    continue
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta") or {}
                if not isinstance(delta, Mapping):
                    continue
                content = delta.get("content")
                if content:
                    text_parts.append(str(content))
                    self._emit_delta("content", str(content))
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    reasoning_parts.append(str(reasoning))
                    self._emit_delta("reasoning", str(reasoning))
                for item in delta.get("tool_calls") or []:
                    if not isinstance(item, Mapping):
                        continue
                    index = int(item.get("index") or 0)
                    entry = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                    if item.get("id"):
                        entry["id"] = str(item["id"])
                    function = item.get("function") or {}
                    if isinstance(function, Mapping):
                        if function.get("name"):
                            entry["name"] += str(function["name"])
                        if function.get("arguments"):
                            entry["arguments"] += str(function["arguments"])
        elapsed = time.monotonic() - started
        text = _clean_text("".join(text_parts))
        reasoning = _clean_text("".join(reasoning_parts))
        tool_calls = self._parse_tool_calls([
            {"id": entry["id"] or f"call_{index}", "type": "function",
             "function": {"name": entry["name"], "arguments": entry["arguments"]}}
            for index, entry in sorted(calls.items()) if entry["name"]])
        self.last_payload = {"streamed": True}
        return self._assemble(
            text=text, reasoning=reasoning, tool_calls=tool_calls,
            finish_reason=finish_reason or "stop",
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            elapsed=elapsed,
            ttft=(first_chunk_at - started) if first_chunk_at else None,
            streaming=True)

    def _response_from_blocking(self, body: Mapping[str, Any],
                                elapsed: float) -> ModelResponse:
        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = body.get("usage") or {}
        tool_calls = self._parse_tool_calls(message.get("tool_calls"))
        return self._assemble(
            text=_clean_text(message.get("content")),
            reasoning=_clean_text(message.get("reasoning_content")
                                  or message.get("reasoning") or ""),
            tool_calls=tool_calls,
            finish_reason=str(choice.get("finish_reason") or "stop"),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            elapsed=elapsed, ttft=elapsed, streaming=False)

    def _assemble(self, *, text: str, reasoning: str, tool_calls: Sequence[ToolCall],
                  finish_reason: str, input_tokens: Any, output_tokens: Any,
                  elapsed: float, ttft: float | None,
                  streaming: bool,
                  extra_metrics: Mapping[str, Any] | None = None) -> ModelResponse:
        message = {"content": text}
        if reasoning:
            message["reasoning_content"] = reasoning
        history_item = self._history_item(message, text, tool_calls)
        self.calls += 1
        self.input_tokens += int(input_tokens or 0)
        self.output_tokens += int(output_tokens or 0)
        self.last_ttft = ttft if ttft is not None else elapsed
        return ModelResponse(
            text=text,
            tool_calls=tuple(tool_calls),
            history_items=(history_item,),
            finish_reason=finish_reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_attempts=1,
            reasoning=reasoning,
            metrics={"ttft_seconds": self.last_ttft, "model": self.model,
                     "stream": streaming, "elapsed_seconds": round(elapsed, 3),
                     **(dict(extra_metrics) if extra_metrics else {})},
        )

    @staticmethod
    def _parse_tool_calls(raw: Any) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index, item in enumerate(raw or []):
            if not isinstance(item, Mapping):
                continue
            function = item.get("function") or {}
            name = str(function.get("name") or "")
            if not name:
                continue
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments or "{}")
                except ValueError:
                    arguments = {"_raw": arguments}
            if not isinstance(arguments, Mapping):
                arguments = {}
            calls.append(ToolCall(
                id=str(item.get("id") or f"call_{index}"),
                name=name, arguments=dict(arguments), ordinal=index,
                native=dict(item)))
        return tuple(calls)

    @staticmethod
    def _history_item(message: Mapping[str, Any], text: str,
                      calls: Sequence[ToolCall]) -> dict[str, Any]:
        item: dict[str, Any] = {"role": "assistant", "content": text}
        if calls:
            item["tool_calls"] = [
                {"id": call.id, "type": "function",
                 "function": {"name": call.name,
                              "arguments": json.dumps(dict(call.arguments),
                                                      ensure_ascii=False)}}
                for call in calls]
        if message.get("reasoning_content"):
            item["reasoning_content"] = message.get("reasoning_content")
        return item

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                output_tokens: int = 0) -> int:
        chars = len(json.dumps([dict(item) for item in messages], ensure_ascii=False))
        return max(1, chars // 4) + max(0, int(output_tokens))

    def format_tool_results(self, results: Sequence[ToolResult]) -> Sequence[Mapping[str, Any]]:
        return [{"role": "tool", "tool_call_id": result.call_id,
                 "content": result.output or result.error or ""}
                for result in results]
