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
from typing import Any, Mapping, Sequence

from oi_core.contracts import ToolCall
from oi_core.errors import ModelErrorKind, ModelRequestError

from .model import OpenAIChatAdapter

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
                 max_tokens: int | None, effort: str | None) -> dict[str, Any]:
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
        if self.tool_schemas and supports_tools:
            payload["tools"] = self._anthropic_tools()
        selected = effort if effort is not None else self.reasoning_effort
        budget = THINKING_BUDGETS.get(selected or "")
        if budget and budget < requested:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        return payload

    # -- protocol -----------------------------------------------------
    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context) -> "Any":
        reserve = getattr(request_context, "reserve_attempt", None)
        if callable(reserve) and not reserve():
            raise ModelRequestError(
                "model request attempt budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED, retryable=False)
        return self._complete(
            messages, getattr(request_context, "max_output_tokens", None),
            effort=getattr(request_context, "reasoning_effort", None))

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_tokens: int | None,
                  effort: str | None = None) -> "Any":
        started = time.monotonic()
        payload = self._payload(messages, max_tokens, effort)
        self.last_request_messages = [
            {"role": item["role"], "content": item["content"]}
            for item in payload["messages"]]
        if not self.stream:
            body = self._post(payload)
            self.last_payload = body
            self.last_streamed = False
            return self._from_message(body, time.monotonic() - started, False)
        return self._stream_response(payload, started)

    # -- response shaping ---------------------------------------------
    def _from_message(self, body: Mapping[str, Any], elapsed: float,
                      streaming: bool) -> "Any":
        content = body.get("content") or []
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls: list[ToolCall] = []
        for index, block in enumerate(content):
            if not isinstance(block, Mapping):
                continue
            kind = block.get("type")
            if kind == "text":
                text_parts.append(str(block.get("text") or ""))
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
            elapsed=elapsed, ttft=elapsed, streaming=streaming)

    def _stream_response(self, payload: Mapping[str, Any], started: float) -> "Any":
        stream_payload = dict(payload)
        stream_payload["stream"] = True
        blocks: dict[int, dict[str, Any]] = {}
        usage: dict[str, Any] = {}
        stop_reason = ""
        first_chunk_at: float | None = None
        self.last_streamed = True
        for chunk in self._stream_chunks(stream_payload):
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
            streaming=True)


__all__ = ["AnthropicMessagesAdapter", "THINKING_BUDGETS"]
