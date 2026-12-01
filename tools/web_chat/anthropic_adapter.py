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

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from oi_core.contracts import ToolCall
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.model_capabilities import CapabilitySource, ModelCapabilities

from .model import (
    RETRYABLE_STATUS,
    OpenAIChatAdapter,
    _coerce_kind,
    _retry_after_seconds,
    _retry_delay,
    _sleep_with_cancel,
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
    "refusal": "stop",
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


class AnthropicMessagesAdapter(OpenAIChatAdapter):
    """Kernel adapter for the Anthropic Messages protocol."""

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
                append("user", [{
                    "type": "tool_result",
                    "tool_use_id": str(message.get("tool_call_id") or ""),
                    "content": str(message.get("content") or ""),
                }])
                continue
            blocks: list[dict[str, Any]] = []
            content = message.get("content")
            if isinstance(content, list):
                # Already in Anthropic block form (for example a document or
                # image block built by the caller); pass it through.
                passthrough = [dict(block) for block in content
                               if isinstance(block, Mapping)]
                if passthrough:
                    append(role, passthrough)
                    continue
            if content:
                blocks.append({"type": "text", "text": str(content)})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments or "{}")
                    except ValueError:
                        arguments = {"_raw": arguments}
                if not isinstance(arguments, Mapping):
                    arguments = {}
                blocks.append({
                    "type": "tool_use",
                    "id": str(call.get("id") or ""),
                    "name": str(function.get("name") or ""),
                    "input": dict(arguments),
                })
            if not blocks:
                blocks = [{"type": "text", "text": ""}]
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
        supports_tools = (self.capabilities.supports_tools
                          if self.capabilities is not None else True)
        if self.tool_schemas and supports_tools and allow_tool_calls:
            payload["tools"] = self._anthropic_tools()
        selected = effort if effort is not None else self.reasoning_effort
        budget = THINKING_BUDGETS.get(selected or "")
        if budget and budget < requested:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        return payload

    # -- protocol -----------------------------------------------------
    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context) -> "Any":
        cancel_event = getattr(request_context, "cancel_event", None)
        self._raise_if_cancelled(cancel_event)
        reserve = getattr(request_context, "reserve_attempt", None)
        if callable(reserve) and not reserve():
            raise ModelRequestError(
                "model request attempt budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False)
        return self._complete(
            messages, getattr(request_context, "max_output_tokens", None),
            effort=getattr(request_context, "reasoning_effort", None),
            cancel_event=cancel_event,
            attempt_guard=reserve if callable(reserve) else None,
            allow_tool_calls=getattr(request_context, "allow_tool_calls", True))

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_tokens: int | None,
                  effort: str | None = None,
                  cancel_event: "Any" = None,
                  attempt_guard: Callable[[], bool] | None = None,
                  allow_tool_calls: bool = True) -> "Any":
        self._raise_if_cancelled(cancel_event)
        started = time.monotonic()
        payload = self._payload(messages, max_tokens, effort,
                                allow_tool_calls=allow_tool_calls)
        self.last_request_messages = [
            {"role": item["role"], "content": item["content"]}
            for item in payload["messages"]]
        if not self.stream:
            if attempt_guard is None and cancel_event is None:
                body = self._post(payload)
            elif attempt_guard is None:
                body = self._post(payload, cancel_event=cancel_event)
            else:
                body = self._post(payload, cancel_event=cancel_event,
                                  attempt_guard=attempt_guard)
            self._raise_if_cancelled(cancel_event)
            self.last_payload = body
            self.last_streamed = False
            return self._from_message(body, time.monotonic() - started, False)
        if attempt_guard is None:
            return self._stream_response(
                payload, started, cancel_event=cancel_event)
        return self._stream_response(
            payload, started, cancel_event=cancel_event,
            attempt_guard=attempt_guard)

    # -- response shaping ---------------------------------------------
    def _from_message(self, body: Mapping[str, Any], elapsed: float,
                      streaming: bool) -> "Any":
        content = body.get("content") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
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
            elif kind == "thinking":
                reasoning_parts.append(str(block.get("thinking") or ""))
            elif kind == "tool_use":
                arguments = block.get("input")
                calls.append(ToolCall(
                    id=str(block.get("id") or f"call_{index}"),
                    name=str(block.get("name") or ""),
                    arguments=dict(arguments) if isinstance(arguments, Mapping) else {},
                    ordinal=index, native=dict(block)))
        usage = body.get("usage") or {}
        return self._assemble(
            text="".join(text_parts), reasoning="".join(reasoning_parts),
            tool_calls=tuple(calls),
            finish_reason=_STOP_REASONS.get(str(body.get("stop_reason") or ""), "stop"),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            elapsed=elapsed, ttft=elapsed, streaming=streaming,
            extra_metrics={"citations": citations} if citations else None)

    def _stream_response(self, payload: Mapping[str, Any], started: float,
                         cancel_event: Any = None,
                         attempt_guard: Callable[[], bool] | None = None) -> "Any":
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        blocks: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        citations: list[dict[str, Any]] = []
        stop_reason = ""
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
                return self._from_message(chunk["__blocking__"], elapsed, False)
            if first_chunk_at is None:
                first_chunk_at = time.monotonic()
            kind = chunk.get("type")
            if kind == "message_start":
                usage.update((chunk.get("message") or {}).get("usage") or {})
            elif kind == "content_block_start":
                index = int(chunk.get("index") or 0)
                block = chunk.get("content_block") or {}
                blocks[index] = {
                    "type": block.get("type"),
                    "text": str(block.get("text") or ""),
                    "thinking": str(block.get("thinking") or ""),
                    "id": str(block.get("id") or ""),
                    "name": str(block.get("name") or ""),
                    "json": "",
                }
            elif kind == "content_block_delta":
                index = int(chunk.get("index") or 0)
                delta = chunk.get("delta") or {}
                target = blocks.setdefault(index, {"type": "text", "text": "",
                                                   "thinking": "", "id": "",
                                                   "name": "", "json": ""})
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    piece = str(delta.get("text") or "")
                    target["text"] += piece
                    if piece:
                        self._emit_delta("content", piece)
                elif delta_type == "thinking_delta":
                    piece = str(delta.get("thinking") or "")
                    target["thinking"] += piece
                    if piece:
                        self._emit_delta("reasoning", piece)
                elif delta_type == "input_json_delta":
                    target["json"] += str(delta.get("partial_json") or "")
                elif delta_type == "citations_delta":
                    citation = delta.get("citation")
                    if isinstance(citation, Mapping):
                        citations.append(dict(citation))
            elif kind == "message_delta":
                delta = chunk.get("delta") or {}
                stop_reason = str(delta.get("stop_reason") or stop_reason)
                usage.update(chunk.get("usage") or {})
            elif kind == "error":
                error = chunk.get("error") or {}
                raise ModelRequestError(
                    f"stream error: {error.get('type')}: {error.get('message')}"[:500],
                    kind=ModelErrorKind.SERVER, retryable=True)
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
                try:
                    arguments = json.loads(raw) if raw else {}
                except ValueError:
                    arguments = {"_raw": raw}
                calls.append(ToolCall(
                    id=block.get("id") or f"call_{index}",
                    name=block.get("name") or "",
                    arguments=arguments if isinstance(arguments, Mapping) else {},
                    ordinal=index))
        self.last_payload = {"streamed": True, "stop_reason": stop_reason}
        return self._assemble(
            text="".join(text_parts), reasoning="".join(reasoning_parts),
            tool_calls=tuple(calls),
            finish_reason=_STOP_REASONS.get(stop_reason, "stop"),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            elapsed=elapsed,
            ttft=(first_chunk_at - started) if first_chunk_at else None,
            streaming=True,
            extra_metrics={"citations": citations} if citations else None)


    # -- low-level requests ------------------------------------------
    def _request_raw(self, method: str, path: str, *,
                     body: bytes | None = None,
                     headers: Mapping[str, str] | None = None):
        merged = {"anthropic-version": ANTHROPIC_VERSION}
        if self.api_key:
            merged["x-api-key"] = self.api_key
            merged["Authorization"] = f"Bearer {self.api_key}"
        if headers:
            merged.update(headers)
        request = urllib.request.Request(
            f"{self.base_url}{path}", data=body, headers=merged, method=method)
        try:
            # File uploads and batch operations are not safe to replay after an
            # ambiguous 5xx: the server may have committed the resource first.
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
            raise ModelRequestError(
                f"HTTP {exc.code}: {detail}", kind=kind,
                retryable=retryable, status_code=exc.code,
                retry_after=retry_after) from exc
        except TimeoutError as exc:
            raise ModelRequestError("request timed out", kind=ModelErrorKind.TIMEOUT,
                                    retryable=True) from exc
        except urllib.error.URLError as exc:
            raise ModelRequestError(
                f"connection failed: {exc}", kind=ModelErrorKind.CONNECTION,
                retryable=True) from exc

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
            return json.loads(response.read().decode("utf-8"))

    def list_files(self, *, limit: int = 20) -> dict[str, Any]:
        return self._get_json(f"/files?limit={max(1, int(limit))}")

    def get_file(self, file_id: str) -> dict[str, Any]:
        return self._get_json(f"/files/{file_id}")

    def delete_file(self, file_id: str) -> dict[str, Any]:
        with self._request_raw("DELETE", f"/files/{file_id}") as response:
            return json.loads(response.read().decode("utf-8") or "{}")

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
