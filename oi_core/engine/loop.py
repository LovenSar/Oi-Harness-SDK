"""The model and tool turn loop."""
from __future__ import annotations

from copy import deepcopy
import json
import os
import time
from typing import Any, Mapping, Sequence
from ..budget import (
    budget_warn_level,
    payload_utf8_bytes,
    record_provider_tokens,
)
from ..context import (
    CompactionError,
    MICRO_COMPACT_CLEARED,
    provider_input_tokens,
)
from ..contracts import (
    ModelRequestContext,
    ModelResponse,
    ProtocolError,
    RunResult,
    RunStatus,
    LifecycleState,
    ToolCall,
    ToolHookDecision,
    ToolResult,
)
from ..deadlines import schedule_deadline_cancellation
from ..errors import ModelErrorKind, ModelRequestError
from .hooks import (
    LifecycleHookContext,
    SessionStartHookContext,
    UserPromptHookContext,
)
from ..observability.probes import message_shape, safe_metrics
from .adapters import _estimate_request_tokens
from .control import ControlEvent, ControlState, ControlDecision, NextAction, decide_next
from .intent import ResponseIntent, classify_response

MODEL_TEXT_PREVIEW = 4000
MODEL_REASONING_PREVIEW = 4000


def _emit_budget_warn(runtime) -> None:
    """D6 成本预算分级预警：档位跃迁才发，只读计算不改记账。"""
    budget = runtime.request_budget
    try:
        thresholds = tuple(int(v) for v in os.environ.get(
            "CHAMPION_BUDGET_WARN_THRESHOLDS", "50,80,95").split(","))
    except ValueError:
        thresholds = (50, 80, 95)
    percent = budget.usage_ratio * 100
    level = budget_warn_level(percent, thresholds)
    prev = getattr(runtime, "_budget_warn_tier", "none")
    if level == prev:
        return
    runtime._budget_warn_tier = level
    if level == "none":
        return
    runtime._emit("budget_warn", level=level, occupancy=round(percent, 1),
                  remaining=budget.tokens_remaining,
                  dimension="model_tokens" if budget.max_tokens is not None
                  else "request_attempts",
                  hint={"warn": "suggest_compact",
                        "limit": "defer_nonessential_tools"}.get(level, ""))


def _runtime_monotonic(runtime) -> float:
    clock = getattr(runtime, "_clock", None)
    if callable(clock):
        try:
            return float(clock())
        except Exception:
            pass
    return time.monotonic()


def _micro_over_threshold(runtime, messages) -> bool:
    """轻量压缩是否已达体量阈值。

    职责：给了窗口比例时用已校准的 token 估算比对，否则退回字符阈值。
    契约：任何估算异常都退化到字符判断，不得阻断主循环。
    易误解点：token 阈值是进程级校准出来的，估算偏小时会晚触发，不会早触发。
    """
    min_tokens = getattr(runtime, "_micro_compact_min_tokens", None)
    if min_tokens is not None:
        try:
            estimate = _estimate_request_tokens(runtime.model, messages, 0)
            return estimate >= min_tokens
        except Exception:
            pass  # 估算失败退化为字符口径，保持旧行为
    return (message_shape(messages)["message_chars"]
            >= getattr(runtime, "_micro_compact_min_chars", 200_000))


def _micro_idle_expired(runtime) -> bool:
    """B7：距上次助手消息超过注入的空闲阈值（提示缓存过期）才触发；首轮/时钟异常不触发。"""
    last = getattr(runtime, "_last_assistant_at", None)
    if last is None:
        return False
    clock = getattr(runtime, "_clock", None)
    if callable(clock):
        try:
            now = float(clock())
        except Exception:
            return False  # 时钟不可用退化为仅体量触发
    else:
        now = time.monotonic()
    try:
        return (now - last) >= getattr(runtime, "_micro_compact_idle_secs", 300)
    except Exception:
        return False
# 每多少轮落一次轮间 checkpoint。
CHECKPOINT_TURN_INTERVAL = 10
_OUTPUT_CONTINUATION_PROMPT = (
    "上一段输出在断点处被截断。请从断点继续，不要重复已输出内容。"
)
TOOL_ARGUMENT_PREVIEW = 1200
TOOL_OUTPUT_PREVIEW = 2000
ANSWER_PREVIEW = 8000


def _preview_arguments(arguments: Mapping[str, Any]) -> str:
    try:
        text = json.dumps(dict(arguments), ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(arguments)
    return text if len(text) <= TOOL_ARGUMENT_PREVIEW else (
        text[:TOOL_ARGUMENT_PREVIEW] + "…")


def _latest_user_text(messages: Sequence[Mapping[str, Any]]) -> str:
    for message in reversed(list(messages)):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
    return ""


def _preview(value: Any, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _stop_hook_feedback(decision: ToolHookDecision) -> str:
    return (decision.stop_reason or decision.reason).strip()


def _stop_hook_blocks(decision: ToolHookDecision | None) -> bool:
    if not isinstance(decision, ToolHookDecision):
        return False
    if decision.force_continue or decision.allow:
        return False
    return bool(_stop_hook_feedback(decision))


def _raised_output_limit(model: Any, *, current: int | None,
                         context_output_limit: int | None,
                         tokens_remaining: int | None,
                         has_token_budget: bool) -> int | None:
    """Double the output cap once when the adapter can accept a higher limit."""
    if context_output_limit is not None:
        return None
    if not callable(getattr(model, "complete_with_context", None)):
        return None
    model_limit = getattr(model, "output_token_limit", None)
    if type(model_limit) is not int or model_limit < 1:
        return None
    base = current if type(current) is int and current > 0 else model_limit
    raised = base * 2
    if raised <= base:
        return None
    if has_token_budget:
        if type(tokens_remaining) is not int or tokens_remaining <= base:
            return None
        raised = min(raised, tokens_remaining)
        if raised <= base:
            return None
    return raised


class RunLoopMixin:
    def _observe_hook(self, event: str, context) -> None:
        """运行观察类钩子链。异常只记事件，不改变运行结果。"""
        try:
            self.hooks.call(event, context)
        except Exception as exc:
            self._emit(
                "runtime_error", category="hook",
                error=f"{type(exc).__name__}: {exc}"[:1000])

    def _persistence_override(self, status: RunStatus,
                              error: str) -> tuple[RunStatus, str]:
        """journal 已错时用持久化失败覆盖终态；否则原样返回。

        职责：把所有收口点的状态覆盖逻辑集中到一处；不写 journal、不发事件。
        前置：调用方刚执行过可能写 journal 的操作，或处于 break 出口。
        易误解点：它只覆盖状态，不改变控制流；break/continue 仍由调用方决定。
        """
        if self._journal_error:
            return self._persistence_failure()
        return status, error

    def _decide(self, event: ControlEvent, **facts: Any) -> ControlDecision:
        """采集事实交 control 纯决策表；不发事件、不改状态。输入事件+分支事实，输出 ControlDecision；
        前置 journal/deadline/cancel/budget 已可读；reason 仅兜底，异常串与记录文案由 loop 逐字保留。"""
        state = ControlState(journal_error=self._journal_error,
            deadline_reached=self._stop_status() is RunStatus.DEADLINE_EXCEEDED,
            cancelled=self.cancel_event.is_set(), budget_exhausted=self.request_budget.exhausted,
            budget_reason=self.request_budget.exhausted_reason or "", **facts)
        return decide_next(event, state)

    def run(self) -> RunResult:
        timer = (schedule_deadline_cancellation(self.cancel_event, self.deadline)
                 if self.deadline is not None else None)
        try:
            return self._run()
        except Exception as exc:
            # 最后一道防线：循环内的分类处理覆盖模型/工具/钩子异常，但注入实现
            # 抛错或内核自身协议错误仍可能穿透。run() 的契约是返回 RunResult，
            # 不能把异常直接甩给调用方。
            return self._crash_result(exc)
        finally:
            if timer is not None:
                timer.cancel()

    def _crash_result(self, exc: BaseException) -> RunResult:
        """把逃出循环的未预期异常收敛成 RUNTIME_ERROR 结果。

        职责：记录事件、尝试关闭生命周期、返回 RunResult；自身不再抛异常。
        前置：可能发生在 journal 已开始或未开始的任意时刻，每一步都各自兜底。
        易误解点：这是兜底而非分类处理，不写 journal 终态；崩溃恢复由
        storage/recovery.py 的 running → unknown 流程负责。
        """
        error = f"unhandled runtime failure: {type(exc).__name__}: {exc}"[:1000]
        try:
            self._emit("runtime_error", category="unhandled", error=error)
        except Exception:
            pass
        try:
            self._close_lifecycle(RunStatus.RUNTIME_ERROR)
        except Exception:
            pass
        return RunResult(
            RunStatus.RUNTIME_ERROR, self.messages,
            getattr(self, "_turns_seen", 0), (), (), error,
            run_id=self.run_id, error_kind="unhandled", retryable=False)

    def _run(self) -> RunResult:
        calls_seen: list[ToolCall] = []
        results_seen: list[ToolResult] = []
        turns = 0
        status = RunStatus.COMPLETED
        error = ""
        needs_followup = False
        invocation_ids: set[str] = set()
        journal_started = False
        error_kind = ""
        retryable: bool | None = None
        request_attempts = 0
        input_tokens = 0
        output_tokens = 0
        input_usage_complete = True
        output_usage_complete = True
        cache_read_tokens = 0
        cache_read_reports = 0
        cache_read_complete = True
        run_started_at = time.monotonic()
        model_started_at = 0.0
        model_seconds = 0.0
        model_calls = 0
        compaction_count = 0
        ttft_samples: list[float] = []
        output_escalated = False
        continuation_count = 0
        pending_output_limit: int | None = None
        # 失败/截断类 continue 的终态兜底：若下一轮没开始（轮次用尽），
        # 用它替代初值 COMPLETED，避免把失败谎报为正常完成。
        pending_terminal: tuple[RunStatus, str, str] | None = None

        def _unfinished_ids() -> list[str]:
            """未完成调用 id：本轮已见调用减去已有结果的调用（只传 id，A2）。"""
            done = {result.call_id for result in results_seen}
            return [call.id for call in calls_seen if call.id not in done]

        def finish_model_call(response: ModelResponse | None = None) -> float:
            nonlocal model_seconds, model_calls
            duration = max(0.0, time.monotonic() - model_started_at)
            model_seconds += duration
            model_calls += 1
            if response is not None and isinstance(response.metrics, Mapping):
                value = response.metrics.get("ttft_seconds")
                if type(value) in (int, float) and value >= 0:
                    ttft_samples.append(float(value))
            return duration

        def record_usage(attempts: int, input_count: int | None,
                         output_count: int | None) -> None:
            nonlocal request_attempts, input_tokens, output_tokens
            nonlocal input_usage_complete, output_usage_complete
            request_attempts += attempts
            if input_count is None:
                input_usage_complete = False
            elif input_usage_complete:
                input_tokens += input_count
            if output_count is None:
                output_usage_complete = False
            elif output_usage_complete:
                output_tokens += output_count

        def record_cache_usage(response: ModelResponse) -> None:
            nonlocal cache_read_tokens, cache_read_reports, cache_read_complete
            metrics = response.metrics if isinstance(response.metrics, Mapping) else {}
            value = metrics.get("cache_read_tokens")
            if type(value) is int and value >= 0:
                cache_read_tokens += value
                cache_read_reports += 1
            else:
                cache_read_complete = False

        def settle_model_tokens(input_count: int | None, output_count: int | None) -> None:
            if self.request_budget.max_tokens is not None:
                self.request_budget.settle_request(input_count, output_count)

        if self.journal is not None:
            try:
                if self.start_input_id is None:
                    self.journal.begin_run(self.session_id, self.run_id, self.start_messages,
                                           task_id=self.task_id)
                else:
                    self.journal.begin_run(self.session_id, self.run_id, self.start_messages,
                                           input_id=self.start_input_id,
                                           task_id=self.task_id)
                journal_started = True
            except Exception as exc:
                error = f"runtime journal failed: {type(exc).__name__}: {exc}"[:1000]
                self._close_lifecycle(RunStatus.PERSISTENCE_ERROR)
                return RunResult(RunStatus.PERSISTENCE_ERROR, self.messages, turns,
                                 tuple(calls_seen), tuple(results_seen), error,
                                 run_id=self.run_id,
                                 max_request_attempts=self.request_budget.max_attempts,
                                 max_model_tokens=self.request_budget.max_tokens,
                                 accounted_model_tokens=(self.request_budget.tokens_used
                                                         if self.request_budget.max_tokens is not None
                                                         else None))

        self._observe_hook("on_session_start", SessionStartHookContext(
            session_id=self.session_id, run_id=self.run_id, source="startup",
            workspace=self.workspace if isinstance(self.workspace, str) else "",
            turns=0,
        ))
        user_text = _latest_user_text(self.messages)
        if user_text:
            self._observe_hook("on_user_submit", UserPromptHookContext(
                session_id=self.session_id,
                run_id=self.run_id,
                text=user_text,
                messages=tuple(deepcopy(dict(item)) for item in self.messages
                               if isinstance(item, Mapping)),
            ))

        while self.max_turns == 0 or turns < self.max_turns:
            if self.lifecycle.state in {LifecycleState.QUEUED, LifecycleState.PAUSED,
                                        LifecycleState.NEEDS_RECONCILIATION}:
                self.lifecycle.transition(LifecycleState.PREPARING)
            if self.lifecycle.state == LifecycleState.PREPARING:
                self.lifecycle.transition(LifecycleState.MODEL_PENDING)
            elif self.lifecycle.state == LifecycleState.RESULTS_COMMITTED:
                self.lifecycle.transition(LifecycleState.MODEL_PENDING)
            status = self._stop_status() or RunStatus.COMPLETED
            if status != RunStatus.COMPLETED:
                break
            if self.request_budget.exhausted:
                status = RunStatus.BUDGET_EXCEEDED
                reason = self.request_budget.exhausted_reason
                budget_name = ("model token" if reason == "model_tokens"
                               else "model request attempt")
                error = f"{budget_name} budget exhausted"
                limit = (self.request_budget.max_tokens if reason == "model_tokens"
                         else self.request_budget.max_attempts)
                used = (self.request_budget.tokens_used if reason == "model_tokens"
                        else self.request_budget.attempts_used)
                self._emit("budget_exceeded", budget=reason, limit=limit, used=used)
                status, error = self._persistence_override(status, error)
                break
            try:
                self.hooks.call("before_model", self.messages)
            except Exception as exc:
                status, error = RunStatus.RUNTIME_ERROR, f"before-model hook failed: {exc}"[:1000]
                self._emit("runtime_error", category="hook", error=error)
                status, error = self._persistence_override(status, error)
                break
            status = self._stop_status() or RunStatus.COMPLETED
            if status != RunStatus.COMPLETED:
                break
            original_shape = message_shape(self.messages)
            request_messages = deepcopy(self.messages)
            # 轻量压缩按体量触发：历史小于阈值时保留全部工具结果（防失忆、
            # 保前缀缓存），超过阈值才清空旧工具结果内容。
            micro_compacted = False
            micro_meta: dict[str, Any] | None = None
            if (_micro_over_threshold(self, request_messages)
                    or _micro_idle_expired(self)):
                micro_kwargs: dict[str, Any] = {
                    "keep_recent": self._micro_compact_keep_recent}
                # 前置条件：该属性由 runtime 注入（runtime.py:289，布尔）。
                # 显式访问：属性改名/缺失直接 AttributeError，不再静默兜底
                # 为 False，避免新旋钮永不被透传、功能静默失效。
                if self._micro_compact_is_default:
                    micro_kwargs["estimate_tokens"] = (
                        lambda candidate: _estimate_request_tokens(
                            self.model, candidate, 0))
                    # 职责：仅内置 micro_compact_messages 接受这两个新旋钮。
                    # 契约：tool_allowlist 为 None 表示不按工具名过滤，此时不塞
                    # 该键以保持旧调用签名（None 是合法取值，不是兜底）；
                    # min_saved_tokens 由 runtime 注入，非负整数，默认 256。
                    # 前置条件：上面 _micro_compact_is_default 已判为真；两个
                    # 属性由 runtime 注入（runtime.py:324、325-327），一定存在。
                    # 易误解点：注入自定义 micro_compact 时不传这两个键，避免
                    # 破坏其签名兼容；净省不足整批回滚由内置实现消费估算器与
                    # min_saved_tokens 完成，本层只负责透传。
                    # 显式访问：属性改名/缺失直接 AttributeError，不再静默退化
                    # 成模块默认值；None 仅对 tool_allowlist 保留不塞键语义。
                    tool_allowlist = self._micro_compact_tool_allowlist
                    if tool_allowlist is not None:
                        micro_kwargs["tool_allowlist"] = tool_allowlist
                    micro_kwargs["min_saved_tokens"] = (
                        self._micro_compact_min_saved_tokens)
                micro_result = self._micro_compact(request_messages, **micro_kwargs)
                request_messages = micro_result[0]
                micro_compacted = bool(micro_result[1])
                if len(micro_result) > 2:
                    micro_meta = micro_result[2]
            context_output_limit = None
            compacted = micro_compacted
            context_event_payload = None
            self._turn_id = self._uuid_factory()
            if self.context_window_tokens is not None:
                prepared = self._prepare_context_window(request_messages, micro_compacted)
                if prepared.get("stopped_status") is not None:
                    status = prepared["stopped_status"]
                    error = prepared["error"]
                    error_kind = prepared.get("error_kind", error_kind)
                    if "retryable" in prepared:
                        retryable = prepared["retryable"]
                    if error_kind == "context_window":
                        self._emit("context_window_exceeded",
                                   limit=self.context_window_tokens,
                                   estimated_request_tokens=prepared.get("estimate"),
                                   grade=prepared.get("window_grade"))
                    status, error = self._persistence_override(status, error)
                    break
                request_messages = prepared["messages"]
                compacted = prepared["compacted"]
                # 压缩结果必须回写会话历史。只改本次请求副本的话，下一轮又从
                # 原始历史重建，越线后还会被 rapid-refill 护栏抑制 auto，
                # 表现为「压过一次就再也压不动」并直接撞端点上下文上限。
                if compacted:
                    # Notes and world-state views belong to the current request only.
                    self.messages = [dict(item) for item in prepared["history_messages"]]
                context_output_limit = prepared["output_limit"]
                context_event_payload = prepared["event"]
            request_shape = message_shape(request_messages)
            try:
                request_estimate = _estimate_request_tokens(
                    self.model, request_messages, 0)
            except Exception:
                request_estimate = None
            try:
                output_limit_probe = getattr(self.model, "output_token_limit", None)
            except Exception:
                output_limit_probe = None
            cleared_results = sum(
                1 for message in request_messages
                if MICRO_COMPACT_CLEARED in str(message.get("content") or ""))
            turns += 1
            # 崩溃兜底路径读不到局部变量，用实例属性留一份进度。
            self._turns_seen = turns
            # 触发点①：每 10 轮落一次 checkpoint；失败由辅助方法留痕，不中断 run。
            if turns % CHECKPOINT_TURN_INTERVAL == 0:
                self._save_checkpoint("turn_interval", turns,
                                      unfinished_calls=_unfinished_ids())
            self._emit(
                "model_started", turn=turns,
                message_count=request_shape["message_count"],
                message_chars=request_shape["message_chars"],
                role_counts=request_shape["role_counts"],
                tool_result_count=request_shape["tool_result_count"],
                system_sha256=request_shape["system_sha256"],
                estimated_request_tokens=request_estimate,
                context_window_tokens=self.context_window_tokens,
                output_token_limit=(output_limit_probe
                                    if type(output_limit_probe) is int else None),
                micro_compacted=micro_compacted,
                compacted=compacted)
            if micro_compacted or context_event_payload is not None or micro_meta is not None:
                compaction_payload = dict(context_event_payload or {})
                compaction_payload.setdefault(
                    "trigger", "auto" if context_event_payload is not None
                    else "micro")
                # 上面的默认只覆盖「有 event 就 auto」的历史口径；真实层级由
                # context_prep 写进 event.trigger，micro 不会再被洗成 auto。
                compaction_payload.setdefault(
                    "micro_compacted", micro_compacted)
                compaction_payload.setdefault(
                    "original_message_count", original_shape["message_count"])
                compaction_payload.setdefault(
                    "compacted_message_count", request_shape["message_count"])
                compaction_payload.setdefault(
                    "original_chars", original_shape["message_chars"])
                compaction_payload.setdefault(
                    "compacted_chars", request_shape["message_chars"])
                compaction_payload.setdefault(
                    "cleared_tool_results", cleared_results)
                compaction_payload.setdefault(
                    "context_window_tokens", self.context_window_tokens)
                if isinstance(micro_meta, Mapping):
                    compaction_payload.setdefault(
                        "micro_net_saved_tokens", micro_meta.get("net_saved_tokens"))
                    compaction_payload.setdefault(
                        "micro_net_saved_chars", micro_meta.get("net_saved_chars"))
                    compaction_payload.setdefault(
                        "micro_saved_threshold_tokens",
                        micro_meta.get("threshold_tokens"))
                    compaction_payload.setdefault(
                        "micro_rolled_back", bool(micro_meta.get("rolled_back")))
                self._emit("context_compacted", **compaction_payload)
                compaction_count += 1
                # C2：把带折叠区间的压缩摘要落盘为 summary 消息；失败不中断 run。
                self._persist_summary_message(request_messages, context_event_payload)
            if self._journal_error: break
            token_reservation = 0
            request_output_tokens = context_output_limit
            if self.request_budget.max_tokens is not None:
                try:
                    input_reservation = _estimate_request_tokens(
                        self.model, request_messages, 0)
                    if type(input_reservation) is not int or input_reservation < 0:
                        raise ProtocolError(
                            "model token estimator must return a non-negative input estimate")
                    remaining = self.request_budget.tokens_remaining
                    if remaining is None:
                        raise ProtocolError("token budget has no remaining-token count")
                    if remaining <= input_reservation:
                        status = RunStatus.BUDGET_EXCEEDED
                        error = "model token budget cannot cover the request input and one output token"
                        self._emit("budget_exceeded", budget="model_tokens",
                                   limit=self.request_budget.max_tokens,
                                   used=self.request_budget.tokens_used)
                        status, error = self._persistence_override(status, error)
                        break
                    output_limit = getattr(self.model, "output_token_limit", None)
                    if type(output_limit) is not int or output_limit < 1:
                        raise ProtocolError(
                            "model adapter must expose a positive output token limit")
                    request_output_tokens = min(output_limit, remaining - input_reservation)
                    if context_output_limit is not None:
                        request_output_tokens = min(request_output_tokens, context_output_limit)
                    if pending_output_limit is not None:
                        raised_limit = pending_output_limit
                        pending_output_limit = None
                        headroom = remaining - input_reservation
                        if headroom > request_output_tokens:
                            request_output_tokens = min(raised_limit, headroom)
                    token_reservation = _estimate_request_tokens(
                        self.model, request_messages, request_output_tokens)
                    if (type(token_reservation) is not int
                            or token_reservation < input_reservation):
                        raise ProtocolError(
                            "model token estimator must return a valid request reservation")
                    self.request_budget.begin_request()
                except Exception as exc:
                    status = RunStatus.MODEL_ERROR
                    error = f"model request token estimate failed: {type(exc).__name__}: {exc}"[:1000]
                    error_kind = "token_estimation"
                    self._emit("runtime_error", category="budget", error=error)
                    status, error = self._persistence_override(status, error)
                    break
            elif pending_output_limit is not None:
                request_output_tokens = pending_output_limit
                pending_output_limit = None
            attempts_before = self.request_budget.attempts_used
            model_started_at = time.monotonic()
            contextual_complete = getattr(self.model, "complete_with_context", None)
            uses_request_context = (callable(contextual_complete)
                                    and (self.request_budget.max_attempts is not None
                                         or self.request_budget.max_tokens is not None
                                         or self.context_window_tokens is not None
                                         or self.deadline is not None))
            tracks_request_budget = (uses_request_context
                                    and (self.request_budget.max_attempts is not None
                                         or self.request_budget.max_tokens is not None))
            try:
                if uses_request_context:
                    reserve_attempt = (lambda: self.request_budget.reserve_attempt(token_reservation)
                                       if tracks_request_budget else None)
                    response = contextual_complete(
                        request_messages,
                        ModelRequestContext(self.cancel_event, reserve_attempt if tracks_request_budget else None,
                            self.deadline, request_output_tokens,
                            capabilities=getattr(self, "_model_capabilities", None)),
                    )
                else:
                    if not self.request_budget.reserve_attempt():
                        status = RunStatus.BUDGET_EXCEEDED
                        error = "model request attempt budget exhausted"
                        self._emit("budget_exceeded", budget="request_attempts",
                                   limit=self.request_budget.max_attempts,
                                   used=self.request_budget.attempts_used)
                        status, error = self._persistence_override(status, error)
                        break
                    complete_with_cancel = getattr(self.model, "complete_with_cancel", None)
                    response = (complete_with_cancel(request_messages, self.cancel_event)
                                if callable(complete_with_cancel) else
                                self.model.complete(request_messages))
                if not isinstance(response, ModelResponse):
                    raise ProtocolError("model adapter must return ModelResponse")
            except ProtocolError as exc:
                settle_model_tokens(None, None)
                elapsed = finish_model_call()
                attempts = (self.request_budget.attempts_used - attempts_before
                            if tracks_request_budget else 1)
                record_usage(attempts, None, None)
                decision = self._decide(ControlEvent.MODEL_PROTOCOL_ERROR)
                status, error = decision.status or RunStatus.PROTOCOL_ERROR, str(exc)
                error_kind = "protocol"
                retryable = False
                self._emit("runtime_error", category="protocol", error=error,
                           duration_seconds=round(elapsed, 3))
                status, error = self._persistence_override(status, error)
                break
            except ModelRequestError as exc:
                if exc.kind == ModelErrorKind.CONTEXT_LIMIT:
                    settle_model_tokens(exc.input_tokens, exc.output_tokens)
                    finish_model_call()
                    failure = self._compaction_failure(exc)
                    decision = self._decide(
                        ControlEvent.MODEL_CONTEXT_LIMIT,
                        compaction_circuit_open=failure["stopped_status"] == RunStatus.BUDGET_EXCEEDED,
                        targeted_recovery_used=self._overflow_recovery.targeted_recoveries > 0)
                    if decision.action is NextAction.COMPACT_RETRY:
                        try:
                            self._overflow_recovery.begin_targeted_recovery()
                        except CompactionError:
                            pass
                        else:
                            pending_terminal = (
                                RunStatus.MODEL_ERROR,
                                "context compaction could not complete within the turn budget",
                                "context_window",
                            )
                            continue
                    status = failure["stopped_status"]
                    error = failure["error"]
                    error_kind = failure["error_kind"]
                    retryable = failure["retryable"]
                    status, error = self._persistence_override(status, error)
                    break
                settle_model_tokens(exc.input_tokens, exc.output_tokens)
                elapsed = finish_model_call()
                attempts = (self.request_budget.attempts_used - attempts_before
                            if tracks_request_budget else exc.request_attempts)
                if not (attempts == 0 and exc.kind in {
                        ModelErrorKind.BUDGET_EXCEEDED, ModelErrorKind.INVALID_REQUEST
                } and exc.input_tokens is None and exc.output_tokens is None):
                    record_usage(attempts, exc.input_tokens, exc.output_tokens)
                stopped = self._stop_status()
                error = str(exc)[:1000]
                error_kind = exc.kind.value
                retryable = exc.retryable
                is_connection = exc.kind in (ModelErrorKind.TIMEOUT, ModelErrorKind.CONNECTION)
                # D5：连续连接/超时失败计数；是否切 fallback、是否重试由 control 决策表给出。
                self._runtime_conn_streak = self._runtime_conn_streak + 1 if is_connection else 0
                retry_permitted = (self._fallback_model is not None
                                   and not getattr(self, "_fallback_used", False))
                decision = self._decide(
                    ControlEvent.MODEL_CONNECTION_FAILURE if is_connection else ControlEvent.MODEL_OTHER_ERROR,
                    connection_streak=self._runtime_conn_streak,
                    fallback_threshold=self._fallback_threshold,
                    fallback_available=self._fallback_model is not None,
                    retry_permitted=retry_permitted,
                    model_budget_exhausted=(exc.kind == ModelErrorKind.BUDGET_EXCEEDED))
                if decision.action is NextAction.SWITCH_FALLBACK:
                    pending_terminal = (RunStatus.MODEL_ERROR, error, error_kind)
                    self.model, self._runtime_conn_streak = self._fallback_model, 0
                    self._fallback_used = True
                    self._emit("model_fallback", reason="connection_failures",
                               threshold=self._fallback_threshold, error_kind=error_kind)
                    continue
                if decision.action is NextAction.RETRY:
                    pending_terminal = (RunStatus.MODEL_ERROR, error, error_kind)
                    continue
                # 终态归类由 control 决策表给出；loop 只传事实，不再按错误 kind
                # 覆盖 status。事件 kind 选择仍按最终 status，保持既有文案。
                status = stopped or decision.status or RunStatus.MODEL_ERROR
                if stopped is not None:
                    self._emit("run_stopped", reason=status.value, phase="model",
                               error_kind=error_kind, error=error,
                               duration_seconds=round(elapsed, 3))
                else:
                    budget_reason = self.request_budget.exhausted_reason or "model_requests"
                    budget_limit = (self.request_budget.max_tokens
                                    if budget_reason == "model_tokens"
                                    else self.request_budget.max_attempts)
                    budget_used = (self.request_budget.tokens_used
                                   if budget_reason == "model_tokens"
                                   else self.request_budget.attempts_used)
                    self._emit("budget_exceeded" if status == RunStatus.BUDGET_EXCEEDED
                               else "runtime_error", category="model", error_kind=error_kind,
                               retryable=retryable, status_code=exc.status_code, error=error,
                               request_attempts=attempts, input_tokens=exc.input_tokens,
                               output_tokens=exc.output_tokens,
                               duration_seconds=round(elapsed, 3),
                               budget=budget_reason, limit=budget_limit, used=budget_used)
                status, error = self._persistence_override(status, error)
                break
            except Exception as exc:
                settle_model_tokens(None, None)
                elapsed = finish_model_call()
                attempts = (self.request_budget.attempts_used - attempts_before
                            if tracks_request_budget else 1)
                record_usage(attempts, None, None)
                stopped = self._stop_status()
                if stopped is not None:
                    status = stopped
                    error = f"model request stopped before returning: {type(exc).__name__}: {exc}"[:1000]
                    self._emit("run_stopped", reason=status.value, phase="model",
                               duration_seconds=round(elapsed, 3))
                else:
                    decision = self._decide(ControlEvent.MODEL_OTHER_ERROR)
                    status, error = decision.status or RunStatus.MODEL_ERROR, f"{type(exc).__name__}: {exc}"[:1000]
                    error_kind = "unknown"
                    retryable = False
                    self._emit("runtime_error", category="model", error=error,
                               duration_seconds=round(elapsed, 3))
                status, error = self._persistence_override(status, error)
                break

            # 模型已成功返回完整响应：此前的重试残留不再代表终态。
            # 错误字段必须一并清除，否则 COMPLETED 会带着上一轮的失败文本。
            pending_terminal = None
            error = ""
            error_kind = ""
            retryable = None
            self.lifecycle.transition(LifecycleState.MODEL_STREAMING)
            self.lifecycle.transition(LifecycleState.RESPONSE_COMMITTED)
            model_elapsed = finish_model_call(response)
            settle_model_tokens(response.input_tokens, response.output_tokens)
            attempts = (self.request_budget.attempts_used - attempts_before
                        if tracks_request_budget else response.request_attempts)
            record_usage(attempts, response.input_tokens, response.output_tokens)
            record_cache_usage(response)
            # C1：留存本轮 provider 真实输入用量，供下一轮压缩触发尺子优先采用。
            self._last_provider_input_tokens = provider_input_tokens(response)
            # 尺子校准：把本轮实际请求字节与真实输入用量配对，供后续估算复用。
            if self._last_provider_input_tokens is not None:
                record_provider_tokens(
                    payload_utf8_bytes(request_messages),
                    self._last_provider_input_tokens)
            _emit_budget_warn(self)
            self._last_assistant_at = _runtime_monotonic(self)
            self._runtime_conn_streak = 0
            calls = response.tool_calls
            duplicate = invocation_ids.intersection(call.id for call in calls)
            # 单一事实来源：响应语义由 intent 模块判定，循环只负责分支后果。
            intent = classify_response(
                response, duplicate_call_ids=frozenset(duplicate))
            if intent.kind is ResponseIntent.PROTOCOL_DUPLICATE_CALL:
                decision = self._decide(ControlEvent.MODEL_PROTOCOL_ERROR)
                status, error = decision.status or RunStatus.PROTOCOL_ERROR, intent.reason
                self._emit("runtime_error", category="protocol", error=error)
                results_seen.extend(
                    ToolResult(call.id, call.name,
                               "Error: tool call id was reused in this run",
                               "rejected", error)
                    for call in calls if call.id in duplicate
                )
                status, error = self._persistence_override(status, error)
                break
            if intent.kind is ResponseIntent.PROTOCOL_MISSING_HISTORY:
                decision = self._decide(ControlEvent.MODEL_PROTOCOL_ERROR)
                status, error = decision.status or RunStatus.PROTOCOL_ERROR, intent.reason
                self._emit("runtime_error", category="protocol", error=error)
                status, error = self._persistence_override(status, error)
                break
            if intent.kind is ResponseIntent.INCOMPLETE and calls:
                status, error = RunStatus.INCOMPLETE, intent.reason
                self._emit("runtime_error", category="incomplete", error=error)
                status, error = self._persistence_override(status, error)
                break
            truncated = intent.truncated
            if truncated and not output_escalated:
                raised = _raised_output_limit(
                    self.model,
                    current=request_output_tokens if type(request_output_tokens) is int else None,
                    context_output_limit=context_output_limit,
                    tokens_remaining=self.request_budget.tokens_remaining,
                    has_token_budget=self.request_budget.max_tokens is not None,
                )
                if raised is not None:
                    output_escalated = True
                    pending_output_limit = raised
                    pending_terminal = (
                        RunStatus.INCOMPLETE,
                        "output was truncated at the turn limit",
                        "output_truncated",
                    )
                    self._emit("output_truncated", stage="escalate",
                               finish_reason=response.finish_reason,
                               output_limit=raised)
                    self.lifecycle.transition(LifecycleState.PAUSED)
                    continue
            will_continue = truncated and continuation_count < self._max_output_continuations
            if self.journal is not None:
                try:
                    self.journal.commit_model_response(self.session_id, self.run_id,
                                                       self._turn_id, response)
                except Exception as exc:
                    self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                    status, error = self._persistence_override(status, error)
                    break
            self._append(response.history_items)
            try:
                self.hooks.call("on_response", response)
            except Exception as exc:
                status, error = RunStatus.RUNTIME_ERROR, f"response hook failed: {exc}"[:1000]
                self._emit("runtime_error", category="hook", error=error)
                status, error = self._persistence_override(status, error)
                break
            self._emit("model_completed", turn=turns, tool_calls=len(calls),
                       request_attempts=attempts,
                       input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                       blocked=response.blocked,
                       total_request_attempts=request_attempts,
                       duration_seconds=round(model_elapsed, 3),
                       ttft_seconds=(response.metrics.get("ttft_seconds")
                                     if isinstance(response.metrics, Mapping) else None),
                       finish_reason=response.finish_reason,
                       incomplete=response.incomplete,
                       tool_names=[call.name for call in calls],
                       text=_preview(response.text, MODEL_TEXT_PREVIEW),
                       reasoning=_preview(response.reasoning, MODEL_REASONING_PREVIEW),
                       metrics=safe_metrics(response.metrics))
            if self._journal_error: break
            if will_continue:
                continuation_count += 1
                pending_terminal = (
                    RunStatus.INCOMPLETE,
                    "output was truncated at the turn limit",
                    "output_truncated",
                )
                self._append(({"role": "user", "content": _OUTPUT_CONTINUATION_PROMPT},))
                self._emit("output_truncated", stage="continuation",
                           finish_reason=response.finish_reason,
                           continuation=continuation_count)
                self.lifecycle.transition(LifecycleState.PAUSED)
                continue
            if not calls:
                needs_followup = False
                action, status, error, error_kind = self._finish_text_turn(
                    intent, response, status, error, error_kind, turns)
                if action == "continue":
                    continue
                break

            action, status, error, error_kind, needs_followup = self._run_tool_batch(
                calls, calls_seen, results_seen, invocation_ids,
                status, error, error_kind, turns, _unfinished_ids)
            if action == "break":
                break

        # 循环因轮次用尽正常退出时，循环内没有收口点；这里补最后一次检查。
        status, error = self._persistence_override(status, error)
        if status == RunStatus.COMPLETED and pending_terminal is not None:
            # 循环因轮次用尽退出，且最后一次动作是重试/截断：以它为准，
            # 不得把未完成的工作报成 COMPLETED。
            status, error, error_kind = pending_terminal
        if status == RunStatus.COMPLETED:
            # A final text response on the last allowed turn is complete; a tool batch needs another model turn.
            decision = self._decide(
                ControlEvent.TURN_LIMIT,
                turn=turns, max_turns=self.max_turns, needs_followup=needs_followup)
            if decision.status is RunStatus.MAX_TURNS:
                status = RunStatus.MAX_TURNS
                error = decision.reason or "model turn limit reached after tools completed"
                self._emit("turn_limit", limit=self.max_turns)
                status, error = self._persistence_override(status, error)
        run_seconds = max(0.0, time.monotonic() - run_started_at)
        cache_read_value = (cache_read_tokens
                            if cache_read_complete and cache_read_reports
                            and input_usage_complete else None)
        cache_hit_rate = (round(cache_read_value / input_tokens, 4)
                          if cache_read_value is not None and input_tokens > 0
                          and cache_read_value <= input_tokens else None)
        self._turn_id = ""
        self._emit(
            "run_summary", status=status.value, stop_reason=error,
            error_kind=error_kind, retryable=retryable, turns=turns,
            tool_calls=len(calls_seen), request_attempts=request_attempts,
            input_tokens=input_tokens if input_usage_complete else None,
            output_tokens=output_tokens if output_usage_complete else None,
            cache_read_tokens=cache_read_value,
            cache_hit_rate=cache_hit_rate,
            usage_complete=input_usage_complete and output_usage_complete,
            duration_seconds=round(run_seconds, 3),
            model_seconds=round(model_seconds, 3),
            tool_seconds=round(self._tool_seconds, 3),
            model_calls=model_calls,
            compactions=compaction_count,
            ttft_seconds_avg=(round(sum(ttft_samples) / len(ttft_samples), 3)
                              if ttft_samples else None))
        if journal_started:
            # 批量缓冲在 finish_run 前落库；关键事件已在 _emit 直写，此处只刷非关键。
            self._flush_event_buffer()
            # 触发点④：finish_run 之前落最后一次 checkpoint，供下次启动按 E2 顺序恢复。
            self._save_checkpoint("before_finish", turns,
                                  unfinished_calls=_unfinished_ids())
            try:
                self.journal.finish_run(
                    self.session_id, self.run_id, status.value,
                    {"turns": turns, "tool_calls": len(calls_seen), "error": error,
                     "error_kind": error_kind, "retryable": retryable,
                     "request_attempts": request_attempts,
                     "max_request_attempts": self.request_budget.max_attempts,
                     "max_model_tokens": self.request_budget.max_tokens,
                     "accounted_model_tokens": (self.request_budget.tokens_used
                                                 if self.request_budget.max_tokens is not None
                                                 else None),
                     "input_tokens": input_tokens if input_usage_complete else None,
                     "output_tokens": output_tokens if output_usage_complete else None,
                     "cache_read_tokens": cache_read_value,
                     "cache_hit_rate": cache_hit_rate,
                     "usage_complete": input_usage_complete and output_usage_complete,
                     "duration_seconds": round(run_seconds, 3),
                     "model_seconds": round(model_seconds, 3),
                     "tool_seconds": round(self._tool_seconds, 3),
                     "model_calls": model_calls,
                     "compactions": compaction_count},
                )
            except Exception as exc:
                status = RunStatus.PERSISTENCE_ERROR
                error = f"runtime journal failed while finishing: {type(exc).__name__}: {exc}"[:1000]
        self._close_lifecycle(status)
        self._run_lifecycle_hooks(status, error, error_kind, turns)
        return RunResult(
            status, self.messages, turns, tuple(calls_seen), tuple(results_seen), error,
            run_id=self.run_id, error_kind=error_kind, retryable=retryable,
            request_attempts=request_attempts,
            max_request_attempts=self.request_budget.max_attempts,
            max_model_tokens=self.request_budget.max_tokens,
            accounted_model_tokens=(self.request_budget.tokens_used
                                    if self.request_budget.max_tokens is not None else None),
            input_tokens=input_tokens if input_usage_complete else None,
            output_tokens=output_tokens if output_usage_complete else None,
            usage_complete=input_usage_complete and output_usage_complete,
        )

    def _finish_text_turn(self, intent, response, status, error, error_kind,
                          turns: int) -> tuple[str, RunStatus, str, str]:
        """无工具调用响应的归因与收尾。

        职责：BLOCKED / INCOMPLETE / TEXT / EMPTY 四态判定、before_stop 询问与
        回注、after_response 观察钩子、journal 收口。
        返回：(action, status, error, error_kind)；action 为 "continue" 时调用方
        必须进入下一轮，"break" 时结束本次 run。
        易误解点：本方法不改 needs_followup，也不发 run_summary；那些由 _run 负责。
        """
        if intent.kind is ResponseIntent.BLOCKED:
            status, error = RunStatus.BLOCKED, intent.reason
            self._emit("model_blocked", text=response.text[:1000],
                       finish_reason=response.finish_reason)
        elif intent.kind is ResponseIntent.INCOMPLETE:
            status, error = RunStatus.INCOMPLETE, intent.reason
        elif intent.kind is ResponseIntent.TEXT:
            status = self._stop_status() or RunStatus.COMPLETED
            if status != RunStatus.COMPLETED:
                error = "run cancelled after the model response completed"
            else:
                decision = self._ask_stop_hook(status, error, error_kind, turns)
                if _stop_hook_blocks(decision):
                    feedback = _stop_hook_feedback(decision)
                    if self.max_turns == 0 or turns < self.max_turns:
                        self._append(({"role": "user", "content": feedback},))
                        self._emit("stop_hook_reinject", reason=feedback)
                        self.lifecycle.transition(LifecycleState.PAUSED)
                        return "continue", status, error, error_kind
                    status = RunStatus.STOP_HOOK_PREVENTED
                    error = feedback
                    error_kind = "stop_hook_prevented"
            if status == RunStatus.COMPLETED:
                self._emit("answer", text=_preview(response.text, ANSWER_PREVIEW))
        else:
            status = RunStatus.EMPTY
            self._emit("empty_response")
        status, error = self._persistence_override(status, error)
        try:
            self.hooks.call("after_response", self.messages)
        except Exception as exc:
            status, error = RunStatus.RUNTIME_ERROR, f"after-response hook failed: {exc}"[:1000]
            self._emit("runtime_error", category="hook", error=error)
            status, error = self._persistence_override(status, error)
        return "break", status, error, error_kind

    def _run_tool_batch(self, calls, calls_seen, results_seen,
                         invocation_ids, status, error, error_kind, turns,
                         unfinished_ids
                         ) -> tuple[str, RunStatus, str, str, bool]:
        """执行一批工具调用并收口，返回 (action, status, error, error_kind, needs_followup)。

        职责：生命周期推进、工具执行、journal 落账、结果格式化、checkpoint、
        after_results 钩子、对账/审批终态判定。
        返回：action 为 "continue" 时调用方进入下一轮，"break" 时结束本次 run。
        易误解点：本方法会原地扩展 calls_seen/results_seen/invocation_ids；
        unfinished_ids 是 _run 的局部闭包，必须在调用时传入。
        """
        # 提前返回路径也要能带上该标志；只有完整执行完工具批才置 True。
        needs_followup = False
        self.lifecycle.transition(LifecycleState.TOOLS_PENDING)
        self.lifecycle.transition(LifecycleState.TOOLS_RUNNING)
        calls_seen.extend(calls)
        invocation_ids.update(call.id for call in calls)
        for call in calls:
            self._emit("tool_started", call_id=call.id, name=call.name,
                       ordinal=call.ordinal,
                       arguments=_preview_arguments(call.arguments))
        if self._journal_error: return "break", status, error, error_kind, needs_followup
        if self.journal is not None:
            try:
                self.journal.start_tool_calls(self.run_id, calls)
            except Exception as exc:
                self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                status, error = self._persistence_override(status, error)
                return "break", status, error, error_kind, needs_followup
        results = self._execute_calls(calls)
        self._tool_seconds += sum(
            self._tool_timings.get(result.call_id, 0.0) for result in results)
        self.lifecycle.transition(LifecycleState.RESULTS_COMMITTED)
        results_seen.extend(results)
        if self.journal is not None:
            try:
                for result in results:
                    self.journal.finish_tool_call(self.run_id, result)
            except Exception as exc:
                self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                status, error = self._persistence_override(status, error)
                return "break", status, error, error_kind, needs_followup
        for result in results:
            self._emit("tool_completed", call_id=result.call_id, name=result.name,
                       status=result.status, side_effect_unknown=result.side_effect_unknown,
                       duration_seconds=round(
                           self._tool_timings.get(result.call_id, 0.0), 3),
                       output_chars=len(result.output or ""),
                       output_preview=_preview(result.output,
                                               TOOL_OUTPUT_PREVIEW),
                       error=(result.error or "")[:500],
                       artifact_uri=result.artifact_uri or "")
        if self._journal_error: return "break", status, error, error_kind, needs_followup
        try:
            result_messages = self.model.format_tool_results(results)
            if any(not isinstance(item, Mapping) for item in result_messages):
                raise ProtocolError("tool result adapter must return message objects")
        except Exception as exc:
            decision = self._decide(ControlEvent.MODEL_PROTOCOL_ERROR)
            status, error = decision.status or RunStatus.PROTOCOL_ERROR, f"tool result formatting failed: {exc}"[:1000]
            self._emit("runtime_error", category="protocol", error=error)
            status, error = self._persistence_override(status, error)
            return "break", status, error, error_kind, needs_followup
        if self.journal is not None:
            try:
                self.journal.commit_tool_results(self.session_id, self.run_id,
                                                 results, result_messages)
            except Exception as exc:
                self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                status, error = self._persistence_override(status, error)
                return "break", status, error, error_kind, needs_followup
        self._append(result_messages)
        # 触发点③：工具批完成后落盘，位置已由消息落账事务先行持久化。
        self._save_checkpoint("tool_batch", turns,
                              unfinished_calls=unfinished_ids())
        try:
            self.hooks.call("after_results", self.messages)
        except Exception as exc:
            status, error = RunStatus.RUNTIME_ERROR, f"after-results hook failed: {exc}"[:1000]
            self._emit("runtime_error", category="hook", error=error)
            status, error = self._persistence_override(status, error)
            return "break", status, error, error_kind, needs_followup
        needs_followup = True
        unknown_ids = [r.call_id for r in results if r.side_effect_unknown]
        approval_ids = [r.call_id for r in results if r.status == "approval_required"]
        failed_approval_records = [r for r in results if r.status == "not_started"
            and r.error.startswith("approval request persistence failed:")]
        decision = self._decide(ControlEvent.TOOLS_COMPLETED,
            side_effect_unknown=bool(unknown_ids), approval_required=bool(approval_ids),
            approval_persist_failed=bool(failed_approval_records))
        if decision.status is RunStatus.NEEDS_RECONCILIATION:
            status, error = RunStatus.NEEDS_RECONCILIATION, "one or more tool side effects have an unknown outcome"
            self._emit("needs_reconciliation", calls=unknown_ids)
            status, error = self._persistence_override(status, error)
            return "break", status, error, error_kind, needs_followup
        if decision.status is RunStatus.PERSISTENCE_ERROR:
            status, error = RunStatus.PERSISTENCE_ERROR, failed_approval_records[0].error
            self._emit("runtime_error", category="approval", error=error)
            status, error = self._persistence_override(status, error)
            return "break", status, error, error_kind, needs_followup
        if decision.status is RunStatus.WAITING_APPROVAL:
            status, error = RunStatus.WAITING_APPROVAL, "one or more tool calls require explicit authorization"
            # 触发点②：进入审批等待前落盘，待审批 id 一并记入 checkpoint。
            self._save_checkpoint("before_approval", turns,
                                  unfinished_calls=unfinished_ids(),
                                  pending_approvals=approval_ids)
            self._emit("run_waiting_approval", calls=approval_ids)
            status, error = self._persistence_override(status, error)
            return "break", status, error, error_kind, needs_followup
        status = self._stop_status() or RunStatus.COMPLETED
        if status != RunStatus.COMPLETED:
            return "break", status, error, error_kind, needs_followup
        return "continue", status, error, error_kind, needs_followup

    _LIFECYCLE_FAILURE_STATUSES = frozenset({
        RunStatus.MODEL_ERROR,
        RunStatus.PROTOCOL_ERROR,
        RunStatus.PERSISTENCE_ERROR,
        RunStatus.RUNTIME_ERROR,
        RunStatus.BUDGET_EXCEEDED,
        RunStatus.DEADLINE_EXCEEDED,
        RunStatus.NEEDS_RECONCILIATION,
        RunStatus.INCOMPLETE,
        RunStatus.BLOCKED,
        RunStatus.EMPTY,
        RunStatus.STOP_HOOK_PREVENTED,
    })

    def _close_lifecycle(self, status: RunStatus) -> None:
        target = {
            RunStatus.COMPLETED: LifecycleState.COMPLETED,
            RunStatus.WAITING_APPROVAL: LifecycleState.WAITING_APPROVAL,
            RunStatus.NEEDS_RECONCILIATION: LifecycleState.NEEDS_RECONCILIATION,
            RunStatus.CANCELLED: LifecycleState.CANCELLED,
            RunStatus.MAX_TURNS: LifecycleState.PAUSED,
        }.get(status, LifecycleState.FAILED)
        self.lifecycle.arrive(target)

    def _ask_stop_hook(self, status: RunStatus, error: str,
                       error_kind: str, turns: int) -> ToolHookDecision | None:
        context = LifecycleHookContext(
            session_id=self.session_id, run_id=self.run_id, phase="stop",
            status=status.value, reason=error, turns=turns,
            error_kind=error_kind if status in self._LIFECYCLE_FAILURE_STATUSES else "")
        try:
            decision = self.hooks.call("before_stop", context)
        except Exception as exc:
            self._emit(
                "lifecycle_hook_error", phase="stop",
                error=f"{type(exc).__name__}: {exc}"[:1000])
            return None
        if decision is None:
            return None
        if not isinstance(decision, ToolHookDecision):
            self._emit("runtime_error", category="hook",
                       error="before_stop hook must return ToolHookDecision or None")
            return None
        return decision

    def _run_lifecycle_hooks(self, status: RunStatus, error: str,
                             error_kind: str, turns: int) -> None:
        is_failure = status in self._LIFECYCLE_FAILURE_STATUSES
        context = LifecycleHookContext(
            session_id=self.session_id, run_id=self.run_id,
            phase="failure" if is_failure else "stop",
            status=status.value, reason=error, turns=turns,
            error_kind=error_kind if is_failure else "")
        event = "on_failure" if is_failure else "on_stop"
        try:
            self.hooks.call(event, context)
        except Exception as exc:
            # 观察类钩子失败不能改变运行结果，只记录事件。
            self._emit(
                "lifecycle_hook_error",
                phase=context.phase,
                error=f"{type(exc).__name__}: {exc}"[:1000])
