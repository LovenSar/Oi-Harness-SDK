"""CTF text/native provider adapters for the shared execution engine."""
from __future__ import annotations

import inspect
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from oi_core.budget import estimate_request_tokens
from oi_core.contracts import (ModelRequestContext, ModelResponse, ProtocolError,
                               ToolCall, ToolResult)
from oi_core.errors import ModelRequestError
from oi_core.verifier import VerifierDecision

from .verifier import iter_flag_candidates


def receipt_is_correct(response: Any) -> bool:
    """Interpret the CTF platform submission receipt, not the model's claim."""
    return bool(isinstance(response, Mapping) and (
        response.get("correct") is True
        or response.get("status") in {"correct", "already_solved"}))


def platform_decision(response: Any, question_id: str,
                      evidence_refs: Sequence[str] = ()) -> VerifierDecision:
    """Map a platform submission receipt onto one verifier decision."""
    refs = tuple(evidence_refs) + (f"platform-receipt:{question_id}",)
    if not isinstance(response, Mapping):
        return VerifierDecision(
            "needs_review",
            reason="platform returned no submission receipt")
    if response.get("not_started"):
        return VerifierDecision(
            "not_evaluated",
            reason=str(response.get("error") or "submission did not start"))
    if receipt_is_correct(response):
        return VerifierDecision("accepted", authority="host_receipt",
                                evidence_refs=refs)
    error = response.get("error")
    if error:
        status = response.get("status_code", response.get("status"))
        if status == 429 or str(status) == "429" or "429" in str(error):
            return VerifierDecision("needs_review", reason=str(error)[:200])
        return VerifierDecision(
            "needs_review",
            reason=f"submission outcome unknown: {str(error)[:200]}")
    return VerifierDecision("rejected", authority="host_receipt",
                            evidence_refs=refs,
                            reason=f"platform rejected the answer for {question_id!r}")


class PlatformVerifier:
    """Wrap a platform submit callable; retries and transport stay in it."""

    def __init__(self, submit):
        if not callable(submit):
            raise ValueError("platform verifier requires a submit callable")
        self._submit = submit

    def verify(self, question_id: str, answer: Any, *,
               evidence_refs: Sequence[str] = ()) -> VerifierDecision:
        response = self._submit(question_id, answer)
        return platform_decision(response, question_id, evidence_refs)


class CTFModelAdapter:
    """Normalize CTF JSON/DSML calls into complete, correlated tool batches."""

    def __init__(self, complete: Callable[..., tuple[str, str | None]],
                 parse_calls: Callable[[str], Sequence[Mapping[str, Any]]], *,
                 read_only_tools: set[str] | frozenset[str],
                 max_tool_calls: int = 3,
                 max_output_tokens: int | None = None,
                 reasoning: Callable[[], str] = lambda: "",
                 begin_usage: Callable[[], Any] | None = None,
                 usage_snapshot: Callable[[], Mapping[str, Any]] | None = None):
        if max_tool_calls < 1:
            raise ValueError("max_tool_calls must be positive")
        if (max_output_tokens is not None
                and (type(max_output_tokens) is not int or max_output_tokens < 0)):
            raise ValueError("max_output_tokens must be a non-negative integer or None")
        self._complete = complete
        self._parse_calls = parse_calls
        self._read_only_tools = frozenset(read_only_tools)
        self._max_tool_calls = max_tool_calls
        self._max_output_tokens = max_output_tokens
        self._reasoning = reasoning
        self._begin_usage = begin_usage
        self._usage_snapshot = usage_snapshot
        self.last_response = ""
        self.last_error = ""
        self.invalid_batch = False
        self.invalid_batch_reason = ""
        self._used_call_ids: set[str] = set()

    @property
    def output_token_limit(self) -> int:
        if self._max_output_tokens is None:
            raise ValueError("CTF model adapter has no configured output-token limit")
        return self._max_output_tokens

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                max_output_tokens: int | None = None) -> int:
        output_limit = (self.output_token_limit if max_output_tokens is None
                        else max_output_tokens)
        return estimate_request_tokens(messages, output_limit)

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._complete_request(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext) -> ModelResponse:
        return self._complete_request(messages, request_context)

    def _complete_request(self, messages: Sequence[Mapping[str, Any]],
                          request_context: ModelRequestContext | None) -> ModelResponse:
        if self._begin_usage is not None:
            self._begin_usage()
        if request_context is not None:
            attempt_guard = request_context.reserve_attempt
            guard_called = False
            guard_admitted = False
            guard_denied = False
            cancel_event = request_context.cancel_event

            def reserve_attempt() -> bool:
                nonlocal guard_called, guard_admitted, guard_denied
                guard_called = True
                admitted = attempt_guard()
                guard_admitted = guard_admitted or admitted
                guard_denied = guard_denied or not admitted
                return admitted

            try:
                parameters = tuple(inspect.signature(self._complete).parameters.values())
                supports_guard = any(parameter.name == "attempt_guard" or
                                     parameter.kind == inspect.Parameter.VAR_KEYWORD
                                     for parameter in parameters)
                supports_cancel = any(parameter.name == "cancel_event" or
                                      parameter.kind == inspect.Parameter.VAR_KEYWORD
                                      for parameter in parameters)
                supports_deadline = any(parameter.name == "deadline" or
                                        parameter.kind == inspect.Parameter.VAR_KEYWORD
                                        for parameter in parameters)
                supports_max_tokens = any(parameter.name == "max_tokens" or
                                          parameter.kind == inspect.Parameter.VAR_KEYWORD
                                          for parameter in parameters)
            except (TypeError, ValueError):
                supports_guard = supports_cancel = supports_deadline = False
                supports_max_tokens = False
            if attempt_guard is not None and not supports_guard:
                raise ModelRequestError(
                    "CTF model callback does not expose per-attempt budget admission",
                    kind="invalid_request", request_attempts=0,
                )
            kwargs = {}
            if attempt_guard is not None:
                kwargs["attempt_guard"] = reserve_attempt
            if supports_cancel and cancel_event is not None:
                kwargs["cancel_event"] = cancel_event
            if request_context.deadline is not None:
                if not supports_deadline:
                    raise ModelRequestError(
                        "CTF model callback does not expose run deadline handling",
                        kind="invalid_request", request_attempts=0,
                    )
                kwargs["deadline"] = request_context.deadline
            if request_context.max_output_tokens is not None:
                if not supports_max_tokens:
                    raise ModelRequestError(
                        "CTF model callback does not expose an output-token limit",
                        kind="invalid_request", request_attempts=0,
                    )
                kwargs["max_tokens"] = request_context.max_output_tokens
            reply, error = self._complete(messages, **kwargs)
            cancelled = (cancel_event is not None
                         and callable(getattr(cancel_event, "is_set", None))
                         and cancel_event.is_set())
            if attempt_guard is not None and guard_denied:
                raise ModelRequestError("model request budget exhausted",
                                        kind="budget_exceeded", request_attempts=0)
            if attempt_guard is not None and not guard_called and not cancelled:
                raise ModelRequestError(
                    "CTF model callback did not reserve a provider attempt",
                    kind="invalid_request", request_attempts=0,
                )
            if attempt_guard is not None and not guard_admitted and not cancelled:
                raise ModelRequestError("model request attempt budget exhausted",
                                        kind="budget_exceeded", request_attempts=0)
        else:
            reply, error = self._complete(messages)
        usage = self._usage_snapshot() if self._usage_snapshot is not None else {}
        if not isinstance(usage, Mapping):
            usage = {}
        if error:
            self.last_error = str(error)
            kind = getattr(error, "kind", None)
            if kind:
                raise ModelRequestError(
                    str(error), kind=kind, retryable=getattr(error, "retryable", False),
                    status_code=getattr(error, "status_code", None),
                    retry_after=getattr(error, "retry_after", None),
                    request_attempts=max(1, usage.get("request_attempts",
                                                       getattr(error, "request_attempts", 1))),
                    input_tokens=usage.get("input_tokens", getattr(error, "input_tokens", None)),
                    output_tokens=usage.get("output_tokens", getattr(error, "output_tokens", None)),
                )
            raise RuntimeError(self.last_error)
        if not isinstance(reply, str):
            raise ProtocolError("CTF model response must be text")
        self.last_response = reply
        self.last_error = ""
        raw_calls = self._parse_calls(reply)
        if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
            raise ProtocolError("CTF parser must return a sequence of tool objects")
        calls = []
        for ordinal, raw in enumerate(raw_calls):
            if not isinstance(raw, Mapping):
                raise ProtocolError("CTF parser returned a non-object tool call")
            arguments = dict(raw)
            name = arguments.pop("tool", None)
            call_id = arguments.pop("tool_call_id", None)
            alternate_id = arguments.pop("id", None)
            if call_id in (None, ""):
                call_id = alternate_id
            if call_id is None:
                call_id = uuid4().hex
            elif not isinstance(call_id, str) or not call_id.strip():
                raise ProtocolError("CTF tool call id must be non-empty text")
            if not isinstance(name, str) or not name.strip():
                raise ProtocolError("CTF tool call has no tool name")
            if call_id in self._used_call_ids:
                raise ProtocolError("CTF provider reused a tool call id")
            self._used_call_ids.add(call_id)
            calls.append(ToolCall(call_id, name, arguments, ordinal=ordinal, native=dict(raw)))

        mixed_batch = len(calls) > 1 and any(
            call.name not in self._read_only_tools for call in calls
        )
        self.invalid_batch = len(calls) > self._max_tool_calls or mixed_batch
        self.invalid_batch_reason = (
            f"Error: CTF batches may contain at most {self._max_tool_calls} tool calls"
            if len(calls) > self._max_tool_calls else
            "Error: multiple tool calls may only use read-only tools" if mixed_batch else ""
        )
        metrics = dict(usage) if isinstance(usage, Mapping) else {}
        raw_finish = usage.get("finish_reason") if isinstance(usage, Mapping) else None
        finish_reason = raw_finish if isinstance(raw_finish, str) and raw_finish else "stop"
        return ModelResponse(
            text=reply,
            tool_calls=tuple(calls),
            history_items=({"role": "assistant", "content": reply},),
            finish_reason=finish_reason,
            incomplete=self.invalid_batch,
            reasoning=str(self._reasoning() or ""),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            request_attempts=max(1, usage.get("request_attempts", 1)),
            metrics=metrics,
        )

    @staticmethod
    def format_tool_results(results: Sequence[ToolResult]) -> Sequence[Mapping[str, Any]]:
        content = "Result:\n" + "\n\n".join(
            f"[tool_result call_id={result.call_id} name={result.name} status={result.status}]\n"
            f"{result.output}" for result in results
        )
        if not any(result.name == "submit_flag" for result in results):
            candidates = []
            for result in results:
                for value in iter_flag_candidates(result.output or ""):
                    if value not in candidates:
                        candidates.append(value)
            if candidates:
                content += ("\n\nFlag candidate in this result: " + ", ".join(candidates[:3]) +
                            ". If it answers a question, call submit_flag with the exact "
                            "question_id now instead of continuing exploration.")
        return ({"role": "user", "content": content + "\n\nNext tool call?"},)


class CTFToolExecutor:
    """按注册表分派工具调用；不持有 champion 模块的分派闭包。"""

    def __init__(self, registry: Mapping[str, Any] | None = None, *,
                 classify: Callable[[ToolCall, str], ToolResult] | None = None,
                 context: Any = None):
        self._registry = dict(registry or {})
        self._classify = classify
        self._context = context

    def execute(self, call: ToolCall) -> str | ToolResult:
        return self._execute(call)

    def execute_with_cancel(self, call: ToolCall, cancel_event: Any) -> str | ToolResult:
        return self._execute(call, cancel_event)

    def _execute(self, call: ToolCall, cancel_event: Any = None) -> str | ToolResult:
        wire_call = {"tool": call.name, **dict(call.arguments)}
        binding = self._registry.get(call.name)
        if binding is None:
            result = "Error: unknown tool."
        else:
            run = getattr(binding, "run", binding)
            deadline = (getattr(self._context, "deadline", None)
                        if self._context is not None else None)
            result = run(self._context, wire_call,
                         cancel_event=cancel_event, deadline=deadline)
        if isinstance(result, ToolResult):
            if result.call_id != call.id or result.name != call.name:
                raise ProtocolError("CTF dispatcher returned a mismatched tool result")
            return result
        if not isinstance(result, str):
            raise ProtocolError("CTF dispatcher must return text or ToolResult")
        if self._classify is not None:
            classified = self._classify(call, result)
            if classified.call_id != call.id or classified.name != call.name:
                raise ProtocolError("CTF result classifier returned a mismatched result")
            return classified
        return ToolResult(call.id, call.name, result)
