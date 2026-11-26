"""Protocols and token estimates shared by the runtime loop."""
from __future__ import annotations

import json
from copy import deepcopy as _copy_deepcopy
from dataclasses import dataclass
import threading
from typing import Any, Callable, Mapping, Protocol, Sequence

# 确定性 deepcopy 统计（次数 + 序列化字节量），供测试度量，不用 wall time。
# 默认累计；测试可 reset_deepcopy_stats() 归零。生产路径不读取本统计。
_deepcopy_stats: dict[str, int] = {"calls": 0, "bytes": 0}


def reset_deepcopy_stats() -> None:
    """Zero the deterministic deepcopy counters (test-only harness)."""
    _deepcopy_stats["calls"] = 0
    _deepcopy_stats["bytes"] = 0


def get_deepcopy_stats() -> dict[str, int]:
    """Return a copy of the deterministic deepcopy counters."""
    return dict(_deepcopy_stats)


def _tracked_deepcopy(obj: Any) -> Any:
    result = _copy_deepcopy(obj)
    _deepcopy_stats["calls"] += 1
    try:
        _deepcopy_stats["bytes"] += len(json.dumps(result, ensure_ascii=False,
                                                   default=str).encode("utf-8"))
    except (TypeError, ValueError):
        _deepcopy_stats["bytes"] += 0
    return result

from ..contracts import (
    ModelRequestContext,
    ModelResponse,
    ProtocolError,
    RuntimeEvent,
    ToolCall,
    ToolHookContext,
    ToolHookDecision,
    ToolResult,
)
from .hooks import (
    CompactHookContext,
    HOOK_SOURCE_RANK,
    HookRegistration,
    LifecycleHookContext,
    SessionStartHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
)

class ModelAdapter(Protocol):
    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse: ...

    def format_tool_results(self, results: Sequence[ToolResult]) -> Sequence[Mapping[str, Any]]: ...


class ContextualModelAdapter(Protocol):
    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext) -> ModelResponse: ...


class ToolExecutor(Protocol):
    def execute(self, call: ToolCall) -> str | ToolResult: ...


class RuntimeJournal(Protocol):
    def begin_run(self, session_id: str, run_id: str,
                  initial_messages: Sequence[Mapping[str, Any]] = (), *,
                  input_id: str | None = None) -> None: ...

    def commit_model_response(self, session_id: str, run_id: str, turn_id: str,
                              response: ModelResponse) -> None: ...

    def start_tool_calls(self, run_id: str, calls: Sequence[ToolCall]) -> None: ...

    def record_approval_request(self, session_id: str, run_id: str,
                                call: ToolCall, decision: PolicyDecision) -> None: ...

    def finish_tool_call(self, run_id: str, result: ToolResult) -> None: ...

    def commit_tool_results(self, session_id: str, run_id: str, results: Sequence[ToolResult],
                            messages: Sequence[Mapping[str, Any]]) -> None: ...

    def append_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]], *,
                        run_id: str | None = None, source: str = "runtime") -> None: ...

    def append_event(self, event: RuntimeEvent) -> RuntimeEvent: ...

    def append_events(self, events: Sequence[RuntimeEvent]) -> list[RuntimeEvent]: ...

    def save_checkpoint(self, session_id: str, run_id: str,
                        state: Mapping[str, Any]) -> int: ...

    def finish_run(self, session_id: str, run_id: str, status: str,
                   outcome: Mapping[str, Any]) -> None: ...


def _estimate_request_tokens(model: Any, messages: Sequence[Mapping[str, Any]],
                             output_tokens: int) -> int:
    """Return the adapter's request estimate computed on an isolated copy.

    The deepcopy is deliberate: adapters may normalize or mutate the messages
    they receive, and the runtime history must stay untouched. A missing
    estimator is a contract violation, so it surfaces as ProtocolError rather
    than an AttributeError that the loop would classify as unknown.
    """
    estimator = getattr(model, "estimate_request_tokens", None)
    if not callable(estimator):
        raise ProtocolError("model adapter must provide estimate_request_tokens")
    estimate = estimator(_tracked_deepcopy(list(messages)), output_tokens)
    if type(estimate) is not int or estimate < 0:
        raise ProtocolError("model token estimator must return a non-negative integer")
    return estimate


def _estimate_on_snapshot(model: Any, snapshot: Sequence[Mapping[str, Any]],
                         output_tokens: int) -> int:
    """Estimate against an already-isolated snapshot, without another deepcopy.

    前置：``snapshot`` 已是独立深拷贝（调用方一次性制备）。易误解点：这里只传浅
    列表，条目与快照共享；估算器若改写条目只影响快照，不会回到运行时历史。复用同
    一份快照支撑二分内多次估算，避免每轮对同一份历史重复整份拷贝。
    """
    estimator = getattr(model, "estimate_request_tokens", None)
    if not callable(estimator):
        raise ProtocolError("model adapter must provide estimate_request_tokens")
    estimate = estimator(list(snapshot), output_tokens)
    if type(estimate) is not int or estimate < 0:
        raise ProtocolError("model token estimator must return a non-negative integer")
    return estimate


def _context_output_limit(model: Any, messages: Sequence[Mapping[str, Any]],
                          context_window_tokens: int) -> tuple[int, int]:
    output_limit = getattr(model, "output_token_limit", None)
    if type(output_limit) is not int or output_limit < 1:
        raise ProtocolError("model adapter must expose a positive output token limit")
    # 本轮只制备一份独立快照，二分内多次估算复用它，不再逐次整份 deepcopy。
    snapshot = _tracked_deepcopy(list(messages))
    input_estimate = _estimate_on_snapshot(model, snapshot, 0)
    one_token_estimate = _estimate_on_snapshot(model, snapshot, 1)
    if one_token_estimate < input_estimate:
        raise ProtocolError("model token estimate decreased when reserving output")
    if one_token_estimate > context_window_tokens:
        return 0, one_token_estimate
    low, high = 1, output_limit
    while low < high:
        middle = (low + high + 1) // 2
        if _estimate_on_snapshot(model, snapshot, middle) <= context_window_tokens:
            low = middle
        else:
            high = middle - 1
    return low, _estimate_on_snapshot(model, snapshot, low)


@dataclass
class RuntimeHooks:
    before_model: Callable[[list[dict[str, Any]]], None] = lambda _messages: None
    on_event: Callable[[RuntimeEvent], None] = lambda _event: None
    on_response: Callable[[ModelResponse], None] = lambda _response: None
    after_response: Callable[[list[dict[str, Any]]], None] = lambda _messages: None
    after_results: Callable[[list[dict[str, Any]]], None] = lambda _messages: None
    history_lock: threading.RLock | None = None
    before_tool: Callable[[ToolHookContext], ToolHookDecision] = (
        lambda _context: ToolHookDecision(True)
    )
    after_tool: Callable[[ToolHookContext, ToolResult], None] = (
        lambda _context, _result: None
    )
    on_stop: Callable[[LifecycleHookContext], ToolHookDecision | None] = lambda _context: None
    on_failure: Callable[[LifecycleHookContext], None] = lambda _context: None
    on_session_start: Callable[[SessionStartHookContext], None] = lambda _context: None
    on_user_submit: Callable[[UserPromptHookContext], None] = lambda _context: None
    before_compact: Callable[[CompactHookContext], None] = lambda _context: None
    after_compact: Callable[[CompactHookContext], None] = lambda _context: None
    hook_timeout_seconds: float = 2.0

    _EVENTS = (
        "before_model", "on_event", "on_response", "after_response", "after_results",
        "before_tool", "after_tool", "on_stop", "on_failure",
        "on_session_start", "on_user_submit", "before_compact", "after_compact",
    )
    _DECISION_EVENTS = frozenset({"before_tool", "on_stop"})

    def __post_init__(self) -> None:
        chains: dict[str, list[HookRegistration]] = {}
        for event in self._EVENTS:
            hook = getattr(self, event)
            if not callable(hook):
                raise TypeError(f"{event} hook must be callable")
            chains[event] = [HookRegistration("builtin", hook)]
        self._chains = chains

    def register(self, event: str, registration: HookRegistration) -> None:
        if event not in self._EVENTS:
            raise ValueError(f"unknown hook event {event}")
        if not isinstance(registration, HookRegistration):
            raise TypeError("registration must be a HookRegistration")
        self._chains[event].append(registration)

    def _ordered(self, event: str) -> list[HookRegistration]:
        indexed = list(enumerate(self._chains[event]))
        indexed.sort(key=lambda item: (HOOK_SOURCE_RANK.get(item[1].source, len(HOOK_SOURCE_RANK)), item[0]))
        return [item[1] for item in indexed]

    def call(self, event: str, *args: Any) -> ToolHookDecision | None:
        """按来源优先级执行责任链。block 优先，context/arguments 高优先级覆盖低优先级。"""
        if event not in self._EVENTS:
            raise ValueError(f"unknown hook event {event}")
        merged: ToolHookDecision | None = None
        first_error: Exception | None = None
        for registration in self._ordered(event):
            try:
                result = invoke_hook_with_timeout(
                    lambda registration=registration: registration.hook(*args),
                    timeout_seconds=self.hook_timeout_seconds)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
                continue
            if event not in self._DECISION_EVENTS:
                continue
            if event == "on_stop" and result is None:
                continue
            if not isinstance(result, ToolHookDecision):
                if first_error is None:
                    first_error = ProtocolError(
                        f"{event} hook must return ToolHookDecision"
                        + (" or None" if event == "on_stop" else ""))
                continue
            merged = _merge_hook_decision(merged, result)
        if event == "before_tool" and first_error is not None and (merged is None or merged.allow):
            raise first_error
        if event != "before_tool" and first_error is not None and not (event == "on_stop" and merged is not None and not merged.allow):
            raise first_error
        if event == "before_tool" and merged is None:
            return ToolHookDecision(True)
        return merged


def _merge_hook_decision(higher: ToolHookDecision | None,
                         lower: ToolHookDecision) -> ToolHookDecision:
    if higher is None:
        return lower
    if not higher.allow:
        allow = False
        reason = higher.reason or lower.reason or higher.stop_reason or lower.stop_reason
    elif not lower.allow:
        allow = False
        reason = lower.reason or lower.stop_reason or higher.reason
    else:
        allow = True
        reason = higher.reason or lower.reason
    if not allow and not str(reason).strip():
        reason = "blocked by hook"
    return ToolHookDecision(
        allow,
        reason=reason,
        arguments=higher.arguments if higher.arguments is not None else lower.arguments,
        context=higher.context if higher.context is not None else lower.context,
        force_continue=bool(allow and (higher.force_continue or lower.force_continue)),
        stop_reason=higher.stop_reason or lower.stop_reason,
    )


