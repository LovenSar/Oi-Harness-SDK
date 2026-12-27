"""Shared validation, authorization, scheduling, and result handling for tool calls."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import threading
import time
from typing import Any, Mapping, Sequence

from ..resources.spill import spill_output
from ..contracts import ProtocolError, ToolCall, ToolHookContext, ToolHookDecision, ToolResult
from ..extensions.hooks import PermissionHookContext
from ..policy import (
    AllowAllPolicy,
    CapabilityPolicy,
    PolicyAction,
    PolicyDecision,
    PolicyRequest,
    arguments_digest,
)
from ..tools._core import (
    TOOL_SPECS,
    ToolSpec,
    _validate_spec_arguments,
    _validate_tool_arguments,
    normalize_tool_arguments,
    resolve_tool_spec,
)
from ..transport.json_codec import dumps
from ..observability.diagnostics import timed_phase


_IMMUTABLE_ARG_TYPES = (str, int, float, bool, type(None))


def _clone_arg_value(value: Any) -> Any:
    vtype = type(value)
    if vtype in _IMMUTABLE_ARG_TYPES:
        return value
    if vtype is dict:
        return {k: _clone_arg_value(v) for k, v in value.items()}
    if vtype is list:
        return [_clone_arg_value(item) for item in value]
    return deepcopy(value)


class _ScopedCancel:
    """批次内取消句柄。只读范围只观察全局事件，副作用范围同时观察同批兄弟失败。"""

    def __init__(self, parent: threading.Event, sibling: threading.Event | None = None) -> None:
        self._parent = parent
        self._sibling = sibling

    def is_set(self) -> bool:
        return self._parent.is_set() or (
            self._sibling is not None and self._sibling.is_set())

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._sibling is None:
            return self._parent.wait(timeout)
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            step = 0.02
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return self.is_set()
                step = min(step, remaining)
            if self._parent.wait(step):
                return True
        return True

    def set(self) -> None:
        # 工具侧请求取消时向上汇到全局事件，并联动同批兄弟，保持旧的全局传播语义。
        self._parent.set()
        if self._sibling is not None:
            self._sibling.set()


def _plain_hook_context(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _plain_hook_context(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_hook_context(item) for item in value]
    return value


class ToolExecutionMixin:
    _batch_cancel: threading.Event | None = None

    def _has_active_hook(self, event: str) -> bool:
        """Return False when *event* only has no-op / allow-all builtin hooks."""
        hooks = getattr(self, "hooks", None)
        chains = getattr(hooks, "_chains", None)
        if not isinstance(chains, Mapping):
            return True
        regs = chains.get(event)
        if not regs:
            return False
        skips = getattr(hooks, "_skips_registration", None)
        if not callable(skips):
            return True
        return any(not skips(event, reg.hook) for reg in regs)

    def _policy_state_key(self, spec: ToolSpec) -> tuple[Any, ...] | None:
        """Return an immutable snapshot key for built-in pure policies, else None."""
        policy = getattr(self, "policy", None)
        ptype = type(policy)
        if "authorize" in getattr(policy, "__dict__", {}):
            return None
        if ptype is AllowAllPolicy:
            return (
                AllowAllPolicy,
                id(policy),
                policy.version,
                policy.deny_rules,
                self.workspace,
                id(spec),
            )
        if ptype is CapabilityPolicy:
            return (
                CapabilityPolicy,
                id(policy),
                policy.version,
                policy.capabilities,
                policy.approval_required,
                policy.grants,
                tuple((k, tuple(v)) for k, v in sorted(policy.tool_capabilities.items())),
                policy.workspace,
                policy.read_only,
                policy.deny_rules,
                self.workspace,
                id(spec),
            )
        return None

    def _cached_allow_decision(self, call: ToolCall, spec: ToolSpec) -> PolicyDecision | None:
        cache = getattr(self, "_auth_cache", None)
        if not cache or self._journal_error:
            return None
        entry = cache.get(call.id)
        if entry is None:
            return None
        cached_call, cached_args, cached_spec, cached_key, decision = entry
        if (call.id != cached_call.id
                or call.name != cached_call.name
                or spec is not cached_spec
                or call.arguments != cached_args):
            return None
        current_key = self._policy_state_key(spec)
        if current_key is None or current_key != cached_key:
            return None
        return decision

    def _preflight(self, call: ToolCall) -> tuple[ToolResult | None, PolicyDecision | None]:
        if self._stop_status() is not None:
            return ToolResult(call.id, call.name, "", "cancelled", "not started"), None
        native = dict(call.native)
        native["_oi_original_arguments"] = _clone_arg_value(dict(call.arguments))
        call = replace(call, native=native)
        spec, canonical = resolve_tool_spec(self.tool_specs, call.name)
        if spec is None:
            error = f"Error: unknown tool {call.name!r}"
            return ToolResult(call.id, call.name, error, "rejected", error), None
        if canonical != call.name:
            self._emit("tool_alias", call_id=call.id, requested_name=call.name,
                       name=canonical)
            call = replace(call, name=canonical)
        if call.argument_error:
            return ToolResult(call.id, call.name, call.argument_error,
                              "rejected", call.argument_error), None
        parent_preflight = getattr(self.tools, "preflight", None)
        if callable(parent_preflight):
            try:
                call = parent_preflight(call)
            except Exception:
                error = "Error: parent tool preflight failed"
                return ToolResult(call.id, call.name, error, "rejected", error), None
        else:
            try:
                call = replace(
                    call, arguments=normalize_tool_arguments(spec, call.arguments))
            except Exception:
                error = "Error: tool argument normalization failed"
                return ToolResult(call.id, call.name, error, "rejected", error), None
            normalized_arguments: dict[str, Any] = {}
            spec, validation = self._validated_spec(
                call, arguments_normalized=True,
                normalized_target=normalized_arguments)
            if validation:
                return ToolResult(
                    call.id, call.name, validation, "rejected", validation), None
            call = replace(call, arguments=normalized_arguments)
        self._prepared_calls[call.id] = call
        return self._authorize_preflight(call, spec)

    def _preflight_hook(self, call: ToolCall) -> tuple[ToolResult | None, PolicyDecision | None]:
        call = self._prepared_calls.get(call.id, call)
        if self._stop_status() is not None:
            return ToolResult(call.id, call.name, "", "cancelled", "not started"), None
        spec = self.tool_specs.get(call.name)
        if spec is None:
            return ToolResult(call.id, call.name, "", "rejected", "tool disappeared"), None
        decision = self._cached_allow_decision(call, spec)
        if decision is None:
            blocked, decision = self._authorize_preflight(
                call, spec, event_kind="tool_hook_authorization_rechecked",
            )
            if blocked is not None:
                return blocked, decision
        if self._stop_status() is not None or self.cancel_event.is_set():
            return ToolResult(call.id, call.name, "", "cancelled", "not started"), decision
        if not self._has_active_hook("before_tool"):
            return None, decision
        blocked, hook_decision = self._before_tool_result(call)
        if blocked is not None:
            return blocked, None
        if hook_decision is None or hook_decision.arguments is None:
            return None, decision
        if dict(hook_decision.arguments) == dict(call.arguments):
            return None, decision
        parent_preflight = getattr(self.tools, "preflight", None)
        changed_call = replace(call, arguments=hook_decision.arguments)
        if callable(parent_preflight):
            try:
                call = parent_preflight(changed_call)
            except Exception:
                error = "Error: parent tool preflight failed"
                return ToolResult(call.id, call.name, error, "rejected", error), None
            spec = self.tool_specs.get(call.name)
            if spec is None:
                return ToolResult(call.id, call.name, "Error: tool disappeared",
                                  "rejected", "tool disappeared"), None
        else:
            try:
                normalized = normalize_tool_arguments(spec, changed_call.arguments)
            except Exception:
                error = "Error: tool argument normalization failed"
                return ToolResult(call.id, call.name, error, "rejected", error), None
            changed_call = replace(changed_call, arguments=normalized)
            normalized_arguments = {}
            spec, validation = self._validated_spec(
                changed_call, arguments_normalized=True,
                normalized_target=normalized_arguments)
            if validation:
                return ToolResult(
                    call.id, call.name, validation, "rejected", validation), None
            call = replace(changed_call, arguments=normalized_arguments)
        self._prepared_calls[call.id] = call
        cached = self._cached_allow_decision(call, spec)
        if cached is not None:
            return None, cached
        return self._authorize_preflight(call, spec)

    def _validated_spec(self, call: ToolCall, *, arguments_normalized: bool = False,
                        normalized_target: dict[str, Any] | None = None
                        ) -> tuple[ToolSpec | None, str | None]:
        spec = self.tool_specs.get(call.name)
        if spec is None:
            return None, f"Error: unknown tool {call.name!r}"
        if TOOL_SPECS.get(call.name) is spec:
            return spec, _validate_tool_arguments(
                call.name, call.arguments,
                normalize_compatibility=not arguments_normalized,
                normalized_target=normalized_target)
        return spec, _validate_spec_arguments(
            spec, call.arguments,
            normalize_compatibility=not arguments_normalized,
            normalized_target=normalized_target)

    def _before_tool_result(self, call: ToolCall
                            ) -> tuple[ToolResult | None, ToolHookDecision | None]:
        try:
            hook_decision = self.hooks.call("before_tool", self._tool_hook_context(call))
            if not isinstance(hook_decision, ToolHookDecision):
                raise ProtocolError("before_tool hook must return ToolHookDecision")
            rendered = ""
            if hook_decision.allow and hook_decision.context:
                rendered = dumps(_plain_hook_context(hook_decision.context),
                                 sort_keys=True)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:1000]
            self._emit("tool_hook_error", call_id=call.id, name=call.name,
                       phase="before_tool", error=error)
            return ToolResult(call.id, call.name,
                              "Tool hook failed; tool was not executed",
                              "not_started", error), None
        if self._journal_error:
            return ToolResult(call.id, call.name,
                              "Tool hook could not be recorded; tool was not executed",
                              "not_started", self._journal_error), None
        if not hook_decision.allow:
            self._emit("tool_hook_blocked", call_id=call.id, name=call.name,
                       reason=hook_decision.reason[:1000])
            return ToolResult(call.id, call.name,
                              "Tool hook blocked the call; tool was not executed",
                              "rejected", hook_decision.reason), hook_decision
        if rendered:
            self._append(({"role": "user", "content": "[additional context]\n" + rendered},))
        if self._stop_status() is not None:
            return ToolResult(call.id, call.name, "", "cancelled", "not started"), hook_decision
        return None, hook_decision

    def _authorize_preflight(self, call: ToolCall, spec: ToolSpec, *,
                             event_kind: str = "tool_authorization",
                             batch_cancel: threading.Event | None = None,
                             cache_result: bool = True,
                             ) -> tuple[ToolResult | None, PolicyDecision | None]:
        decision, error = self._policy_decision(call, spec)
        if error:
            return ToolResult(call.id, call.name, "Error: authorization failed", "rejected",
                              error), None
        if batch_cancel is not None and decision.action == PolicyAction.REQUIRE_APPROVAL:
            batch_cancel.set()
        self._emit_authorization(event_kind, decision)
        if decision.action == PolicyAction.DENY:
            observer = getattr(self, "_observe_hook", None)
            if callable(observer):
                observer("permission_denied", PermissionHookContext(
                    self.session_id, self.run_id, call.id, call.name,
                    str(decision.reason or ""),
                    tuple(decision.required_capabilities or ())))
            return ToolResult(call.id, call.name, "Error: tool not authorized",
                              "rejected", decision.reason), decision
        if decision.action == PolicyAction.REQUIRE_APPROVAL:
            return self._approval_preflight(call, decision), decision
        if decision.action != PolicyAction.ALLOW:
            return ToolResult(call.id, call.name, "Error: invalid authorization decision",
                              "rejected", "tool policy returned an unknown action"), decision
        if self._journal_error:
            return ToolResult(call.id, call.name, "Error: authorization could not be recorded",
                              "not_started", self._journal_error), decision
        if cache_result:
            cache = getattr(self, "_auth_cache", None)
            if isinstance(cache, dict):
                state_key = self._policy_state_key(spec)
                if state_key is not None:
                    cache[call.id] = (
                        call, _clone_arg_value(dict(call.arguments)), spec, state_key, decision,
                    )
        return None, decision

    def _approval_preflight(self, call: ToolCall, decision: PolicyDecision) -> ToolResult:
        if self.journal is not None:
            try:
                original_arguments = call.native.get(
                    "_oi_original_arguments", call.arguments)
                self.journal.record_approval_request(
                    self.session_id, self.run_id, call, decision,
                    original_arguments=original_arguments)
            except Exception as exc:
                error = (f"approval request persistence failed: "
                         f"{type(exc).__name__}: {exc}")[:1000]
                return ToolResult(
                    call.id, call.name,
                    "Approval request could not be stored; tool was not executed",
                    "not_started", error)
        try:
            self.hooks.call("permission_request", PermissionHookContext(
                self.session_id, self.run_id, call.id, call.name,
                str(decision.reason or ""),
                tuple(decision.required_capabilities or ())))
        except Exception:
            pass
        return ToolResult(call.id, call.name, "Approval required; tool was not executed",
                          "approval_required", decision.reason)

    def _tool_hook_context(self, call: ToolCall) -> ToolHookContext:
        return ToolHookContext(
            session_id=self.session_id,
            run_id=self.run_id,
            workspace=self.workspace,
            call_id=call.id,
            tool_name=call.name,
            arguments=call.arguments,
            ordinal=call.ordinal,
        )

    def _policy_decision(self, call: ToolCall, spec: ToolSpec) -> tuple[PolicyDecision | None, str]:
        try:
            decision = self.policy.authorize(PolicyRequest(
                self.session_id, self.run_id, self.workspace, call, spec))
            if not isinstance(decision, PolicyDecision):
                raise ProtocolError("tool policy must return PolicyDecision")
            expected_workspace = self.workspace or str(getattr(self.policy, "workspace", ""))
            if (decision.call_id != call.id or decision.tool_name != call.name or
                    decision.arguments_sha256 != arguments_digest(call) or
                    decision.workspace != expected_workspace):
                raise ProtocolError("tool policy returned a decision for a different call context")
            return decision, ""
        except Exception as exc:
            return None, f"tool policy failed closed: {type(exc).__name__}: {exc}"[:1000]

    def _emit_authorization(self, kind: str, decision: PolicyDecision) -> None:
        self._emit(kind, call_id=decision.call_id, name=decision.tool_name,
                   action=decision.action.value, rule_id=decision.rule_id,
                   policy_version=decision.policy_version,
                   arguments_sha256=decision.arguments_sha256,
                   workspace=decision.workspace,
                   required_capabilities=list(decision.required_capabilities))

    def _timed_execute_one(self, call: ToolCall,
                           expected_decision: PolicyDecision) -> ToolResult:
        started = time.monotonic()
        try:
            return self._spanned_execute_one(call, expected_decision)
        finally:
            self._tool_timings[call.id] = time.monotonic() - started

    def _spanned_execute_one(self, call: ToolCall,
                             expected_decision: PolicyDecision) -> ToolResult:
        """B14：工具执行开子 span（父为调用时栈顶/根 span），事件自动带 span_id。"""
        push = getattr(self, "_push_span", None)
        if not callable(push):
            return self._execute_one(call, expected_decision)
        span = push(f"tool:{call.name}",
                    attributes={"call_id": call.id, "name": call.name})
        result = self._execute_one(call, expected_decision)
        status = "ok" if result.status == "completed" else "error"
        pop = getattr(self, "_pop_span", None)
        if callable(pop):
            pop(span, status=status, error=result.error[:300])
        return result

    def _execute_one(self, call: ToolCall, expected_decision: PolicyDecision) -> ToolResult:
        call = getattr(self, "_prepared_calls", {}).get(call.id, call)
        spec = self.tool_specs.get(call.name)
        scope = self._cancel_scope(spec)
        batch_cancel = self._batch_cancel
        if self._scope_cancelled(scope, batch_cancel):
            return ToolResult(call.id, call.name, "", "cancelled", "not started")
        if spec is None:
            return ToolResult(call.id, call.name, "Error: authorization failed", "rejected", "tool disappeared")
        blocked = self._recheck_authorization(call, spec, expected_decision, batch_cancel)
        if blocked is not None:
            return blocked
        result, executed_spec = self._invoke_tool(call, spec, scope, batch_cancel)
        if result is None:
            return ToolResult(call.id, call.name, "", "cancelled", "not started")
        if batch_cancel is not None and result.side_effect_unknown:
            batch_cancel.set()
        self._run_after_tool_hook(call, result)
        self._notify_sibling_failure(executed_spec, result)
        return result

    def _scope_cancelled(self, scope: _ScopedCancel,
                         batch_cancel: threading.Event | None) -> bool:
        """取消判定：停止态、作用域事件（全局与同批兄弟）、批次审批后取消。"""
        return (self._stop_status() is not None or scope.is_set()
                or (batch_cancel is not None and batch_cancel.is_set()))

    def _recheck_authorization(self, call: ToolCall, spec: ToolSpec,
                               expected_decision: PolicyDecision,
                               batch_cancel: threading.Event | None) -> ToolResult | None:
        """执行前重取授权并核对决策指纹，返回阻断结果或 None。"""
        cached = self._cached_allow_decision(call, spec)
        if cached is not None and cached == expected_decision:
            self._emit_authorization("tool_authorization_rechecked", cached)
            return None
        blocked, decision = self._authorize_preflight(
            call, spec, event_kind="tool_authorization_rechecked",
            batch_cancel=batch_cancel, cache_result=False)
        if blocked is not None:
            return blocked
        if (decision.arguments_sha256 != expected_decision.arguments_sha256
                or decision.call_id != expected_decision.call_id
                or decision.tool_name != expected_decision.tool_name):
            return ToolResult(call.id, call.name, "Error: authorization context changed",
                              "rejected", "tool call changed after preflight")
        return None

    def _invoke_tool(self, call: ToolCall, spec: ToolSpec, scope: _ScopedCancel,
                     batch_cancel: threading.Event | None
                     ) -> tuple[ToolResult | None, ToolSpec | None]:
        """调用执行器并归一化结果；执行前取消返回 (None, 当时的规格)。"""
        try:
            execute_with_cancel = getattr(self.tools, "execute_with_cancel", None)
            if self._scope_cancelled(scope, batch_cancel):
                return None, spec
            if getattr(self, "_skills", None):
                self._skills.dispatch(call, self._emit)
            result = (execute_with_cancel(call, scope)
                      if callable(execute_with_cancel) else self.tools.execute(call))
            return self._classify_tool_result(call, result, batch_cancel), spec
        except Exception as exc:
            current = self.tool_specs.get(call.name)
            return self._tool_failure_result(call, current, exc), current

    def _classify_tool_result(self, call: ToolCall, result: Any,
                              batch_cancel: threading.Event | None) -> ToolResult:
        """把执行器返回值归一化为 ToolResult；副作用未知结果触发批次取消。"""
        if isinstance(result, ToolResult):
            if result.call_id != call.id or result.name != call.name:
                raise ProtocolError("tool executor returned a mismatched result")
            if batch_cancel is not None and result.side_effect_unknown:
                batch_cancel.set()
            return self._bound_tool_output(call, result)
        if not isinstance(result, str):
            raise ProtocolError("tool executor must return text or ToolResult")
        return self._bound_tool_output(call, ToolResult(call.id, call.name, result))

    @staticmethod
    def _tool_failure_result(call: ToolCall, spec: ToolSpec | None,
                             exc: Exception) -> ToolResult:
        """执行异常归类：按工具效果决定副作用是否未知。"""
        safe = f"{type(exc).__name__}: {exc}"[:1000]
        effect = getattr(spec.effect, "value", spec.effect) if spec else "unknown"
        unknown = effect in {"write", "irreversible", "unknown"}
        return ToolResult(call.id, call.name, "Error: tool execution failed",
                          "failed", safe, unknown)

    def render_tool_call(self, call: ToolCall) -> str:
        """A5：按工具注册的渲染方法生成调用预览。"""
        presentation = getattr(self, "tool_presentation", None)
        if presentation is None:
            from ..tools.presentation import ToolPresentation
            return ToolPresentation._default_call(call)
        return presentation.render_call(call)

    def render_tool_result(self, call: ToolCall, result: ToolResult) -> str:
        """A5：按工具注册的渲染方法生成结果摘要。"""
        presentation = getattr(self, "tool_presentation", None)
        if presentation is None:
            from ..tools.presentation import ToolPresentation
            return ToolPresentation._default_result(call, result)
        return presentation.render_result(call, result)

    def _apply_tool_context_modifiers(self, calls: Sequence[ToolCall],
                                      results: Sequence[ToolResult]
                                      ) -> list[dict[str, Any]]:
        """A5：工具执行后的上下文修正（contextModifier 等价物）。

        返回需要追加到消息列表的附加消息；modifier 的状态更新累积在
        ``self.tool_context_state``，失败只发事件不阻断主循环。
        """
        presentation = getattr(self, "tool_presentation", None)
        if presentation is None or not presentation.has_context_modifiers():
            return []
        call_by_id = {call.id: call for call in calls}
        state = getattr(self, "tool_context_state", None)
        if not isinstance(state, dict):
            state = {}
            self.tool_context_state = state
        appended: list[dict[str, Any]] = []
        for result in results:
            call = call_by_id.get(result.call_id) or ToolCall(
                result.call_id, result.name, {})
            view = {
                "session_id": getattr(self, "session_id", ""),
                "run_id": getattr(self, "run_id", ""),
                "workspace": getattr(self, "workspace", ""),
                "turn": getattr(self, "_turns_seen", 0),
                "messages_count": len(getattr(self, "messages", []) or []),
            }
            view.update(state)
            outcome = presentation.apply_context_modifiers(view, call, result)
            for error in outcome.errors:
                self._emit("tool_context_modifier_error", call_id=result.call_id,
                           name=result.name, error=error)
            patch = outcome.patch
            if patch.state:
                state.update(patch.state)
            for message in patch.append_messages:
                appended.append(dict(message))
            if outcome.applied or patch.state or patch.append_messages:
                self._emit("tool_context_modified", call_id=result.call_id,
                           name=result.name, applied=outcome.applied,
                           appended=len(patch.append_messages),
                           state_keys=sorted(str(key) for key in patch.state))
        return appended

    def _run_after_tool_hook(self, call: ToolCall, result: ToolResult) -> None:
        """观察类 after_tool 钩子的错误被吞掉，只记录事件。"""
        try:
            self.hooks.call("after_tool", self._tool_hook_context(call), result)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"[:1000]
            self._emit("tool_hook_error", call_id=call.id, name=call.name,
                       phase="after_tool", error=error)
        if result.status in {"failed", "error"} or result.error:
            try:
                self.hooks.call("after_tool_failure",
                                self._tool_hook_context(call), result)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"[:1000]
                self._emit("tool_hook_error", call_id=call.id, name=call.name,
                           phase="after_tool_failure", error=error)

    def _notify_sibling_failure(self, spec: ToolSpec | None, result: ToolResult) -> None:
        """副作用未知的失败才取消同批兄弟；已知的非零退出不吞后续独立调用。"""
        if not self._cancels_siblings(spec, result):
            return
        sibling = getattr(self, "_sibling_cancel", None)
        if sibling is not None:
            sibling.set()

    def _cancel_scope(self, spec: ToolSpec | None) -> _ScopedCancel:
        sibling = None if self._can_parallelize(spec) else getattr(self, "_sibling_cancel", None)
        return _ScopedCancel(self.cancel_event, sibling)

    @staticmethod
    def _cancels_siblings(spec: ToolSpec | None, result: ToolResult) -> bool:
        """写类工具失败是否取消同批独立兄弟（A9）。

        三种情况区分对待：
        - 副作用未知：必须取消兄弟，避免在状态不明时继续做别的写入；
        - 写类工具失败且没有明确退出码：视为半途中断，同样取消兄弟（对齐 CC
          Bash 类失败语义）；
        - 已知非零退出（exit_code 不为 None）：干净失败，保留失败隔离，不误杀
          同批其他独立调用。
        """
        if spec is None or ToolExecutionMixin._can_parallelize(spec):
            return False
        if result.status not in {"failed", "error"}:
            return False
        if bool(getattr(result, "side_effect_unknown", False)):
            return True
        effect = getattr(spec.effect, "value", spec.effect)
        return (effect in {"write", "irreversible", "unknown"}
                and result.exit_code is None)

    def _bound_tool_output(self, call: ToolCall, result: ToolResult) -> ToolResult:
        spec = self.tool_specs.get(call.name)
        limit = spec.max_output_chars if spec is not None else 8000
        if len(result.output) <= limit:
            return result
        if self.workspace:
            try:
                preview, path = spill_output(
                    result.output, Path(self.workspace) / "artifacts", call.name,
                    self._sequence, limit=limit, artifact_id=call.id,
                )
                if path is not None:
                    # The resource layer already budgets the body, but a limit
                    # smaller than the path header would still exceed the
                    # caller's bound; clamp here so the contract always holds.
                    return replace(result, output=preview[:limit], artifact_uri=str(path))
            except Exception as exc:
                # Any spill failure must degrade to "truncate + failed" here.
                # Letting a non-OSError bubble up would turn the whole call into
                # "tool execution failed" and discard the first ``limit`` chars
                # this frame already holds, so the model would see no output at
                # all. BaseException (cancel/exit) is deliberately not caught.
                spill_error = f"{type(exc).__name__}: {exc}"[:500]
            else:
                spill_error = "output spill returned no artifact"
        else:
            spill_error = "no workspace is configured for artifact storage"
        effect = getattr(spec.effect, "value", spec.effect) if spec else "unknown"
        notice = "\n[output truncated; artifact storage failed]"
        # The fallback must honour the same bound as a successful spill: keep
        # the notice (it is the only signal that no copy exists) and give the
        # remaining budget to the body, then hard-clamp for tiny limits.
        body = result.output[:max(0, limit - len(notice))]
        return replace(
            result,
            output=(body + notice)[:limit],
            status="failed",
            error=f"tool output could not be stored: {spill_error}",
            side_effect_unknown=(result.side_effect_unknown or
                                 effect in {"write", "irreversible", "unknown"}),
            artifact_uri="",
        )

    def _execute_batch(self, calls: Sequence[ToolCall],
                       decisions: Sequence[PolicyDecision],
                       stream: bool = False) -> list[ToolResult]:
        # D8 入队签名预留：stream 当前不改变整批执行语义。
        if len(calls) <= 1:
            return [self._timed_execute_one(call, decisions[0]) for call in calls]
        # Preserve the model's declaration order when parallel calls finish out of order.
        with ThreadPoolExecutor(max_workers=self.max_parallel_tools,
                                thread_name_prefix="agent-tool") as pool:
            futures = [pool.submit(self._timed_execute_one, call, decision)
                       for call, decision in zip(calls, decisions)]
            return [future.result() for future in futures]

    @staticmethod
    def _can_prestart(spec: ToolSpec | None) -> bool:
        if spec is None:
            return False
        effect = getattr(spec.effect, "value", spec.effect)
        return bool(spec.read_only and spec.parallel_safe and effect == "read")

    @classmethod
    def _can_parallelize(cls, spec: ToolSpec | None) -> bool:
        if spec is None:
            return False
        if spec.concurrent_safe:
            # The tool isolates the state of each call, so the batch may run
            # several of them at once even though the tool has side effects.
            return True
        return cls._can_prestart(spec)

    def _batch_waits_for_approval(
        self, preflight: Sequence[tuple[ToolResult | None, PolicyDecision | None]],
    ) -> bool:
        return any(
            result is not None and (
                result.status == "approval_required"
                or (result.status == "not_started" and (
                    result.error.startswith("approval request persistence failed:")
                    or bool(self._journal_error)
                ))
            )
            for result, _decision in preflight
        )

    def _execute_calls(self, calls: Sequence[ToolCall],
                       stream: bool = False) -> list[ToolResult]:
        with timed_phase(self, "tool_execute", call_count=len(calls)):
            return self._execute_calls_inner(calls, stream)

    def _execute_calls_inner(self, calls: Sequence[ToolCall],
                             stream: bool = False) -> list[ToolResult]:
        # D8 入队签名预留：stream 当前不改变整批执行语义。
        self._prepared_calls = {}
        self._tool_timings = {}
        self._auth_cache = {}
        self._sibling_cancel = threading.Event()
        # An approval hold pauses the whole batch before any extension gets control.
        preflight = [self._preflight(call) for call in calls]
        if not self._batch_waits_for_approval(preflight):
            for index, (call, (result, decision)) in enumerate(zip(calls, preflight)):
                if result is None and decision is not None:
                    preflight[index] = self._preflight_hook(call)
                    if self._batch_waits_for_approval((preflight[index],)):
                        break
        if self._batch_waits_for_approval(preflight):
            results = []
            for call, (result, _decision) in zip(calls, preflight):
                if result is not None:
                    results.append(result)
                    continue
                results.append(ToolResult(
                    call.id, call.name, "Not started; another call in this batch needs approval",
                    "blocked", "batch paused pending approval",
                ))
            self._sibling_cancel = None
            self._auth_cache = {}
            return results

        self._batch_cancel = threading.Event()
        results: list[ToolResult | None] = [result for result, _decision in preflight]
        # A10：认领流式阶段输入已完整并提前起跑的并行安全只读工具结果。
        # 审批暂停的批次在上一分支已直接返回，不会走到这里；未命中或指纹不符
        # 的调用回退到常规执行路径。
        claim = getattr(self, "_claim_prestarted_tool", None)
        if claim is not None:
            for index, call in enumerate(calls):
                if not self._can_prestart(self.tool_specs.get(call.name)):
                    # 终稿可能与流阶段不同，正式批执行前先清理未认领的预启动槽。
                    self._discard_prestarted_tools("prestart_barrier")
                    break
                if results[index] is not None:
                    continue
                claimed = claim(call)
                if claimed is not None:
                    results[index] = claimed
        offset = 0
        while offset < len(calls):
            if results[offset] is not None:
                offset += 1
                continue
            spec = self.tool_specs.get(calls[offset].name)
            if self._can_parallelize(spec):
                end = offset + 1
                while end < len(calls):
                    if results[end] is not None:
                        break
                    next_spec = self.tool_specs.get(calls[end].name)
                    if not self._can_parallelize(next_spec):
                        break
                    end += 1
                decisions = [preflight[index][1] for index in range(offset, end)]
                results[offset:end] = self._execute_batch(calls[offset:end], decisions)
                offset = end
            else:
                results[offset] = self._timed_execute_one(
                    calls[offset], preflight[offset][1])
                offset += 1
        finished = [result for result in results if result is not None]
        self._sibling_cancel = None
        self._batch_cancel = None
        self._auth_cache = {}
        return finished
