"""OpenAI-compatible chat adapter with reasoning and tool-call support.

Configuration comes from the environment so no credential is ever written to
a file:

* ``OI_WEB_BASE_URL``  default ``http://127.0.0.1:3425/v1``
* ``OI_WEB_MODEL``     default ``group/auto-balance``
* ``OI_WEB_API_KEY``   optional; omitted for local gateways
* ``OI_WEB_TIMEOUT``   optional request timeout in seconds
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Mapping, Sequence

from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.errors import ModelErrorKind, ModelRequestError

DEFAULT_BASE_URL = "http://127.0.0.1:3425/v1"
DEFAULT_MODEL = "group/auto-balance"

TOOL_DESCRIPTIONS = {
    "bash": "Run a shell command in the workspace and return stdout/stderr.",
    "read_file": "Read a UTF-8 text file inside the workspace.",
    "write_file": "Write a UTF-8 text file inside the workspace. "
                  "Pass expected_sha256 to guard an overwrite.",
    "list_dir": "List entries of a directory inside the workspace.",
}


def _clean_text(value: Any) -> str:
    """Drop lone surrogates so the string is safe for UTF-8 files and logs."""
    text = str(value or "")
    return text.encode("utf-8", "replace").decode("utf-8")


def tool_schemas(specs: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Build OpenAI function schemas from kernel ToolSpec objects."""
    schemas: list[dict[str, Any]] = []
    for name, spec in specs.items():
        properties = {field: {"type": "string"}
                      for field in (*spec.required, *spec.optional)}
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
    """One request per call; returns text, reasoning, and tool calls."""

    def __init__(self, *, base_url: str | None = None, model: str | None = None,
                 api_key: str | None = None, timeout: float | None = None,
                 max_output_tokens: int = 4096,
                 tool_specs: Mapping[str, Any] | None = None) -> None:
        self.base_url = (base_url or os.environ.get("OI_WEB_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("OI_WEB_MODEL") or DEFAULT_MODEL
        self.api_key = api_key if api_key is not None else os.environ.get("OI_WEB_API_KEY", "")
        self.timeout = float(timeout or os.environ.get("OI_WEB_TIMEOUT") or 180.0)
        self.output_token_limit = max_output_tokens
        self.tool_schemas = tool_schemas(tool_specs) if tool_specs else []
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.last_ttft: float | None = None
        self.last_payload: dict[str, Any] | None = None
        self.last_request_messages: list[dict[str, Any]] = []

    # -- transport ----------------------------------------------------
    def _post(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions", data=data,
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            kind, retryable = _coerce_kind(exc.code)
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            raise ModelRequestError(
                f"HTTP {exc.code}: {detail}", kind=kind, retryable=retryable,
                status_code=exc.code) from exc
        except TimeoutError as exc:
            raise ModelRequestError("request timed out", kind=ModelErrorKind.TIMEOUT,
                                    retryable=True) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            timed_out = isinstance(reason, TimeoutError) or "timed out" in str(reason)
            raise ModelRequestError(
                f"connection failed: {reason}",
                kind=ModelErrorKind.TIMEOUT if timed_out else ModelErrorKind.CONNECTION,
                retryable=True) from exc

    # -- protocol -----------------------------------------------------
    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._complete(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context) -> ModelResponse:
        limit = getattr(request_context, "max_output_tokens", None)
        return self._complete(messages, limit)

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_tokens: int | None) -> ModelResponse:
        started = time.monotonic()
        payload = {
            "model": self.model,
            "messages": [dict(item) for item in messages],
            "max_tokens": max_tokens or self.output_token_limit,
        }
        self.last_request_messages = payload["messages"]
        if self.tool_schemas:
            payload["tools"] = self.tool_schemas
            payload["tool_choice"] = "auto"
        body = self._post(payload)
        elapsed = time.monotonic() - started
        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        text = _clean_text(message.get("content"))
        reasoning = _clean_text(message.get("reasoning_content")
                                or message.get("reasoning") or "")
        usage = body.get("usage") or {}
        tool_calls = self._parse_tool_calls(message.get("tool_calls"))
        history_item = self._history_item(message, text, tool_calls)
        self.calls += 1
        self.input_tokens += int(usage.get("prompt_tokens") or 0)
        self.output_tokens += int(usage.get("completion_tokens") or 0)
        self.last_ttft = elapsed
        self.last_payload = body
        return ModelResponse(
            text=text,
            tool_calls=tool_calls,
            history_items=(history_item,),
            finish_reason=str(choice.get("finish_reason") or "stop"),
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            request_attempts=1,
            reasoning=reasoning,
            metrics={"ttft_seconds": elapsed, "model": self.model},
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
            # Keep the provider field so thinking-enabled backends can round-trip.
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
