"""Protocols and token estimates shared by the runtime loop."""
from __future__ import annotations

import json
from copy import deepcopy as _copy_deepcopy
from dataclasses import dataclass, fields as dataclass_fields, is_dataclass
import threading
from typing import TYPE_CHECKING, Any, Callable, Mapping, Protocol, Sequence

if TYPE_CHECKING:
    from ..policy import PolicyDecision

# 确定性 deepcopy 统计（次数 + 序列化字节量），供测试度量，不用 wall time。
# 默认关闭：生产热路径不整份拷贝、不为字节统计做 json.dumps，也不计入计数器。
# 测试显式调用 enable_deepcopy_stats() 后，统计能力与口径保持不变。
_deepcopy_stats: dict[str, int] = {"calls": 0, "bytes": 0}
_deepcopy_stats_enabled: bool = False


def enable_deepcopy_stats() -> None:
    """显式开启 deepcopy 统计（测试专用；生产路径默认关闭）。"""
    global _deepcopy_stats_enabled
    _deepcopy_stats_enabled = True


def disable_deepcopy_stats() -> None:
    """关闭 deepcopy 统计，恢复生产快速路径。"""
    global _deepcopy_stats_enabled
    _deepcopy_stats_enabled = False


def reset_deepcopy_stats() -> None:
    """Zero the deterministic deepcopy counters (test-only harness)."""
    _deepcopy_stats["calls"] = 0
    _deepcopy_stats["bytes"] = 0


def get_deepcopy_stats() -> dict[str, int]:
    """Return a copy of the deterministic deepcopy counters."""
    return dict(_deepcopy_stats)


def _tracked_deepcopy(obj: Any) -> Any:
    if not _deepcopy_stats_enabled:
        # 快速路径：不拷贝、不序列化、不计入；对象按原样交给估算器。
        return obj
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
    CheckpointHookContext,
    CommandHookError,
    CommandHookSpec,
    CompactHookContext,
    HOOK_SLOTS,
    HOOK_SOURCE_RANK,
    HookRegistration,
    HookSlotSpec,
    HookTimeoutError,
    LifecycleHookContext,
    PermissionHookContext,
    SessionEndHookContext,
    SessionStartHookContext,
    ToolBatchHookContext,
    TurnHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
    run_command_hook,
)

# Both hook workers and synchronous listeners may publish a child probe.
_observer = threading.local()


def _notify_observer(callback, event: RuntimeEvent):
    previous = getattr(_observer, "event", None)
    _observer.event = event
    try:
        return callback(event)
    finally:
        _observer.event = previous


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
                                call: ToolCall, decision: PolicyDecision, *,
                                original_arguments: Mapping[str, Any] | None = None) -> None: ...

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
    """Return the adapter's request estimate.

    热路径只传浅列表，不整份 deepcopy、不做字节序列化统计；隔离拷贝只在测试
    显式开启统计时由 ``_tracked_deepcopy`` 执行。估算器缺失是契约违约，按
    ProtocolError 暴露，避免被 loop 归类为未知错误。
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


def _noop_hook(*_args: Any) -> None:
    """默认空操作钩子：快速路径直接返回，不进共享线程池。"""
    return None


def _allow_all_hook(_context: Any) -> ToolHookDecision:
    """默认放行钩子：不拦截、不改写参数。"""
    return ToolHookDecision(True)


@dataclass
class RuntimeHooks:
    before_model: Callable[[list[dict[str, Any]]], None] = _noop_hook
    on_event: Callable[[RuntimeEvent], None] = _noop_hook
    on_response: Callable[[ModelResponse], None] = _noop_hook
    after_response: Callable[[list[dict[str, Any]]], None] = _noop_hook
    after_results: Callable[[list[dict[str, Any]]], None] = _noop_hook
    history_lock: threading.RLock | None = None
    before_tool: Callable[[ToolHookContext], ToolHookDecision] = _allow_all_hook
    after_tool: Callable[[ToolHookContext, ToolResult], None] = _noop_hook
    # 停止前询问：可返回决策阻止本轮结束；返回 None 表示放行。
    before_stop: Callable[[LifecycleHookContext], ToolHookDecision | None] = _noop_hook
    # 已停止通知：观察类，返回值被忽略。
    on_stop: Callable[[LifecycleHookContext], None] = _noop_hook
    on_failure: Callable[[LifecycleHookContext], None] = _noop_hook
    on_session_start: Callable[[SessionStartHookContext], None] = _noop_hook
    on_user_submit: Callable[[UserPromptHookContext], None] = _noop_hook
    before_compact: Callable[[CompactHookContext], None] = _noop_hook
    after_compact: Callable[[CompactHookContext], None] = _noop_hook
    hook_timeout_seconds: float = 2.0
    # Digests of external command hooks approved for this process. A command
    # hook stays inert until its digest is listed here or trusted explicitly.
    trusted_hook_digests: tuple[str, ...] = ()
    post_tool_batch: Callable[[ToolBatchHookContext], None] = _noop_hook
    permission_denied: Callable[[PermissionHookContext], None] = _noop_hook
    stop_failure: Callable[[LifecycleHookContext], None] = _noop_hook
    interrupt: Callable[[LifecycleHookContext], None] = _noop_hook

    _EVENTS = (
        "before_model", "on_event", "on_response", "after_response", "after_results",
        "before_tool", "after_tool", "before_stop", "on_stop", "on_failure",
        "on_session_start", "on_user_submit", "before_compact", "after_compact",
        "post_tool_batch", "permission_denied", "stop_failure", "interrupt",
    )
    _DECISION_EVENTS = frozenset({"before_tool", "before_stop"})

    def __post_init__(self) -> None:
        self._slot_specs: dict[str, HookSlotSpec] = dict(HOOK_SLOTS)
        self._decision_slots = {name for name, spec in self._slot_specs.items()
                                if spec.policy == "decide"}
        self._trusted_digests = set(self.trusted_hook_digests)
        self._pending_command_hooks: list[CommandHookSpec] = []
        # B12 批准留痕：每次激活外部命令钩子都记下摘要、槽位与来源，可回放核对。
        self._trust_log: list[dict[str, Any]] = []
        chains: dict[str, list[HookRegistration]] = {
            name: [] for name in self._slot_specs}
        for event in self._EVENTS:
            hook = getattr(self, event)
            if not callable(hook):
                raise TypeError(f"{event} hook must be callable")
            chains[event] = [HookRegistration("builtin", hook)]
        self._chains = chains

    def register_slot(self, spec: HookSlotSpec) -> None:
        """Declare a new named extension point at runtime.

        A domain adapter can call this during assembly and then register
        in-process or command hooks against the slot; the kernel is untouched.
        """
        if not isinstance(spec, HookSlotSpec):
            raise TypeError("spec must be a HookSlotSpec")
        existing = self._slot_specs.get(spec.name)
        if existing is not None:
            if existing != spec:
                raise ValueError(f"hook slot {spec.name!r} already exists")
            return
        self._slot_specs[spec.name] = spec
        self._chains[spec.name] = []
        if spec.policy == "decide":
            self._decision_slots.add(spec.name)

    def register(self, event: str, registration: HookRegistration) -> None:
        if event not in self._slot_specs:
            raise ValueError(f"unknown hook event {event}")
        if not isinstance(registration, HookRegistration):
            raise TypeError("registration must be a HookRegistration")
        self._chains[event].append(registration)

    def register_command_hook(
            self, slot: str, argv: Sequence[str], *, source: str = "user",
            timeout_seconds: float = 5.0,
            env: Mapping[str, str] | None = None,
            trusted: bool = False) -> CommandHookSpec:
        """Attach an external command hook to a slot.

        Untrusted hooks are recorded but never executed. Re-register with
        ``trusted=True`` or call ``trust_command_hook`` with the returned
        digest to activate one.
        """
        if slot not in self._slot_specs:
            raise ValueError(f"unknown hook slot {slot!r}")
        spec = CommandHookSpec(
            slot=slot, argv=tuple(str(item) for item in argv),
            source=source, timeout_seconds=timeout_seconds,
            env=tuple(sorted((str(key), str(value))
                             for key, value in (env or {}).items())))
        if not trusted and spec.digest not in self._trusted_digests:
            self._pending_command_hooks.append(spec)
            return spec
        self._record_trust(spec, "explicit" if trusted else "preapproved")
        self.register(slot, HookRegistration(
            spec.source, self._command_callable(spec),
            timeout_seconds=spec.timeout_seconds + 1.0))
        return spec

    def _record_trust(self, spec: CommandHookSpec, approval: str) -> None:
        self._trust_log.append({
            "digest": spec.digest,
            "slot": spec.slot,
            "argv": list(spec.argv),
            "origin": spec.source,
            "timeout_seconds": spec.timeout_seconds,
            "approval": approval,
        })

    @property
    def trust_log(self) -> tuple[dict[str, Any], ...]:
        """外部命令钩子的批准留痕（只读副本，按批准顺序）。"""
        return tuple(dict(entry) for entry in self._trust_log)

    def trust_command_hook(self, digest: str) -> None:
        """Trust one command-hook digest and activate matching pending hooks."""
        if not isinstance(digest, str) or not digest.strip():
            raise ValueError("digest must be non-empty text")
        self._trusted_digests.add(digest)
        for spec in list(self._pending_command_hooks):
            if spec.digest != digest:
                continue
            self._pending_command_hooks.remove(spec)
            self._record_trust(spec, "digest")
            self.register(spec.slot, HookRegistration(
                spec.source, self._command_callable(spec),
                timeout_seconds=spec.timeout_seconds + 1.0))

    @property
    def pending_command_hooks(self) -> tuple[CommandHookSpec, ...]:
        """Command hooks recorded but not yet trusted (never executed)."""
        return tuple(self._pending_command_hooks)

    def _command_callable(self, spec: CommandHookSpec) -> Callable:
        decide = self._slot_specs[spec.slot].policy == "decide"

        def invoke(*args: Any) -> Any:
            payload = {"slot": spec.slot,
                       "arguments": [_jsonable(arg) for arg in args]}
            return run_command_hook(spec, payload, decide=decide)

        return invoke

    def _ordered(self, event: str) -> list[HookRegistration]:
        indexed = list(enumerate(self._chains[event]))
        indexed.sort(key=lambda item: (HOOK_SOURCE_RANK.get(item[1].source, len(HOOK_SOURCE_RANK)), item[0]))
        return [item[1] for item in indexed]

    def call(self, event: str, *args: Any) -> ToolHookDecision | None:
        """按来源优先级执行责任链。block 优先，context/arguments 高优先级覆盖低优先级。"""
        if event not in self._slot_specs:
            raise ValueError(f"unknown hook event {event}")
        expected_context = self._slot_specs[event].context_type
        if expected_context is not None and (
                len(args) != 1 or not isinstance(args[0], expected_context)):
            raise ProtocolError(
                f"{event} hook requires one {expected_context.__name__} context")
        merged, first_error = self._invoke_chain(event, args)
        self._raise_chain_error(event, merged, first_error)
        return self._final_decision(event, merged)

    def _invoke_chain(self, event: str, args: tuple[Any, ...]
                      ) -> tuple[ToolHookDecision | None, Exception | None]:
        """依次执行钩子并保留首个错误；后出现的 block 决策可以压制该错误。"""
        merged: ToolHookDecision | None = None
        first_error: Exception | None = None
        for registration in self._ordered(event):
            skip, result, error = self._invoke_registration(event, registration, args)
            if error is not None:
                if first_error is None:
                    first_error = error
                continue
            if skip or event not in self._decision_slots:
                continue
            merged = _merge_hook_decision(merged, result)
        return merged, first_error

    def _invoke_registration(self, event: str, registration: HookRegistration,
                             args: tuple[Any, ...]) -> tuple[bool, Any, Exception | None]:
        """执行单个钩子：返回 (是否跳过, 决策结果, 首个错误)。"""
        hook = registration.hook
        if self._skips_registration(event, hook):
            return True, None, None
        slot_spec = self._slot_specs.get(event)
        timeout = (registration.timeout_seconds
                   or (slot_spec.timeout_seconds if slot_spec else None)
                   or self.hook_timeout_seconds)
        try:
            result = invoke_hook_with_timeout(
                lambda: _notify_observer(hook, args[0]) if event == "on_event" else hook(*args),
                timeout_seconds=timeout)
        except Exception as exc:
            return False, None, exc
        if event not in self._decision_slots:
            return False, None, None
        if event == "before_stop" and result is None:
            return True, None, None
        if not isinstance(result, ToolHookDecision):
            return False, None, ProtocolError(
                f"{event} hook must return ToolHookDecision"
                + (" or None" if event == "before_stop" else ""))
        return False, result, None

    def _skips_registration(self, event: str, hook: Callable) -> bool:
        """空操作钩子和决策事件上的默认放行钩子不参与责任链。"""
        if hook is _noop_hook:
            return True
        return event in self._decision_slots and hook is _allow_all_hook

    def _raise_chain_error(self, event: str, merged: ToolHookDecision | None,
                           first_error: Exception | None) -> None:
        """错误收口：block 决策优先；before_tool 只有最终放行时才报错。"""
        if first_error is None:
            return
        slot_spec = self._slot_specs.get(event)
        if slot_spec is not None and slot_spec.error_policy == "swallow":
            return
        if event == "before_tool":
            if merged is None or merged.allow:
                raise first_error
            return
        if event == "before_stop" and merged is not None and not merged.allow:
            return
        raise first_error

    @staticmethod
    def _final_decision(event: str, merged: ToolHookDecision | None
                        ) -> ToolHookDecision | None:
        """before_tool 无有效钩子时默认放行；其余事件返回合并结果。"""
        if event == "before_tool" and merged is None:
            return ToolHookDecision(True)
        return merged


def _jsonable(value: Any) -> Any:
    """Best-effort JSON view of a hook payload for external command hooks."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _jsonable(getattr(value, field.name))
                for field in dataclass_fields(value)}
    return repr(value)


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
        force_continue=bool(higher.force_continue or lower.force_continue),
        stop_reason=higher.stop_reason or lower.stop_reason,
    )


