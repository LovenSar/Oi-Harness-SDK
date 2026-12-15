"""Adapters that let existing text-tool agents use the shared turn driver."""
from __future__ import annotations

import inspect
import json
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import uuid4

from .budget import estimate_request_tokens
from .contracts import ModelResponse, ProtocolError, ToolCall, ToolResult
from .errors import ModelRequestError

_HISTORY_CONTENT_LIMIT = 2000
_HISTORY_ARGUMENT_LIMIT = 600


def _compact_history_call(call: ToolCall) -> str:
    """Return a valid, bounded JSON record of a prior tool call.

    Keeping the raw reply lets DeepSeek's duplicate DSML block and any
    truncation of a long argument leak into the next request. That leaves a
    broken tool marker in history, which the model then tries to complete.
    """
    arguments: dict[str, Any] = {}
    for key, value in call.arguments.items():
        if isinstance(value, str) and len(value) > _HISTORY_ARGUMENT_LIMIT:
            omitted = len(value) - _HISTORY_ARGUMENT_LIMIT
            value = value[:_HISTORY_ARGUMENT_LIMIT] + f"...[{omitted} chars omitted]"
        arguments[key] = value
    text = json.dumps({"tool": call.name, **arguments}, ensure_ascii=False)
    if len(text) > _HISTORY_CONTENT_LIMIT:
        text = json.dumps({"tool": call.name, "arguments_omitted": True},
                          ensure_ascii=False)
    return text


def _supports_parameter(parameters: Iterable[inspect.Parameter], name: str) -> bool:
    return any(parameter.name == name
               or parameter.kind == inspect.Parameter.VAR_KEYWORD
               for parameter in parameters)


def _supported_parameters(llm: Any) -> tuple[bool, bool, bool, bool]:
    try:
        parameters = tuple(inspect.signature(llm).parameters.values())
    except (TypeError, ValueError):
        return (False, False, False, False)
    return (
        _supports_parameter(parameters, "attempt_guard"),
        _supports_parameter(parameters, "cancel_event"),
        _supports_parameter(parameters, "deadline"),
        _supports_parameter(parameters, "max_tokens"),
    )


def _require_supported(supported: bool, message: str) -> None:
    if not supported:
        raise ModelRequestError(message, kind="invalid_request", request_attempts=0)


def _needs_parameter_probe(cancel_event: Any, probe: "_AttemptGuardProbe | None",
                           deadline: float | None,
                           max_output_tokens: int | None) -> bool:
    return (cancel_event is not None or probe is not None
            or deadline is not None or max_output_tokens is not None)


def _cancel_requested(cancel_event: Any) -> bool:
    return (cancel_event is not None
            and callable(getattr(cancel_event, "is_set", None))
            and cancel_event.is_set())


def _normalize_tool_call(call: Any, ordinal: int) -> ToolCall:
    if not isinstance(call, dict):
        raise ProtocolError("legacy tool call must be an object")
    value = dict(call)
    name = value.pop("tool", None)
    primary_id = value.pop("tool_call_id", None)
    alternate_id = value.pop("id", None)
    call_id = primary_id if primary_id not in (None, "") else alternate_id
    if call_id is None:
        call_id = uuid4().hex
    elif not isinstance(call_id, str) or not call_id.strip():
        raise ProtocolError("legacy tool call id must be a non-empty string")
    if not isinstance(name, str) or not name.strip():
        raise ProtocolError("legacy tool call has no tool name")
    return ToolCall(id=call_id, name=name, arguments=value,
                    ordinal=ordinal, native=call)


class _AttemptGuardProbe:
    """Track provider attempts admitted through a legacy guard callback."""

    def __init__(self, guard: Callable[[], bool]) -> None:
        self._guard = guard
        self.called = False
        self.admitted = False
        self.denied = False

    def reserve(self) -> bool:
        self.called = True
        admitted = self._guard()
        self.admitted = self.admitted or admitted
        self.denied = self.denied or not admitted
        return admitted


class LegacyModelAdapter:
    """Translate the repository's JSON-in-text tool protocol during migration."""

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._complete(messages)

    @property
    def output_token_limit(self) -> int:
        output_limit = getattr(self.agent, "LLM_MAX_TOKENS", None)
        if type(output_limit) is not int:
            module = inspect.getmodule(self.agent.llm)
            output_limit = getattr(module, "LLM_MAX_TOKENS", None)
        if type(output_limit) is not int or output_limit < 0:
            raise ValueError("legacy model adapter has no configured output-token limit")
        return output_limit

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                max_output_tokens: int | None = None) -> int:
        output_limit = (self.output_token_limit if max_output_tokens is None
                        else max_output_tokens)
        return estimate_request_tokens(messages, output_limit)

    def complete_with_cancel(self, messages: Sequence[Mapping[str, Any]],
                             cancel_event: Any) -> ModelResponse:
        return self._complete(messages, cancel_event)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: Any) -> ModelResponse:
        return self._complete(messages, request_context.cancel_event,
                              request_context.reserve_attempt, request_context.deadline,
                              request_context.max_output_tokens)

    def _complete(self, messages: Sequence[Mapping[str, Any]],
                  cancel_event: Any = None,
                  attempt_guard: Callable[[], bool] | None = None,
                  deadline: float | None = None,
                  max_output_tokens: int | None = None) -> ModelResponse:
        llm = self.agent.llm
        begin_usage = getattr(self.agent, "begin_model_usage", None)
        if callable(begin_usage):
            begin_usage()
        probe = _AttemptGuardProbe(attempt_guard) if attempt_guard is not None else None
        kwargs = self._request_kwargs(
            llm, cancel_event, probe, deadline, max_output_tokens)
        reply, error = llm(list(messages), **kwargs)
        cancelled = _cancel_requested(cancel_event)
        self._check_attempt_guard(probe, cancelled)
        usage = self._usage_snapshot()
        self._raise_model_error(error, usage)
        if not isinstance(reply, str):
            raise ProtocolError("legacy model reply must be text")
        normalized = self._normalize_calls(self._parse_calls(reply))
        return self._build_response(reply, normalized, usage)

    def _request_kwargs(self, llm: Any, cancel_event: Any,
                        probe: _AttemptGuardProbe | None,
                        deadline: float | None,
                        max_output_tokens: int | None) -> dict[str, Any]:
        if not _needs_parameter_probe(
                cancel_event, probe, deadline, max_output_tokens):
            return {}
        attempt_ok, cancel_ok, deadline_ok, max_tokens_ok = _supported_parameters(llm)
        kwargs: dict[str, Any] = {}
        if cancel_event is not None and cancel_ok:
            kwargs["cancel_event"] = cancel_event
        if deadline is not None:
            _require_supported(
                deadline_ok,
                "legacy model adapter does not expose run deadline handling")
            kwargs["deadline"] = deadline
        if max_output_tokens is not None:
            _require_supported(
                max_tokens_ok,
                "legacy model adapter does not expose an output-token limit")
            kwargs["max_tokens"] = max_output_tokens
        if probe is not None:
            _require_supported(
                attempt_ok,
                "legacy model adapter does not expose per-attempt budget admission")
            kwargs["attempt_guard"] = probe.reserve
        return kwargs

    @staticmethod
    def _check_attempt_guard(probe: _AttemptGuardProbe | None,
                             cancelled: bool) -> None:
        if probe is None:
            return
        if probe.denied:
            raise ModelRequestError("model request budget exhausted",
                                    kind="budget_exceeded", request_attempts=0)
        if not probe.called and not cancelled:
            raise ModelRequestError(
                "legacy model did not reserve a provider attempt",
                kind="invalid_request", request_attempts=0,
            )
        if not probe.admitted and not cancelled:
            raise ModelRequestError("model request attempt budget exhausted",
                                    kind="budget_exceeded", request_attempts=0)

    def _parse_calls(self, reply: str) -> Any:
        parser = getattr(self.agent, "parse_tool_calls", None)
        calls = parser(reply) if parser else []
        if calls:
            return calls
        parser = getattr(self.agent, "parse_tool_call", None)
        single = parser(reply) if parser else None
        return [single] if single else []

    @staticmethod
    def _normalize_calls(calls: Any) -> list[ToolCall]:
        return [_normalize_tool_call(call, ordinal)
                for ordinal, call in enumerate(calls)]

    @staticmethod
    def _raise_model_error(error: Any, usage: Mapping[str, Any]) -> None:
        if not error:
            return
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
        raise RuntimeError(str(error))

    def _build_response(self, reply: str, normalized: Sequence[ToolCall],
                        usage: Mapping[str, Any]) -> ModelResponse:
        history_items = tuple(
            {"role": "assistant", "content": _compact_history_call(call)}
            for call in normalized) or (
            {"role": "assistant", "content": reply[:_HISTORY_CONTENT_LIMIT]},)
        metrics = dict(usage) if isinstance(usage, Mapping) else {}
        parse_report = getattr(self.agent, "last_parse_report", None)
        if isinstance(parse_report, Mapping) and parse_report:
            metrics["parse"] = dict(parse_report)
        return ModelResponse(
            text=reply,
            tool_calls=tuple(normalized),
            history_items=history_items,
            reasoning=str(getattr(self.agent, "last_reasoning", "") or ""),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            request_attempts=max(1, usage.get("request_attempts", 1)),
            metrics=metrics,
        )

    def _usage_snapshot(self) -> Mapping[str, Any]:
        snapshot = getattr(self.agent, "model_usage_snapshot", None)
        if not callable(snapshot):
            return {}
        result = snapshot()
        return result if isinstance(result, Mapping) else {}

    @staticmethod
    def format_tool_results(results: Sequence[ToolResult]) -> Sequence[Mapping[str, Any]]:
        parts = [f"{result.name} [call_id={result.call_id}] status={result.status} ->\n"
                 f"{result.output}" for result in results]
        return ({"role": "user", "content": "Tool results:\n" +
                 "\n\n".join(parts) + "\n\nNext step?"},)


class CallbackToolExecutor:
    """Bridge a legacy ``execute(dict)`` dispatcher into the runtime contract."""

    def __init__(self, dispatch: Callable[[dict[str, Any]], str]) -> None:
        self.dispatch = dispatch

    def execute(self, call: ToolCall) -> str | ToolResult:
        return self.dispatch({"tool": call.name, **dict(call.arguments)})
