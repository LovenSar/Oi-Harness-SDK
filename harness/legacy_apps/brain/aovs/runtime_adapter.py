"""Adapt the research workbench provider to the shared runtime model contract."""
from __future__ import annotations

from copy import deepcopy
import json
import time
from typing import Any, Callable, Mapping, Sequence

from agent_runtime.contracts import (ModelRequestContext, ModelResponse, ProtocolError,
                                     ToolCall, ToolResult)
from agent_runtime.errors import ModelErrorKind, ModelRequestError
from agent_runtime.tools import ToolEffect, ToolSpec

from .counting import count_request
from .providers import Adapter, build_request, tool_result_item
from .tools import SPECS, operation_outcome_unknown
from .util import AppError


class AOVSModelAdapter:
    """Expose AOVS native provider messages through the common model boundary.

    One AOVS provider request maps to one shared-runtime response. AOVS's SQLite
    operation ledger and approval workflow remain authoritative for research side
    effects. Bound calls carry their operation id into the shared runtime journal.
    """

    def __init__(self, profile: Mapping[str, Any], key: str, instructions: str,
                 tools: Sequence[Mapping[str, Any]] | None = None, *,
                 adapter: Adapter | None = None,
                 redact: Callable[[str], str] = lambda message: message,
                 operation_id_prefix: str = "",
                 provider_call: Callable[..., Any] | None = None):
        if not isinstance(profile, Mapping):
            raise TypeError("profile must be a mapping")
        if not isinstance(key, str) or not isinstance(instructions, str):
            raise TypeError("key and instructions must be text")
        if tools is not None and (not isinstance(tools, Sequence)
                                  or isinstance(tools, (str, bytes))):
            raise TypeError("tools must be a sequence of tool definitions")
        if (not isinstance(operation_id_prefix, str) or
                any(char.isspace() for char in operation_id_prefix)):
            raise TypeError("operation_id_prefix must be text without whitespace")
        self.profile = deepcopy(dict(profile))
        self.key = key
        self.instructions = instructions
        self.tools = deepcopy(list(tools)) if tools is not None else None
        self.adapter = adapter or Adapter()
        self.redact = redact
        self.operation_id_prefix = operation_id_prefix
        if provider_call is not None and not callable(provider_call):
            raise TypeError("provider_call must be callable or None")
        self.provider_call = provider_call

    @property
    def output_token_limit(self) -> int:
        limit = self.profile.get("max_output_tokens")
        if type(limit) is not int or limit < 1:
            raise ValueError("AOVS profile has no positive output-token limit")
        return limit

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                max_output_tokens: int | None = None) -> int:
        profile, body = self._request(messages, max_output_tokens)
        return count_request(profile, body) + (max_output_tokens or 0)

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._complete(messages)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext) -> ModelResponse:
        cancel_event = request_context.cancel_event
        if cancel_event is not None and cancel_event.is_set():
            raise ModelRequestError("model request cancelled before dispatch",
                                    kind=ModelErrorKind.UNKNOWN, request_attempts=0)
        if request_context.deadline is not None and time.monotonic() >= request_context.deadline:
            raise ModelRequestError("model request deadline expired before dispatch",
                                    kind=ModelErrorKind.DEADLINE_EXCEEDED,
                                    request_attempts=0)
        if request_context.reserve_attempt is not None:
            if not request_context.reserve_attempt():
                raise ModelRequestError("model request attempt budget exhausted",
                                        kind=ModelErrorKind.BUDGET_EXCEEDED,
                                        request_attempts=0)
        timeout = None
        if request_context.deadline is not None:
            timeout = request_context.deadline - time.monotonic()
            if timeout <= 0:
                raise ModelRequestError("model request deadline expired before dispatch",
                                        kind=ModelErrorKind.DEADLINE_EXCEEDED,
                                        request_attempts=0)
        return self._complete(messages, request_context.max_output_tokens, timeout,
                              cancel_event=cancel_event)

    def _request(self, messages: Sequence[Mapping[str, Any]],
                 max_output_tokens: int | None = None,
                 timeout: float | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)):
            raise ProtocolError("runtime messages must be a sequence of message objects")
        instructions = [self.instructions]
        history = []
        for message in messages:
            if not isinstance(message, Mapping):
                raise ProtocolError("runtime message must be an object")
            item = deepcopy(dict(message))
            if item.get("role") == "system":
                content = item.get("content")
                if not isinstance(content, str):
                    raise ProtocolError("AOVS system messages must contain text")
                instructions.append(content)
            else:
                history.append(item)
        profile = deepcopy(self.profile)
        if max_output_tokens is not None:
            if type(max_output_tokens) is not int or max_output_tokens < 0:
                raise ProtocolError("per-request output token estimate must be non-negative")
            profile["max_output_tokens"] = min(profile["max_output_tokens"], max_output_tokens)
        if timeout is not None:
            profile["timeout"] = min(profile["timeout"], timeout)
        body = build_request(profile, "\n\n".join(value for value in instructions if value),
                             history, self.tools)
        return profile, body

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  max_output_tokens: int | None = None,
                  timeout: float | None = None, *, cancel_event=None) -> ModelResponse:
        profile, body = self._request(messages, max_output_tokens, timeout)
        try:
            result = (self.provider_call(profile, body, cancel_event=cancel_event)
                      if self.provider_call is not None else
                      self.adapter.complete(profile, self.key, body, cancel_event=cancel_event))
        except ProtocolError:
            raise
        except Exception as exc:
            raise self._request_error(exc) from exc

        calls = []
        for ordinal, raw in enumerate(result.calls):
            try:
                arguments = (json.loads(raw["arguments"])
                             if isinstance(raw["arguments"], str) else raw["arguments"])
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise ProtocolError("AOVS tool arguments are not valid JSON") from exc
            if not isinstance(arguments, Mapping):
                raise ProtocolError("AOVS tool arguments must decode to an object")
            calls.append(ToolCall(
                id=raw.get("id"), name=raw.get("name"), arguments=dict(arguments),
                ordinal=ordinal, native=raw,
                domain="research" if self.operation_id_prefix else "",
                domain_operation_id=(f"{self.operation_id_prefix}:{raw.get('id')}"
                                     if self.operation_id_prefix else ""),
            ))
        return ModelResponse(
            text=result.text,
            tool_calls=tuple(calls),
            history_items=tuple(deepcopy(result.native_items)),
            finish_reason=result.finish,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            request_attempts=1,
            incomplete=result.incomplete,
            blocked=result.blocked,
        )

    def _request_error(self, exc: Exception) -> ModelRequestError:
        code = str(getattr(exc, "code", ""))
        status = getattr(exc, "status", None)
        if code.startswith("http_") and code[5:].isdigit():
            status = int(code[5:])
        retry_after = getattr(exc, "retry_after_seconds", None)
        if code == "budget":
            kind, retryable = ModelErrorKind.BUDGET_EXCEEDED, False
        elif code in {"credential", "http_401", "http_403"}:
            kind, retryable = ModelErrorKind.AUTHENTICATION, False
        elif code == "http_429":
            kind, retryable = ModelErrorKind.RATE_LIMIT, True
        elif code.startswith("http_5"):
            kind, retryable = ModelErrorKind.SERVER, True
        elif code in {"network", "dns"}:
            kind, retryable = ModelErrorKind.CONNECTION, True
        elif code == "timeout":
            kind, retryable = ModelErrorKind.TIMEOUT, False
        elif code in {"protocol", "response_too_large"}:
            kind, retryable = ModelErrorKind.PROTOCOL, False
        elif code == "context":
            kind, retryable = ModelErrorKind.CONTEXT_LIMIT, False
        elif code in {"http_400", "invalid_request"}:
            kind, retryable = ModelErrorKind.INVALID_REQUEST, False
        else:
            kind, retryable = ModelErrorKind.UNKNOWN, False
        message = str(exc)
        if self.key:
            message = message.replace(self.key, "[REDACTED]")
        message = self.redact(message)
        return ModelRequestError(message, kind=kind, retryable=retryable,
                                 status_code=status, retry_after=retry_after,
                                 request_attempts=1)

    def format_tool_results(self, results: Sequence[ToolResult]
                            ) -> Sequence[Mapping[str, Any]]:
        items = []
        for result in results:
            payload = {
                "call_id": result.call_id,
                "name": result.name,
                "status": result.status,
                "output": result.output,
                "error": result.error,
                "side_effect_unknown": result.side_effect_unknown,
                "artifact_uri": result.artifact_uri,
            }
            items.append(tool_result_item(self.profile["protocol"], result.call_id, payload))
        return tuple(items)


def aovs_tool_specs() -> dict[str, ToolSpec]:
    """Expose research tools to the shared scheduler with conservative metadata."""
    read_tools = {"list_sources", "search_sources", "read_source", "list_files", "read_file",
                  "read_activity", "list_claims", "read_previous_report"}
    result = {}
    for definition in SPECS:
        function = definition["function"]
        parameters = function["parameters"]
        required = tuple(parameters["required"])
        optional = tuple(sorted(set(parameters["properties"]) - set(required)))
        name = function["name"]
        capability = ("research.read" if name in read_tools else
                      "research.network" if name in {"search_web", "fetch_url"} else
                      "research.platform" if name == "ctfy_action" else
                      "research.sandbox" if name == "run_python" else
                      "research.write")
        effect = (ToolEffect.READ if name in read_tools else
                  ToolEffect.IRREVERSIBLE if name == "ctfy_action" else
                  ToolEffect.UNKNOWN if name == "run_python" else ToolEffect.WRITE)
        result[function["name"]] = ToolSpec(
            name, required=required, optional=optional, capabilities=(capability,),
            effect=effect, parallel_safe=False, max_output_chars=1_000_000,
        )
    return result


class AOVSToolExecutor:
    """Route shared-runtime calls through AOVS validation and its operation ledger."""

    def __init__(self, tools: Any, run_id: str, project_revision: int, *,
                 operation_id_prefix: str,
                 redact: Callable[[str], str] = lambda message: message):
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run_id must be non-empty text")
        if (not isinstance(operation_id_prefix, str) or not operation_id_prefix.strip() or
                any(char.isspace() for char in operation_id_prefix)):
            raise ValueError("operation_id_prefix must be non-empty text without whitespace")
        self.tools = tools
        self.run_id = run_id
        self.project_revision = project_revision
        self.operation_id_prefix = operation_id_prefix
        self.redact = redact
        self._batch_stopped = False
        self._batch_stop_reason = ""

    def execute(self, call: ToolCall) -> ToolResult:
        expected_id = f"{self.operation_id_prefix}:{call.id}"
        if call.domain != "research" or call.domain_operation_id != expected_id:
            return ToolResult(call.id, call.name, "Research operation binding is invalid",
                              "rejected", "domain operation id does not match the call")
        if self._batch_stopped:
            return ToolResult(call.id, call.name, "Tool was not started",
                              "not_started",
                              "the preceding research operation requires human intervention; "
                              "the tool batch was stopped")
        try:
            value = self.tools.execute(self.run_id, call.name, dict(call.arguments),
                                       call.domain_operation_id, self.project_revision)
            output = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            requires_intervention = (
                isinstance(value, Mapping) and
                (value.get("status") == "pending_user_approval" or
                 bool(value.get("submitted_for_human_review")))
            )
            if requires_intervention:
                self._stop_batch("human_intervention")
            status = "approval_required" if requires_intervention else "executed"
            return ToolResult(call.id, call.name, output, status)
        except Exception as exc:
            message = self.redact(str(exc))[:1000]
            code = getattr(exc, "code", "")
            if code == "needs_reconciliation":
                self._stop_batch("needs_reconciliation")
                output = json.dumps({
                    "error": message,
                    "code": code,
                    "operation_id": getattr(exc, "operation_id", expected_id),
                }, ensure_ascii=False, separators=(",", ":"))
                return ToolResult(call.id, call.name, output, "unknown", message,
                                  side_effect_unknown=True)
            if code == "stale":
                self._stop_batch("stale_context")
            if operation_outcome_unknown(call.name, dict(call.arguments), exc):
                self._stop_batch("needs_reconciliation")
                output = json.dumps({"error": message, "code": code or "unknown",
                                     "operation_id": getattr(exc, "operation_id", expected_id),
                                     "side_effect_unknown": True},
                                    ensure_ascii=False, separators=(",", ":"))
                return ToolResult(call.id, call.name, output, "unknown", message,
                                  side_effect_unknown=True)
            payload = {"error": message}
            if isinstance(exc, AppError):
                payload["code"] = exc.code
            return ToolResult(call.id, call.name,
                              json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                              "rejected", message)

    def _stop_batch(self, reason: str) -> None:
        self._batch_stopped = True
        self._batch_stop_reason = reason

    def resume_after_context_rebuild(self) -> None:
        """Allow later calls only after stale project permissions were refreshed."""
        if self._batch_stop_reason == "stale_context":
            self._batch_stopped = False
            self._batch_stop_reason = ""
