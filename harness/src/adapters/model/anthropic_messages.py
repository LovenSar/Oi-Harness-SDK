"""Anthropic Messages adapter (``POST /v1/messages``).

Translates the kernel's OpenAI-shaped message list into Anthropic content
blocks and back:

* ``system`` messages become the top-level ``system`` field;
* ``tool`` messages become ``tool_result`` blocks inside a user turn;
* assistant ``tool_calls`` become ``tool_use`` blocks;
* ``thinking_delta`` / ``text_delta`` / ``input_json_delta`` stream as the
  kernel's reasoning/content deltas.

Thinking levels are a provider detail: the adapter maps the neutral
``reasoning_effort`` hint to a ``thinking.budget_tokens`` value.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from oi_core.contracts import ToolCall, _decode_tool_arguments
from oi_core.errors import ModelResponseErrorKind
from oi_core.model_capabilities import CapabilitySource, ModelCapabilities
from oi_core.transport import loads

from .openai_chat import (
    _REQUEST_CANCEL,
    _REQUEST_RESERVE,
    OpenAIChatAdapter,
    _stream_error_from_payload,
)

ANTHROPIC_VERSION = "2023-06-01"

THINKING_BUDGETS = {
    "low": 1024,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 16384,
    "ultra": 32768,
}

_STOP_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "pause_turn": "stop",
    "refusal": "refusal",
}

# Fallback for endpoints without a capability catalog (the native Anthropic
# API historically exposes /v1/models with ids only).  Values are conservative
# and marked ASSUMED: the catalog, when present, always wins.
STATIC_CAPABILITIES: dict[str, ModelCapabilities] = {
    "claude-fable-5-1": ModelCapabilities(
        context_window_tokens=1_000_000, max_output_tokens=64_000,
        supports_tools=True, supports_reasoning=True,
        reasoning_levels=("low", "medium", "high", "max"),
        supports_streaming=True, source=CapabilitySource.ASSUMED,
        assumed_fields=("static_fallback",)),
    "claude-opus-5-5": ModelCapabilities(
        context_window_tokens=200_000, max_output_tokens=64_000,
        supports_tools=True, supports_reasoning=True,
        reasoning_levels=("low", "medium", "high", "max"),
        supports_streaming=True, source=CapabilitySource.ASSUMED,
        assumed_fields=("static_fallback",)),
    "claude-sonnet-5-5": ModelCapabilities(
        context_window_tokens=200_000, max_output_tokens=64_000,
        supports_tools=True, supports_reasoning=True,
        reasoning_levels=("low", "medium", "high", "max"),
        supports_streaming=True, source=CapabilitySource.ASSUMED,
        assumed_fields=("static_fallback",)),
    "claude-haiku-5-5": ModelCapabilities(
        context_window_tokens=200_000, max_output_tokens=8_192,
        supports_tools=True, supports_reasoning=True,
        reasoning_levels=("low", "medium", "high"),
        supports_streaming=True, source=CapabilitySource.ASSUMED,
        assumed_fields=("static_fallback",)),
}


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _usage_fields(usage: Any, citations: list[dict[str, Any]]) -> dict[str, Any]:
    """Translate the final per-field Messages counters into inclusive kernel input."""
    data = usage if isinstance(usage, Mapping) else {}
    metrics: dict[str, Any] = {"citations": citations} if citations else {}
    total = _token_count(data.get("input_tokens"))
    for name in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        if name in data and total is not None:
            count = _token_count(data[name])
            total = _token_count(total + count) if count is not None else None
    if total is not None and "cache_read_input_tokens" in data:
        metrics["cache_read_tokens"] = data["cache_read_input_tokens"]
    return dict(input_tokens=total, output_tokens=_token_count(data.get("output_tokens")),
                extra_metrics=metrics)


def _is_refusal_stop(stop_reason: str, stop_details: Any) -> bool:
    return stop_reason == "refusal" or (
        isinstance(stop_details, Mapping) and stop_details.get("type") == "refusal"
    )


def _has_output(chunk: Mapping[str, Any]) -> bool:
    """Count only generated text, thinking or tool content, never a heartbeat or envelope."""
    if chunk.get("type") == "content_block_start":
        block = chunk.get("content_block")
        fields = {"text": "text", "thinking": "thinking", "tool_use": "name"}
    elif chunk.get("type") == "content_block_delta":
        block = chunk.get("delta")
        fields = {"text_delta": "text", "thinking_delta": "thinking", "input_json_delta": "partial_json"}
    else:
        return False
    if not isinstance(block, Mapping) or not isinstance(block.get("type"), str):
        return False
    key = fields.get(block["type"])
    return key is not None and isinstance(block.get(key), str) and bool(block[key])


class MessageDeltaCounts:
    """Count non-empty text and tool JSON fragments, never their contents."""

    def __init__(self) -> None:
        self._sizes = dict(text_chunks=0, text_chars=0, tool_chunks=0, tool_chars=0)
        self._valid = True

    def add(self, delta: Any) -> None:
        if not isinstance(delta, Mapping) or not isinstance(delta.get("type"), str):
            self._valid = False
            return
        kind = delta.get("type")
        if kind == "text_delta":
            key, value = "text", delta.get("text")
        elif kind == "input_json_delta":
            key, value = "tool", delta.get("partial_json")
        else:
            return
        if not isinstance(value, str):
            self._valid = False
        elif value:
            self._sizes[key + "_chunks"] += 1
            self._sizes[key + "_chars"] += len(value)

    def snapshot(self) -> dict[str, int] | None:
        return self._sizes.copy() if self._valid else None


class _MessagesClock:
    """Measure one observable Messages envelope without retaining any content."""

    def __init__(self) -> None:
        self.start: float | None = None
        self.first_delta: float | None = None
        self.stop: float | None = None
        self.has_reason = False
        self.valid = True
        self.deltas = MessageDeltaCounts()

    def observe(self, chunk: Mapping[str, Any]) -> None:
        kind = chunk.get("type")
        if not self.valid:
            return
        if kind == "message_start":
            if self.start is not None or not isinstance(chunk.get("message"), Mapping):
                self.valid = False
            else:
                self.start = time.monotonic()
        elif kind in ("content_block_start", "content_block_stop", "content_block_delta",
                      "message_delta", "message_stop"):
            if self.start is None or self.stop is not None:
                self.valid = False
            elif kind == "content_block_delta":
                if self.first_delta is None:
                    self.first_delta = time.monotonic()
                self.deltas.add(chunk.get("delta"))
            elif kind == "message_delta":
                delta = chunk.get("delta")
                if delta is not None and not isinstance(delta, Mapping):
                    self.valid = False
                    return
                reason = delta.get("stop_reason") if isinstance(delta, Mapping) else None
                if isinstance(reason, str) and reason.strip():
                    self.has_reason = True
            elif kind == "message_stop":
                self.stop = time.monotonic()

    def metrics(self, started: float) -> dict[str, Any]:
        if not self.valid or self.start is None or self.stop is None or not self.has_reason:
            return {"stream_complete": False}
        result = dict(stream_complete=True, stream_start_ms=round((self.start - started) * 1000),
                      stream_ms=round((self.stop - self.start) * 1000))
        if self.first_delta is not None:
            result["first_delta_ms"] = round((self.first_delta - self.start) * 1000)
        counts = self.deltas.snapshot()
        if counts is not None:
            result["delta_counts"] = counts
        return result


class _BufferedResponse:
    """Context-managed byte response wrapper preserving ``.read()``."""

    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "_BufferedResponse":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class AnthropicMessagesAdapter(OpenAIChatAdapter):
    """Kernel adapter for the Anthropic Messages protocol."""

    supports_midstream_replay = False

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.endpoint = "/messages"
        self.extra_headers = {"anthropic-version": ANTHROPIC_VERSION}
        if self.api_key:
            # Native Anthropic uses x-api-key; OpenAI-compatible gateways
            # accept both headers, so sending both is harmless.
            self.extra_headers["x-api-key"] = self.api_key

    # -- request shaping ----------------------------------------------
    def _anthropic_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for schema in self.tool_schemas:
            function = schema.get("function") or {}
            tools.append({
                "name": function.get("name"),
                "description": function.get("description") or "",
                "input_schema": function.get("parameters")
                or {"type": "object", "properties": {}},
            })
        return tools

    @staticmethod
    def _convert_messages(messages: Sequence[Mapping[str, Any]]
                          ) -> tuple[list[str], list[dict[str, Any]]]:
        """Split system text and fold tool messages into tool_result blocks."""
        system: list[str] = []
        converted: list[dict[str, Any]] = []

        def append(role: str, blocks: list[dict[str, Any]]) -> None:
            if not blocks:
                return
            if converted and converted[-1]["role"] == role:
                converted[-1]["content"].extend(blocks)
            else:
                converted.append({"role": role, "content": list(blocks)})

        for message in messages:
            role = str(message.get("role") or "user")
            if role == "system":
                text = str(message.get("content") or "")
                if text:
                    system.append(text)
                continue
            if role == "tool":
                block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": str(message.get("tool_call_id") or ""),
                    "content": str(message.get("content") or ""),
                }
                if message.get("is_error") is True:
                    block["is_error"] = True
                append("user", [block])
                continue
            blocks: list[dict[str, Any]] = []
            content = message.get("content")
            if isinstance(content, list):
                # Already in Anthropic block form (for example a document or
                # image block built by the caller); pass it through, omitting
                # empty text blocks that Anthropic rejects with HTTP 400.
                blocks.extend(
                    dict(block) for block in content
                    if isinstance(block, Mapping)
                    and not (block.get("type") == "text"
                             and not str(block.get("text") or ""))
                )
            elif content:
                text = str(content)
                if text:
                    blocks.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                if not isinstance(function, Mapping):
                    continue
                raw_arguments = function.get("arguments")
                arguments, _argument_error = _decode_tool_arguments(
                    raw_arguments, decoder=loads if isinstance(raw_arguments, str) else None,
                    missing="arguments" not in function)
                blocks.append({
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""),
                    "input": dict(arguments),
                })
            if blocks:
                append("assistant" if role == "assistant" else "user", blocks)
        return system, converted

    def _payload(self, messages: Sequence[Mapping[str, Any]],
                 max_tokens: int | None, effort: str | None,
                 allow_tool_calls: bool = True) -> dict[str, Any]:
        system, converted = self._convert_messages(messages)
        requested = max_tokens or self.output_token_limit
        ceiling = self.capabilities.max_output_tokens if self.capabilities else None
        if ceiling:
            requested = min(requested, ceiling)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": converted,
            "max_tokens": requested,
        }
        if system:
            payload["system"] = "\n\n".join(system)
        if allow_tool_calls and self._tools_allowed() and self.tool_schemas:
            payload["tools"] = self._anthropic_tools()
        selected = effort if effort is not None else self.reasoning_effort
        budget = THINKING_BUDGETS.get(selected or "")
        if budget and budget < requested:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        return payload

    # -- protocol -----------------------------------------------------
    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_tokens: int | None,
                  effort: str | None = None,
                  cancel_event: Any = None,
                  attempt_guard: Callable[[], bool] | None = None,
                  allow_tool_calls: bool = True) -> Any:
        def run() -> Any:
            self._raise_if_cancelled(cancel_event, request_attempts=0)
            started = time.monotonic()
            payload = self._payload(
                messages, max_tokens, effort, allow_tool_calls=allow_tool_calls
            )
            self.last_request_messages = [
                {"role": item["role"], "content": item["content"]}
                for item in payload["messages"]]
            if not self.stream:
                cancel_token = (
                    _REQUEST_CANCEL.set(cancel_event)
                    if cancel_event is not None and _REQUEST_CANCEL.get() is None
                    else None
                )
                reserve_token = (
                    _REQUEST_RESERVE.set(attempt_guard)
                    if attempt_guard is not None and _REQUEST_RESERVE.get() is None
                    else None
                )
                try:
                    body = self._post(payload)
                finally:
                    if reserve_token is not None:
                        _REQUEST_RESERVE.reset(reserve_token)
                    if cancel_token is not None:
                        _REQUEST_CANCEL.reset(cancel_token)
                self._raise_if_cancelled(
                    cancel_event, request_attempts=self._current_attempts()
                )
                self.last_payload = body
                self.last_streamed = False
                return self._from_message(body, time.monotonic() - started, False)
            return self._stream_response(
                payload,
                started,
                cancel_event=cancel_event,
                attempt_guard=attempt_guard,
            )

        return self._invoke_with_timing(run)

    # -- response shaping ---------------------------------------------
    def _from_message(self, body: Mapping[str, Any], elapsed: float,
                      streaming: bool) -> "Any":
        if body.get("type") == "error" or body.get("error") is not None:
            err_obj = body.get("error") if body.get("error") is not None else body
            raise _stream_error_from_payload(
                err_obj,
                emitted_partial=False,
                request_attempts=self._current_attempts(),
            )
        content = body.get("content") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        refusal_parts: list[str] = []
        citations: list[dict[str, Any]] = []
        calls: list[ToolCall] = []
        for index, block in enumerate(content):
            if not isinstance(block, Mapping):
                continue
            kind = block.get("type")
            if kind == "text":
                text_parts.append(str(block.get("text") or ""))
                citations.extend(dict(item) for item in block.get("citations") or []
                                 if isinstance(item, Mapping))
            elif kind == "refusal":
                refusal_parts.append(str(block.get("refusal") or block.get("text") or ""))
            elif kind == "thinking":
                reasoning_parts.append(str(block.get("thinking") or ""))
            elif kind == "tool_use":
                arguments, argument_error = _decode_tool_arguments(
                    block.get("input"), missing="input" not in block)
                calls.append(ToolCall(
                    id=str(block.get("id") or f"call_{index}"),
                    name=str(block.get("name") or ""),
                    arguments=arguments, ordinal=index, native=dict(block),
                    argument_error=argument_error))
        stop_reason = str(body.get("stop_reason") or "")
        refusal = _is_refusal_stop(stop_reason, body.get("stop_details"))
        error_kind = (ModelResponseErrorKind.MODEL_REFUSAL.value if refusal else "")
        text = "".join(text_parts) or "".join(refusal_parts)
        return self._assemble(
            text=text, reasoning="".join(reasoning_parts),
            tool_calls=tuple(calls),
            finish_reason=("refusal" if refusal
                           else _STOP_REASONS.get(stop_reason, "stop")),
            elapsed=elapsed, ttft=None, streaming=streaming,
            **_usage_fields(body.get("usage"), citations),
            request_attempts=self._current_attempts(), blocked=refusal,
            error_kind=error_kind)

    def _stream_response(self, payload: Mapping[str, Any], started: float,
                         cancel_event: Any = None,
                         attempt_guard: Callable[[], bool] | None = None) -> "Any":
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        blocks: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        citations: list[dict[str, Any]] = []
        stop_reason = ""
        refusal_parts: list[str] = []
        first_chunk_at: float | None = None
        clock = _MessagesClock()
        emitted_partial = False
        self.last_streamed = True
        reserve_token = (
            _REQUEST_RESERVE.set(attempt_guard)
            if attempt_guard is not None and _REQUEST_RESERVE.get() is None
            else None
        )
        try:
            for chunk in self._stream_chunks(stream_payload, cancel_event=cancel_event):
                self._raise_if_cancelled(
                    cancel_event, request_attempts=self._current_attempts()
                )
                if "__blocking__" in chunk:
                    elapsed = time.monotonic() - started
                    self.last_payload = chunk["__blocking__"]
                    self.last_streamed = False
                    return self._from_message(chunk["__blocking__"], elapsed, False)
                kind = chunk.get("type")
                if kind == "error" or chunk.get("error") is not None:
                    err_obj = chunk.get("error") if chunk.get("error") is not None else chunk
                    raise _stream_error_from_payload(
                        err_obj,
                        emitted_partial=emitted_partial,
                        request_attempts=self._current_attempts(),
                    )
                clock.observe(chunk)
                if first_chunk_at is None and _has_output(chunk):
                    first_chunk_at = time.monotonic()
                if kind == "message_start":
                    message = chunk.get("message")
                    initial = message.get("usage") if isinstance(message, Mapping) else None
                    if isinstance(initial, Mapping):
                        usage.update(initial)
                elif kind == "content_block_start":
                    index = int(chunk.get("index") or 0)
                    block = chunk.get("content_block") or {}
                    if block.get("type") == "refusal":
                        refusal_parts.append(str(block.get("refusal") or block.get("text") or ""))
                    blocks[index] = {
                        "type": block.get("type"),
                        "text": str(block.get("text") or ""),
                        "thinking": str(block.get("thinking") or ""),
                        "id": str(block.get("id") or ""),
                        "name": str(block.get("name") or ""),
                        "json": "",
                        "json_received": False,
                    }
                elif kind == "content_block_delta":
                    index = int(chunk.get("index") or 0)
                    delta = chunk.get("delta")
                    if not isinstance(delta, Mapping):
                        raise _stream_error_from_payload(
                            "invalid content_block_delta", emitted_partial=emitted_partial,
                            request_attempts=self._current_attempts(),
                        )
                    target = blocks.setdefault(index, {"type": "text", "text": "",
                                                       "thinking": "", "id": "",
                                                       "name": "", "json": "",
                                                       "json_received": False})
                    delta_type = delta.get("type")
                    if delta_type == "text_delta":
                        piece = str(delta.get("text") or "")
                        target["text"] += piece
                        if piece:
                            emitted_partial = True
                            self._emit_delta("content", piece)
                    elif delta_type == "thinking_delta":
                        piece = str(delta.get("thinking") or "")
                        target["thinking"] += piece
                        if piece:
                            emitted_partial = True
                            self._emit_delta("reasoning", piece)
                    elif delta_type == "input_json_delta":
                        target["json_received"] = True
                        target["json"] += str(delta.get("partial_json") or "")
                    elif delta_type == "citations_delta":
                        citation = delta.get("citation")
                        if isinstance(citation, Mapping):
                            citations.append(dict(citation))
                elif kind == "message_delta":
                    delta = chunk.get("delta")
                    if isinstance(delta, Mapping):
                        candidate_reason = str(delta.get("stop_reason") or stop_reason)
                        if _is_refusal_stop(candidate_reason, delta.get("stop_details")):
                            stop_reason = "refusal"
                        else:
                            stop_reason = candidate_reason
                    # A gateway can revise the provisional input count downwards.
                    # Retain omitted fields, replace repeated cumulative counters.
                    if isinstance(chunk.get("usage"), Mapping):
                        usage.update(chunk["usage"])
        finally:
            if reserve_token is not None:
                _REQUEST_RESERVE.reset(reserve_token)
        elapsed = time.monotonic() - started
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: list[ToolCall] = []
        for index in sorted(blocks):
            block = blocks[index]
            if block.get("type") == "text":
                text_parts.append(block["text"])
            elif block.get("type") == "thinking":
                reasoning_parts.append(block["thinking"])
            elif block.get("type") == "tool_use":
                raw = block.get("json") or ""
                arguments, argument_error = _decode_tool_arguments(
                    raw, decoder=loads, missing=not block.get("json_received", False))
                calls.append(ToolCall(
                    id=block.get("id") or f"call_{index}",
                    name=block.get("name") or "",
                    arguments=arguments, ordinal=index,
                    argument_error=argument_error))
        self.last_payload = {"streamed": True, "stop_reason": stop_reason}
        fields = _usage_fields(usage, citations)
        fields["extra_metrics"].update(clock.metrics(started))
        refusal = stop_reason == "refusal"
        error_kind = (ModelResponseErrorKind.MODEL_REFUSAL.value if refusal else "")
        text = "".join(text_parts) or "".join(refusal_parts)
        return self._assemble(
            text=text, reasoning="".join(reasoning_parts),
            tool_calls=tuple(calls),
            finish_reason=("refusal" if refusal
                           else _STOP_REASONS.get(stop_reason, "stop")),
            elapsed=elapsed,
            ttft=(first_chunk_at - started) if first_chunk_at is not None else None,
            streaming=True,
            **fields,
            request_attempts=self._current_attempts(), blocked=refusal,
            error_kind=error_kind)

    # -- low-level requests ------------------------------------------
    def _request_raw(self, method: str, path: str, *,
                     body: bytes | None = None,
                     headers: Mapping[str, str] | None = None) -> _BufferedResponse:
        # File uploads and batch operations are not safe to replay after an
        # ambiguous 5xx: the server may have committed the resource first.
        raw = self._request_bytes_with_retry(
            method,
            path,
            body=body,
            headers=headers,
            max_attempts=1,
        )
        return _BufferedResponse(raw)

    # -- files --------------------------------------------------------
    def upload_file(self, path: str | Path, *,
                    mime_type: str = "application/octet-stream",
                    purpose: str = "") -> dict[str, Any]:
        """Upload one file and return the provider payload (contains ``id``)."""
        file_path = Path(path)
        content = file_path.read_bytes()
        boundary = f"----oi{uuid4().hex}"
        chunks = [(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{file_path.name}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n").encode("utf-8"), content]
        if purpose:
            chunks.append((
                f"\r\n--{boundary}\r\n"
                f'Content-Disposition: form-data; name="purpose"\r\n\r\n'
                f"{purpose}\r\n").encode("utf-8"))
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)
        with self._request_raw(
                "POST", "/files", body=body,
                headers={"Content-Type":
                         f"multipart/form-data; boundary={boundary}"}) as response:
            return loads(response.read() or b"{}")

    def list_files(self, *, limit: int = 20) -> dict[str, Any]:
        return self._get_json(f"/files?limit={max(1, int(limit))}")

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self._get_json(f"/files/{file_id}")

    def delete_file(self, file_id: str) -> dict[str, Any]:
        with self._request_raw("DELETE", f"/files/{file_id}") as response:
            return loads(response.read() or b"{}")

    @staticmethod
    def file_block(file_id: str, *,
                   media_type: str = "application/pdf") -> dict[str, Any]:
        """Content block referencing an uploaded file (for ``content`` lists)."""
        return {"type": "document",
                "source": {"type": "file", "file_id": file_id,
                           "media_type": media_type}}

    # -- batches ------------------------------------------------------
    def create_batch(self, requests: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        return self._post({"requests": list(requests)}, path="/messages/batches")

    def get_batch(self, batch_id: str) -> dict[str, Any]:
        return self._get_json(f"/messages/batches/{batch_id}")

    def list_batches(self, *, limit: int = 20) -> dict[str, Any]:
        return self._get_json(f"/messages/batches?limit={max(1, int(limit))}")

    def cancel_batch(self, batch_id: str) -> dict[str, Any]:
        return self._post({}, path=f"/messages/batches/{batch_id}/cancel")

    def batch_results(self, batch_id: str) -> str:
        """Return the raw JSONL result stream for one finished batch."""
        with self._request_raw(
                "GET", f"/messages/batches/{batch_id}/results") as response:
            return response.read().decode("utf-8", "replace")

    # -- capability fallback -----------------------------------------
    def _static_capabilities(self) -> ModelCapabilities | None:
        for prefix, capabilities in STATIC_CAPABILITIES.items():
            if prefix in self.model:
                return capabilities
        return None

    def discover(self) -> ModelCapabilities | None:
        capabilities = super().discover()
        if capabilities is not None and capabilities.context_window_tokens:
            return capabilities
        fallback = self._static_capabilities()
        if fallback is not None:
            self.apply_capabilities(fallback)
            return fallback
        return capabilities


__all__ = ["AnthropicMessagesAdapter", "STATIC_CAPABILITIES", "THINKING_BUDGETS"]
