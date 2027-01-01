"""The model and tool turn loop."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
import os
import time
from typing import Any, Mapping, Sequence
from ..budget import (
    budget_warn_level,
    record_provider_tokens,
)
from ..context import (
    CompactionError,
    DEFAULT_AUTO_COMPACT_RATIO,
    MICRO_COMPACT_CLEARED,
    provider_input_tokens,
)
from ..context._core import payload_utf8_bytes
from ..transport.json_codec import dumps
from ..presentation import batch_payload
from ..tools import ToolEffect
from ..contracts import (
    MAX_CALLS_PER_RESPONSE,
    ModelRequestContext,
    ModelResponse,
    ProtocolError,
    RunResult,
    RunStatus,
    LifecycleState,
    ToolBatchLimitError,
    ToolCall,
    ToolHookDecision,
    ToolResult,
)
from ..deadlines import schedule_deadline_cancellation
from ..errors import ModelErrorKind, ModelRequestError
from ..model_capabilities import CapabilitySource, ModelCapabilities, runtime_model_window
from ..observability.diagnostics import safe_diagnostic_identifier
from .hooks import (
    LifecycleHookContext,
    SessionEndHookContext,
    SessionStartHookContext,
    TaskCompletedHookContext,
    ToolBatchHookContext,
    TurnHookContext,
    UserPromptHookContext,
)
from ..observability.probes import message_shape, safe_metrics
from ..observability.diagnostics import timed_phase
from .adapters import _context_output_limit, _estimate_request_tokens
from .arbitration import (
    ArbitrationEvidence,
    ArbitrationPlan,
    ArbitrationTrigger,
    plan_arbitration,
)
from .control import ControlEvent, ControlState, ControlDecision, NextAction, decide_next
from .intent import ResponseIntent, classify_response
from .streaming import IncrementalResponseAssembler

MODEL_TEXT_PREVIEW = 4000
MODEL_REASONING_PREVIEW = 4000
# 429 限流退避：首轮 2 秒起指数增长，单次最多睡 30 秒，总跨度约 2.5 分钟；
# 同时尊重上游 Retry-After 作为下限，并受 run deadline 截断。
MODEL_RETRY_BASE_SECONDS = 2.0
MODEL_RETRY_MAX_DELAY_SECONDS = 30.0
FINAL_ANSWER_PROMPT = (
    "[DEADLINE WRAP-UP] About {seconds_left}s remain before the run is cut "
    "off. Do not start new routes, builds, pulls, or long blocking waits. If "
    "the task's required verification or packaging has not yet succeeded, run "
    "those exact steps now and finish the smallest complete deliverable; "
    "otherwise stop and write a concise final report with its paths and "
    "verification results. Tool calls stay available while you still need to "
    "repair or package artifacts; report unverified items truthfully."
)
CHECKPOINT_PROMPT = (
    "[MID-RUN CHECKPOINT] Stop expanding scope and consolidate what already "
    "works. Immediately run the task's required verification and produce or "
    "refresh a complete deliverable package. If a complete deliverable "
    "already passes verification and its final package is current, stop now "
    "and finish with a concise report instead of polishing further. If it "
    "does not pass yet, use the remaining time only for the smallest fixes "
    "needed to get a verified package. Tool calls stay available while you "
    "need them."
)
# 预算/上下文/轮数临近上限时的一次性收束提示；与检查点、收尾提示并列，
# 只在本 run 内首次越线时注入，不重复灌。
BUDGET_THRESHOLD_PROMPT = (
    "[BUDGET NEAR LIMIT] The run is approaching its budget, context, or turn "
    "limit. Do not start exploratory routes or nonessential tool calls. "
    "Finish the smallest verified deliverable already reachable; if it is "
    "complete, stop with a concise report listing its paths and verification "
    "results."
)


def _model_retry_delay(exc: ModelRequestError, streak: int,
                       deadline: float | None) -> float:
    """Compute bounded exponential backoff for a core-level model retry."""
    exponent = max(0, streak - 1)
    backoff = min(MODEL_RETRY_MAX_DELAY_SECONDS,
                  MODEL_RETRY_BASE_SECONDS * (2 ** min(exponent, 16)))
    retry_after = (float(exc.retry_after)
                   if exc.retry_after is not None and exc.retry_after >= 0 else None)
    if retry_after == 0.0:
        # Explicit zero means retry immediately; do not add a backoff floor.
        return 0.0
    delay = min(MODEL_RETRY_MAX_DELAY_SECONDS,
                max(backoff, retry_after or 0.0))
    if deadline is not None:
        remaining = max(0.0, float(deadline) - time.monotonic())
        delay = min(delay, remaining)
    return delay

# 生命周期终态：一次 run 结束后不可重入；续跑必须新建 AgentRuntime。
_TERMINAL_LIFECYCLE_STATES = frozenset({
    LifecycleState.COMPLETED, LifecycleState.CANCELLED, LifecycleState.FAILED,
})


def _unfinished_ids(calls_seen: Sequence[ToolCall],
                    results_seen: Sequence[ToolResult]) -> list[str]:
    """未完成调用 id：本轮已见调用减去已有结果的调用（只传 id，A2）。"""
    done = {result.call_id for result in results_seen}
    return [call.id for call in calls_seen if call.id not in done]


def _model_capability_diagnostics(capabilities: Any) -> dict[str, Any]:
    """Return only known, bounded fields from the configured model snapshot."""
    if not isinstance(capabilities, ModelCapabilities):
        return {}
    try:
        source = capabilities.source
        assumed_fields = capabilities.assumed_fields
    except Exception:
        return {}
    known_fields = frozenset({
        "context_window_tokens", "max_output_tokens", "supports_tools",
        "parallel_tool_calls", "supports_reasoning", "reasoning_levels",
        "supports_streaming", "input_modalities",
    })
    if (type(assumed_fields) is not tuple or len(assumed_fields) > len(known_fields)
            or any(type(field) is not str or field not in known_fields
                   for field in assumed_fields)):
        assumed_fields = tuple(known_fields)
    result: dict[str, Any] = {}
    if isinstance(source, CapabilitySource):
        result["model_capability_source"] = source.value
    for field, diagnostic_field in (
            ("supports_tools", "model_supports_tools"),
            ("parallel_tool_calls", "model_parallel_tool_calls"),
            ("supports_reasoning", "model_supports_reasoning"),
            ("supports_streaming", "model_supports_streaming")):
        try:
            value = getattr(capabilities, field)
        except Exception:
            continue
        default_assumed = (
            source is CapabilitySource.ASSUMED and not assumed_fields and value is False)
        if (field not in assumed_fields and not default_assumed
                and type(value) is bool):
            result[diagnostic_field] = value
    for field, diagnostic_field in (
            ("context_window_tokens", "model_context_window_tokens"),
            ("max_output_tokens", "model_max_output_tokens")):
        try:
            value = getattr(capabilities, field)
        except Exception:
            continue
        if (field not in assumed_fields and type(value) is int and value > 0):
            result[diagnostic_field] = value
    return result


def _deadline_remaining_seconds(deadline: Any) -> float | None:
    """Convert a monotonic deadline into a finite, non-negative duration."""
    if type(deadline) not in (int, float):
        return None
    try:
        remaining = float(deadline) - time.monotonic()
    except (OverflowError, TypeError, ValueError):
        return None
    if not math.isfinite(remaining):
        return None
    return round(max(0.0, remaining), 3)


@dataclass
class _CallFailures:
    """Retain diagnostic digests, never the command output itself."""
    revision: int
    rejected: bool
    seen: set[bytes] = field(default_factory=set)
    # How many times this exact call has failed in this run.
    occurrences: int = 1

    def observe(self, revision: int, result: ToolResult) -> bool:
        if (result.status != "failed" or type(result.exit_code) is not int or not result.exit_code
                or not isinstance(result.output, str) or not result.output.strip() or revision <= self.revision):
            return False
        digest = sha256(result.output.encode("utf-8", "replace")).digest()
        if digest in self.seen:
            return False
        self.seen.add(digest)
        self.revision = revision
        return True


@dataclass
class _RunTotals:
    """One run's mutable counters and last known terminal facts.

    These values are written from several turn stages (model calls, tool
    batches, compaction) and read once when the run is summarized. Keeping
    them in one object is what lets the turn stages be separate functions
    instead of one 700-line body with eighteen shared locals.
    """

    turns: int = 0
    status: RunStatus = RunStatus.COMPLETED
    error: str = ""
    error_kind: str = ""
    retryable: bool | None = None
    request_attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    input_usage_complete: bool = True
    output_usage_complete: bool = True
    cache_read_tokens: int = 0
    cache_read_reports: int = 0
    cache_read_complete: bool = True
    model_seconds: float = 0.0
    model_calls: int = 0
    compaction_count: int = 0
    ttft_samples: list[float] = field(default_factory=list)
    output_escalated: bool = False
    continuation_count: int = 0
    pending_output_limit: int | None = None
    rejected_batch_size: int = 0
    # 失败/截断类 continue 的终态兜底：若下一轮没开始（轮次用尽），
    # 用它替代初值 COMPLETED，避免把失败谎报为正常完成。
    pending_terminal: tuple[RunStatus, str, str] | None = None
    needs_followup: bool = False
    reviews: set[tuple[str, bytes, int]] = field(default_factory=set)
    reviewed_results: int = 0
    evidence_keys: set[bytes] = field(default_factory=set)

    # Deterministic failures keyed by normalized failure-name bucket and args.
    # Unknown-tool names share a bucket; other tools keep their registered name.
    failing_calls: dict[tuple[tuple[str, str], str], str] = field(default_factory=dict)

    def allow_review(self, feedback: str, answer: str, results: list[ToolResult],
                     limit: int) -> bool:
        # 只在停止被拦截时检查增量结果。重复读取、仅调用 ID 改变不算新证据。
        if len(self.reviews) >= limit:
            return False
        for result in results[self.reviewed_results:]:
            if result.status == "completed":
                self.evidence_keys.add(sha256(dumps([result.name, result.output]).encode()).digest())
        self.reviewed_results = len(results)
        key = (feedback, sha256(answer.strip().encode()).digest(), len(self.evidence_keys))
        if key in self.reviews:
            return False
        self.reviews.add(key)
        return True

    def finish_model_call(self, started_at: float,
                          response: ModelResponse | None = None) -> float:
        duration = max(0.0, time.monotonic() - started_at)
        self.model_seconds += duration
        self.model_calls += 1
        if response is not None and isinstance(response.metrics, Mapping):
            value = response.metrics.get("ttft_seconds")
            if type(value) in (int, float) and value >= 0:
                self.ttft_samples.append(float(value))
        return duration

    def record_usage(self, attempts: int, input_count: int | None,
                     output_count: int | None) -> None:
        self.request_attempts += attempts
        if input_count is None:
            self.input_usage_complete = False
        elif self.input_usage_complete:
            self.input_tokens += input_count
        if output_count is None:
            self.output_usage_complete = False
        elif self.output_usage_complete:
            self.output_tokens += output_count

    def record_cache_usage(self, response: ModelResponse) -> None:
        metrics = response.metrics if isinstance(response.metrics, Mapping) else {}
        value = metrics.get("cache_read_tokens")
        if type(value) is int and value >= 0:
            self.cache_read_tokens += value
            self.cache_read_reports += 1
        else:
            self.cache_read_complete = False


@dataclass
class _TurnContext:
    """What one turn needs after the pre-request stages finish."""

    request_messages: list[dict[str, Any]]
    context_output_limit: int | None = None
    compacted: bool = False
    context_event_payload: Mapping[str, Any] | None = None
    stopped: bool = False
    status: RunStatus | None = None
    error: str = ""
    error_kind: str = ""
    retryable: bool | None = None
    retryable_set: bool = False


def _emit_budget_warn(runtime) -> None:
    """D6 成本预算分级预警：档位跃迁才发，只读计算不改记账。"""
    budget = runtime.request_budget
    raw = getattr(runtime, "_budget_warn_thresholds", None)
    try:
        if raw is None:
            raw = os.environ.get("OI_BUDGET_WARN_THRESHOLDS", "50,80,95")
        if isinstance(raw, str):
            thresholds = tuple(int(v) for v in raw.split(","))
        else:
            thresholds = tuple(int(v) for v in raw)
    except (TypeError, ValueError):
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
MAX_DISTINCT_FAILED_ARGUMENTS_PER_TOOL = 3
_UNKNOWN_TOOL_FAILURE_BUCKET = ("unknown_tool", "")


_IMMUTABLE_PRIMITIVES = (str, int, float, bool, type(None))


def _clone_json_value(value: Any) -> Any:
    vtype = type(value)
    if vtype in _IMMUTABLE_PRIMITIVES:
        return value
    if vtype is dict:
        return {k: _clone_json_value(v) for k, v in value.items()}
    if vtype is list:
        return [_clone_json_value(item) for item in value]
    return deepcopy(value)


def _clone_message(message: Any) -> Any:
    """Fast CoW-friendly message clone avoiding deepcopy overhead for JSON values."""
    if type(message) is dict:
        cloned: dict[Any, Any] = {}
        for key, value in message.items():
            if type(value) in _IMMUTABLE_PRIMITIVES:
                cloned[key] = value
            else:
                cloned[key] = _clone_json_value(value)
        return cloned
    return deepcopy(message)


def _preview_arguments(arguments: Mapping[str, Any]) -> str:
    try:
        text = dumps(dict(arguments), sort_keys=True)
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


def _call_arguments_key(arguments: Any) -> str:
    """Stable identity for one tool call's arguments.

    Two calls with the same name and the same arguments are the same request
    even when the provider gave them different call ids.
    """
    if not isinstance(arguments, Mapping):
        return ""
    try:
        return json.dumps(dict(arguments), ensure_ascii=False, sort_keys=True,
                          default=str)
    except (TypeError, ValueError):
        return str(sorted((str(key), str(value))
                          for key, value in arguments.items()))


def _repeated_failure_message(evidence: ArbitrationEvidence) -> str:
    """The run's own error text for a repeated failure.

    这条文案属于内核的运行终态，与领域提问无关：领域只提供"该问什么"，
    内核只提供"这次运行为什么终止"。
    """
    if evidence.trigger is ArbitrationTrigger.REPEATED_REJECTION:
        return (f"the model produced {evidence.distinct_rejections} distinct rejected "
                f"argument sets for tool {evidence.tool_name}; stopping: "
                f"{evidence.error}")[:1000]
    return (f"the model repeated a tool call that already failed: "
            f"{evidence.tool_name}: {evidence.error}")[:1000]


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
    _skills = None

    def _has_active_hook(self, event: str) -> bool:
        """Return False when *event* only has no-op builtin registrations."""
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

    def _post_tool_batch_hook(self, calls: Sequence[ToolCall],
                              results: Sequence[ToolResult], turns: int,
                              outcome: str, status: RunStatus | str,
                              error: str) -> None:
        """派发一次批次终态观察事件；钩子失败不参与运行收口。"""
        status_text = getattr(status, "value", status)
        self._observe_hook("post_tool_batch", ToolBatchHookContext(
            self.session_id, self.run_id, turns, len(calls), len(results),
            sum(1 for result in results if result.status in {"failed", "rejected"}),
            outcome=outcome, status=str(status_text or ""), error=str(error or "")))

    def _tool_execution_hook_outcome(self, results: Sequence[ToolResult]) -> str:
        """把工具执行的 break 归因成可审计的批次终态标签。"""
        if not self._journal_error:
            return "tool_execution_break"
        if "start_tool_calls" in self._journal_error or not results:
            return "journal_start_failed"
        if "finish_tool_call" in self._journal_error:
            return "journal_finish_failed"
        return "journal_failed"

    def _control_state(self, **facts: Any) -> ControlState:
        return ControlState(journal_error=self._journal_error,
            deadline_reached=self._stop_status() is RunStatus.DEADLINE_EXCEEDED,
            cancelled=self.cancel_event.is_set(), budget_exhausted=self.request_budget.exhausted,
            budget_reason=self.request_budget.exhausted_reason or "", **facts)

    def _decide(self, event: ControlEvent, **facts: Any) -> ControlDecision:
        """采集事实交 control 纯决策表；不发事件、不改状态。输入事件+分支事实，输出 ControlDecision；
        前置 journal/deadline/cancel/budget 已可读；reason 仅兜底，异常串与记录文案由 loop 逐字保留。"""
        return decide_next(event, self._control_state(**facts))

    def _decide_with_diagnostics(self, event: ControlEvent,
                                 **facts: Any) -> ControlDecision:
        """Run the same pure decision table and record only its safe input facts."""
        state = self._control_state(**facts)
        decision = decide_next(event, state)
        self._emit_diagnostic(
            "control_decision", event=event.value,
            action=decision.action.value,
            status=decision.status.value if decision.status is not None else None,
            facts={
                "journal_failed": bool(state.journal_error),
                "deadline_reached": state.deadline_reached,
                "cancelled": state.cancelled,
                "budget_exhausted": state.budget_exhausted,
                "budget_reason": state.budget_reason,
                "connection_streak": state.connection_streak,
                "fallback_threshold": state.fallback_threshold,
                "fallback_available": state.fallback_available,
                "targeted_recovery_used": state.targeted_recovery_used,
                "compaction_circuit_open": state.compaction_circuit_open,
                "side_effect_unknown": state.side_effect_unknown,
                "approval_required": state.approval_required,
                "approval_persist_failed": state.approval_persist_failed,
                "turn": state.turn,
                "max_turns": state.max_turns,
                "needs_followup": state.needs_followup,
                "model_budget_exhausted": state.model_budget_exhausted,
                "retry_permitted": state.retry_permitted,
                "repeated_failing_call": state.repeated_failing_call,
                "oversized_batch_repair": state.oversized_batch_repair,
            })
        return decision

    def run(self) -> RunResult:
        if self.lifecycle.state in _TERMINAL_LIFECYCLE_STATES:
            # 生命周期是 run 级对象：进入终态后不可重入。续跑会话应保留
            # messages 并构造新的 AgentRuntime，而不是复用已结束的实例。
            return RunResult(
                RunStatus.RUNTIME_ERROR, self.messages, 0, (), (),
                f"runtime already finished ({self.lifecycle.state.value}); "
                "construct a new AgentRuntime to continue the session",
                run_id=self.run_id, error_kind="lifecycle", retryable=False)
        timer = (schedule_deadline_cancellation(self.cancel_event, self.deadline)
                 if self.deadline is not None else None)
        try:
            prefetch = getattr(self, "run_startup_prefetch", None)
            if callable(prefetch):
                prefetch()
            return self._run()
        except Exception as exc:
            # 最后一道防线：循环内的分类处理覆盖模型/工具/钩子异常，但注入实现
            # 抛错或内核自身协议错误仍可能穿透。run() 的契约是返回 RunResult，
            # 不能把异常直接甩给调用方。
            self._finish_draft("runtime_error")
            return self._crash_result(exc)
        finally:
            if timer is not None:
                timer.cancel()
            finish_trace = getattr(self, "finish_trace", None)
            if callable(finish_trace):
                try:
                    finish_trace()
                except Exception:
                    pass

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

    def _begin_turn(self, totals: _RunTotals) -> bool:
        """轮次入口：生命周期推进、停止检查、预算耗尽与 before_model。

        返回 False 表示本轮不应开始，totals 已带终态，调用方直接退出循环。
        """
        if self.lifecycle.state in {LifecycleState.QUEUED, LifecycleState.PAUSED,
                                    LifecycleState.NEEDS_RECONCILIATION}:
            self.lifecycle.transition(LifecycleState.PREPARING)
        if self.lifecycle.state == LifecycleState.PREPARING:
            self.lifecycle.transition(LifecycleState.MODEL_PENDING)
        elif self.lifecycle.state == LifecycleState.RESULTS_COMMITTED:
            self.lifecycle.transition(LifecycleState.MODEL_PENDING)
        totals.status = self._stop_status() or RunStatus.COMPLETED
        if totals.status != RunStatus.COMPLETED:
            return False
        if self.request_budget.exhausted:
            totals.status = RunStatus.BUDGET_EXCEEDED
            reason = self.request_budget.exhausted_reason
            budget_name = ("model token" if reason == "model_tokens"
                           else "model request attempt")
            totals.error = f"{budget_name} budget exhausted"
            limit = (self.request_budget.max_tokens if reason == "model_tokens"
                     else self.request_budget.max_attempts)
            used = (self.request_budget.tokens_used if reason == "model_tokens"
                    else self.request_budget.attempts_used)
            self._emit("budget_exceeded", budget=reason, limit=limit, used=used)
            totals.status, totals.error = self._persistence_override(
                totals.status, totals.error)
            return False
        try:
            self.hooks.call("before_model", self.messages)
        except Exception as exc:
            totals.status = RunStatus.RUNTIME_ERROR
            totals.error = f"before-model hook failed: {exc}"[:1000]
            self._emit("runtime_error", category="hook", error=totals.error)
            totals.status, totals.error = self._persistence_override(
                totals.status, totals.error)
            return False
        totals.status = self._stop_status() or RunStatus.COMPLETED
        if totals.status == RunStatus.COMPLETED:
            self._call_turn_hook("start", totals)
        return totals.status == RunStatus.COMPLETED

    def _call_turn_hook(self, phase: str, totals: _RunTotals) -> None:
        """Fire a turn boundary hook; a failing turn hook never stops a run."""
        try:
            self.hooks.call(
                "turn_start" if phase == "start" else "turn_end",
                TurnHookContext(self.session_id, self.run_id,
                                totals.turns, phase))
        except Exception:
            return

    def _inject_boundary_prompts(self) -> None:
        """轮首与工具结果边界共用的截止提示注入。

        检查点（中途催办验证打包）与收尾（收束路线）提示按截止时间窗注入：
        每个 lead 到点只注入一次，收尾窗口只注入一次。本方法只做消息注入，
        不做取消/打断判定。
        """
        checkpoint_leads = getattr(self, "checkpoint_leads_seconds", ())
        if self.deadline is not None and checkpoint_leads:
            now = _runtime_monotonic(self)
            finalize_at = self.deadline - max(
                getattr(self, "finalize_lead_seconds", 0), 0)
            window_end = min(self.deadline, finalize_at)
            fired = getattr(self, "_fired_checkpoint_leads", set())
            due = [
                lead for lead in checkpoint_leads
                if lead not in fired and self.deadline - lead <= now < window_end
            ]
            if due:
                fired.update(due)
                self._fired_checkpoint_leads = fired
                self._append(({"role": "user", "content": CHECKPOINT_PROMPT},))
                self._emit(
                    "boundary_prompt_injected", prompt="checkpoint",
                    seconds_left=max(0, int(round(self.deadline - now))))
        if (self.deadline is not None
                and getattr(self, "finalize_lead_seconds", 0) > 0
                and not getattr(self, "_final_answer_requested", False)):
            now = _runtime_monotonic(self)
            if self.deadline - self.finalize_lead_seconds <= now < self.deadline:
                self._final_answer_requested = True
                seconds_left = max(0, int(round(self.deadline - now)))
                self._append(({
                    "role": "user",
                    "content": FINAL_ANSWER_PROMPT.format(
                        seconds_left=seconds_left),
                },))
                self._emit(
                    "boundary_prompt_injected", prompt="deadline_wrapup",
                    seconds_left=seconds_left)

    def _budget_threshold_near_limit(self, turns: int) -> bool:
        """预算/上下文/轮数是否临近上限；只读判定，不改记账。"""
        budget = self.request_budget
        if budget is not None:
            raw = getattr(self, "_budget_warn_thresholds", None)
            try:
                if raw is None:
                    raw = os.environ.get("OI_BUDGET_WARN_THRESHOLDS", "50,80,95")
                if isinstance(raw, str):
                    thresholds = tuple(int(v) for v in raw.split(","))
                else:
                    thresholds = tuple(int(v) for v in raw)
            except (TypeError, ValueError):
                thresholds = (50, 80, 95)
            level = budget_warn_level(budget.usage_ratio * 100, thresholds)
            if level in {"warn", "limit", "hard_stop"}:
                return True
        if self.max_turns > 0 and turns >= self.max_turns - 1:
            return True
        window = getattr(self, "context_window_tokens", None)
        if window is not None and window > 0:
            try:
                estimate = _estimate_request_tokens(self.model, self.messages, 0)
                ratio = getattr(self, "auto_compact_ratio",
                                DEFAULT_AUTO_COMPACT_RATIO)
                if estimate >= window * ratio:
                    return True
            except Exception:
                pass
        return False

    def _maybe_inject_budget_threshold(self, turns: int) -> None:
        """临近预算/上下文/轮数上限时注入一次收束提示，不重复灌。"""
        if getattr(self, "_budget_threshold_prompted", False):
            return
        if not self._budget_threshold_near_limit(turns):
            return
        self._budget_threshold_prompted = True
        self._append(({"role": "user", "content": BUDGET_THRESHOLD_PROMPT},))
        self._emit("boundary_prompt_injected", prompt="budget_near_limit")

    def _check_tool_result_boundary(self, turns: int) -> None:
        """工具结果边界：回填后、下一次模型请求前的统一检查点。

        与轮首共用同一套判定：截止检查点/收尾提示注入、预算阈值提示、信箱
        打断。打断经注入的 checker 读取；检测到请求后置位 cancel_event，由
        后续停止状态判定收口为 CANCELLED。checker 异常按未打断处理，不阻断
        主循环。
        """
        self._inject_boundary_prompts()
        self._maybe_inject_budget_threshold(turns)
        checker = getattr(self, "_interrupt_checker", None)
        if not callable(checker):
            return
        try:
            interrupted = bool(checker())
        except Exception:
            interrupted = False
        if interrupted:
            self.cancel_event.set()

    @staticmethod
    def _adopt_turn_context(turn_context: _TurnContext,
                            totals: _RunTotals) -> bool:
        """窗口适配失败时把上下文里的终态搬到 totals；返回是否继续。"""
        if not turn_context.stopped:
            return True
        totals.status = turn_context.status or RunStatus.MODEL_ERROR
        totals.error = turn_context.error
        if turn_context.error_kind:
            totals.error_kind = turn_context.error_kind
        if turn_context.retryable_set:
            totals.retryable = turn_context.retryable
        return False

    def _run(self) -> RunResult:
        calls_seen: list[ToolCall] = []
        results_seen: list[ToolResult] = []
        totals = _RunTotals()
        # Context compaction can issue an auxiliary model request before the
        # primary turn. Share the same run counters so usage remains visible.
        self._active_run_totals = totals
        invocation_ids: set[str] = set()
        journal_started = False
        run_started_at = time.monotonic()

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
                # This snapshot is written only after the run and its initial
                # messages are durable, and before any model request starts.
                # It records zero usage at a known boundary.  If a request is
                # later in flight, the invocation ledger remains the authority
                # for recovery and prevents this snapshot being treated as a
                # completed request.
                self._save_checkpoint("run_started", 0)
            except Exception as exc:
                totals.error = f"runtime journal failed: {type(exc).__name__}: {exc}"[:1000]
                self._close_lifecycle(RunStatus.PERSISTENCE_ERROR)
                return RunResult(RunStatus.PERSISTENCE_ERROR, self.messages, totals.turns,
                                 tuple(calls_seen), tuple(results_seen), totals.error,
                                 run_id=self.run_id,
                                 max_request_attempts=self.request_budget.max_attempts,
                                 max_model_tokens=self.request_budget.max_tokens,
                                 accounted_model_tokens=(self.request_budget.tokens_used
                                                         if self.request_budget.max_tokens is not None
                                                         else None))

        if self._diagnostics_enabled:
            runtime_config = {
                "max_turns": self.max_turns,
                "max_request_attempts": self.request_budget.max_attempts,
                "max_model_tokens": self.request_budget.max_tokens,
                "context_window_tokens": self.context_window_tokens,
                "compact_budget_tokens": self.compact_budget_tokens,
                "minimum_context_output_tokens": (
                    self.minimum_context_output_tokens),
                "max_parallel_tools": self.max_parallel_tools,
                "max_output_continuations": self._max_output_continuations,
                "finalize_lead_seconds": self.finalize_lead_seconds,
                "checkpoint_leads_seconds": list(
                    self.checkpoint_leads_seconds),
            }
            try:
                runtime_config["tool_registry_count"] = len(self.tool_specs)
            except Exception:
                pass
            try:
                policy_version = safe_diagnostic_identifier(
                    getattr(self.policy, "version", None))
            except Exception:
                policy_version = ""
            if policy_version:
                runtime_config["policy_version"] = policy_version
            runtime_config.update(self._prompt_profile_metadata)
            runtime_config.update(
                _model_capability_diagnostics(self._model_capabilities))
            deadline_remaining = _deadline_remaining_seconds(self.deadline)
            if deadline_remaining is not None:
                runtime_config["deadline_remaining_seconds"] = deadline_remaining
            self._emit_diagnostic("runtime_config", **runtime_config)
        self._emit_budget_snapshot("initial")
        if self._skills:
            self._skills.selected(self._emit)

        self._observe_hook("on_session_start", SessionStartHookContext(
            session_id=self.session_id, run_id=self.run_id, source="startup",
            workspace=self.workspace if isinstance(self.workspace, str) else "",
            turns=0,
        ))
        if self._has_active_hook("on_user_submit"):
            user_text = _latest_user_text(self.messages)
            if user_text:
                self._observe_hook("on_user_submit", UserPromptHookContext(
                    session_id=self.session_id,
                    run_id=self.run_id,
                    text=user_text,
                    messages=tuple(_clone_message(dict(item)) for item in self.messages
                                   if isinstance(item, Mapping)),
                ))

        while self.max_turns == 0 or totals.turns < self.max_turns:
            if not self._begin_turn(totals):
                break
            self._inject_boundary_prompts()
            with timed_phase(self, "turn_prepare", turn=totals.turns + 1):
                original_shape = message_shape(self.messages)
                request_messages = [_clone_message(item) for item in self.messages]
                with timed_phase(self, "context_prepare", turn=totals.turns + 1):
                    turn_context = self._prepare_turn_context(
                        request_messages, original_shape, calls_seen, results_seen, totals)
                if not self._adopt_turn_context(turn_context, totals):
                    break
                request_messages = turn_context.request_messages
                if self._evidence is not None:
                    request_messages = self._evidence.repair_context(request_messages, results_seen)
                    self._evidence.committed(request_messages, results_seen)
                context_output_limit = turn_context.context_output_limit
                if self._journal_error:
                    break
                action, request_output_tokens, token_reservation = self._reserve_request_tokens(
                    request_messages, context_output_limit, totals)
                if action == "break":
                    break
            action, response, model_elapsed, attempts = self._request_model_turn(
                request_messages, request_output_tokens, token_reservation, totals)
            if action in {"continue", "break"}:
                self._finish_draft("request_abandoned")
                if action == "continue":
                    continue
                break
            if action != "reply" or response is None:
                raise RuntimeError("invalid model transition")

            outcome = self._handle_model_response(
                response, model_elapsed, attempts, request_messages,
                request_output_tokens, context_output_limit,
                calls_seen, results_seen, invocation_ids, totals)
            # Only a response committed to history may retain its draft.
            self._finish_draft("response_rejected")
            if outcome is NextAction.STOP:
                break
            if outcome is not NextAction.CONTINUE:
                raise RuntimeError("invalid response transition")
            self._call_turn_hook("end", totals)

        return self._finish_run(totals, calls_seen, results_seen,
                                run_started_at, journal_started)

    def _handle_model_response(self, response: ModelResponse,
                              model_elapsed: float,
                              attempts: int,
                              request_messages: list[dict[str, Any]],
                              request_output_tokens: int | None,
                              context_output_limit: int | None,
                              calls_seen: list[ToolCall],
                              results_seen: list[ToolResult],
                              invocation_ids: set[str],
                              totals: _RunTotals) -> NextAction:
        """模型成功响应后的分支：协议拒绝、截断升级、journal、文本或工具批。

        仅 CONTINUE 允许推进，STOP 的终态原因由 totals 保留。
        """
        calls = response.tool_calls
        duplicate = invocation_ids.intersection(call.id for call in calls)
        # 单一事实来源：响应语义由 intent 模块判定，循环只负责分支后果。
        intent = classify_response(
            response, duplicate_call_ids=frozenset(duplicate))
        if intent.error_kind:
            totals.error_kind = intent.error_kind
        if self._reject_response_intent(
                intent, calls, duplicate, results_seen, totals):
            self._discard_prestarted_tools("response_rejected")
            return NextAction.STOP
        truncated = intent.truncated
        if truncated and not totals.output_escalated:
            action = self._maybe_escalate_truncation(
                response, request_output_tokens, context_output_limit, totals)
            if action is not None:
                self._discard_prestarted_tools("truncated")
                return action
        will_continue = truncated and totals.continuation_count < self._max_output_continuations
        if self.journal is not None:
            try:
                self.journal.commit_model_response(self.session_id, self.run_id,
                                                   self._turn_id, response)
            except Exception as exc:
                self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                totals.status, totals.error = self._persistence_override(totals.status, totals.error)
                return NextAction.STOP
        # 纯文本适配器可省略历史。回注和续聊都需要看到这一轮的原答。
        history = response.history_items
        if not history and response.text and not calls and not response.blocked:
            history = ({"role": "assistant", "content": response.text},)
        self._append(history)
        if response.blocked or (not history and not calls):
            self._finish_draft("response_unavailable")
        else:
            self._finish_draft()
        prefix = self.answer_text if self._continuing_text and not calls else ""
        self.answer_text = prefix + (response.text or "") if not calls else ""
        self._continuing_text = will_continue and not calls
        try:
            self.hooks.call("on_response", response)
        except Exception as exc:
            totals.status, totals.error = RunStatus.RUNTIME_ERROR, f"response hook failed: {exc}"[:1000]
            self._emit("runtime_error", category="hook", error=totals.error)
            totals.status, totals.error = self._persistence_override(totals.status, totals.error)
            return NextAction.STOP
        self._emit("model_completed", turn=totals.turns, tool_calls=len(calls),
                   request_attempts=attempts,
                   input_tokens=response.input_tokens, output_tokens=response.output_tokens,
                   blocked=response.blocked,
                   total_request_attempts=totals.request_attempts,
                   duration_seconds=round(model_elapsed, 3),
                   ttft_seconds=(response.metrics.get("ttft_seconds")
                                 if isinstance(response.metrics, Mapping) else None),
                   finish_reason=response.finish_reason,
                   incomplete=response.incomplete,
                   tool_names=[call.name for call in calls],
                   text=_preview(response.text, MODEL_TEXT_PREVIEW),
                   reasoning=_preview(response.reasoning, MODEL_REASONING_PREVIEW),
                   metrics=safe_metrics(response.metrics))
        if self._journal_error:
            self._discard_prestarted_tools("journal_error")
            return NextAction.STOP
        if will_continue:
            self._discard_prestarted_tools("continuation")
            totals.continuation_count += 1
            totals.pending_terminal = (
                RunStatus.INCOMPLETE,
                "output was truncated at the turn limit",
                "output_truncated",
            )
            self._append(({"role": "user", "content": _OUTPUT_CONTINUATION_PROMPT},))
            self._emit("output_truncated", stage="continuation",
                       finish_reason=response.finish_reason,
                       continuation=totals.continuation_count)
            self.lifecycle.transition(LifecycleState.PAUSED)
            return NextAction.CONTINUE
        if not calls:
            self._discard_prestarted_tools("no_tool_calls")
            totals.needs_followup = False
            action, totals.status, totals.error, totals.error_kind = self._finish_text_turn(
                intent, response, totals.status, totals.error, totals.error_kind,
                totals, results_seen)
            return action

        action, totals.status, totals.error, totals.error_kind, totals.needs_followup = self._run_tool_batch(
            calls, calls_seen, results_seen, invocation_ids,
            totals.status, totals.error, totals.error_kind, totals.turns,
            lambda: _unfinished_ids(calls_seen, results_seen))
        if action is NextAction.STOP:
            self._discard_prestarted_tools("tool_batch_aborted")
        return action

    def _reject_response_intent(self, intent: ResponseIntent,
                                calls: Sequence[ToolCall],
                                duplicate: frozenset[str],
                                results_seen: list[ToolResult],
                                totals: _RunTotals) -> bool:
        """协议重复调用、缺失历史、带工具的 INCOMPLETE 一律终止本轮。"""
        if intent.kind is ResponseIntent.PROTOCOL_DUPLICATE_CALL:
            decision = self._decide_with_diagnostics(ControlEvent.MODEL_PROTOCOL_ERROR)
            totals.status, totals.error = (
                decision.status or RunStatus.PROTOCOL_ERROR, intent.reason)
            self._emit("runtime_error", category="protocol", error=totals.error)
            results_seen.extend(
                ToolResult(call.id, call.name,
                           "Error: tool call id was reused in this run",
                           "rejected", totals.error)
                for call in calls if call.id in duplicate
            )
            totals.status, totals.error = self._persistence_override(
                totals.status, totals.error)
            return True
        if intent.kind is ResponseIntent.PROTOCOL_MISSING_HISTORY:
            decision = self._decide_with_diagnostics(ControlEvent.MODEL_PROTOCOL_ERROR)
            totals.status, totals.error = (
                decision.status or RunStatus.PROTOCOL_ERROR, intent.reason)
            self._emit("runtime_error", category="protocol", error=totals.error)
            totals.status, totals.error = self._persistence_override(
                totals.status, totals.error)
            return True
        if intent.kind is ResponseIntent.INCOMPLETE and calls:
            totals.status, totals.error = RunStatus.INCOMPLETE, intent.reason
            self._emit("runtime_error", category="incomplete", error=totals.error)
            totals.status, totals.error = self._persistence_override(
                totals.status, totals.error)
            return True
        return False

    def _maybe_escalate_truncation(self, response: ModelResponse,
                                   request_output_tokens: int | None,
                                   context_output_limit: int | None,
                                   totals: _RunTotals) -> NextAction | None:
        """截断时尝试抬高输出上限；抬高成功返回 continue 让释放后重试。"""
        raised = _raised_output_limit(
            self.model,
            current=(request_output_tokens
                     if type(request_output_tokens) is int else None),
            context_output_limit=context_output_limit,
            tokens_remaining=self.request_budget.tokens_remaining,
            has_token_budget=self.request_budget.max_tokens is not None,
        )
        if raised is None:
            return None
        totals.output_escalated = True
        totals.pending_output_limit = raised
        totals.pending_terminal = (
            RunStatus.INCOMPLETE,
            "output was truncated at the turn limit",
            "output_truncated",
        )
        self._emit("output_truncated", stage="escalate",
                   finish_reason=response.finish_reason,
                   output_limit=raised)
        self.lifecycle.transition(LifecycleState.PAUSED)
        return NextAction.CONTINUE

    def _settle_model_tokens(self, input_count: int | None,
                             output_count: int | None) -> None:
        if (self.request_budget.max_tokens is not None
                or getattr(self.request_budget, "tracks_requests", False)):
            settled = self.request_budget.settle_request(input_count, output_count)
            self._emit_budget_snapshot(
                "settled", input_tokens=input_count, output_tokens=output_count,
                settled_tokens=settled)

    def _reserve_request_tokens(self, request_messages: list[dict[str, Any]],
                                context_output_limit: int | None,
                                totals: _RunTotals) -> tuple[str, int | None, int]:
        """按 token 预算计算本轮输出上限并预留请求额度。

        返回 (action, request_output_tokens, token_reservation)；action 为
        break 时 totals 已带终态，调用方直接退出本轮。
        """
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
                    totals.status = RunStatus.BUDGET_EXCEEDED
                    totals.error = "model token budget cannot cover the request input and one output token"
                    totals.error_kind = "budget"
                    self._emit("budget_exceeded", budget="model_tokens",
                               limit=self.request_budget.max_tokens,
                               used=self.request_budget.tokens_used)
                    totals.status, totals.error = self._persistence_override(totals.status, totals.error)
                    return "break", request_output_tokens, token_reservation
                output_limit = getattr(self.model, "output_token_limit", None)
                if type(output_limit) is not int or output_limit < 1:
                    raise ProtocolError(
                        "model adapter must expose a positive output token limit")
                request_output_tokens = min(output_limit, remaining - input_reservation)
                if context_output_limit is not None:
                    request_output_tokens = min(request_output_tokens, context_output_limit)
                if totals.pending_output_limit is not None:
                    raised_limit = totals.pending_output_limit
                    totals.pending_output_limit = None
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
                self._emit_budget_snapshot(
                    "request_prepared", token_reservation=token_reservation,
                    output_tokens=request_output_tokens)
            except Exception as exc:
                totals.status = RunStatus.MODEL_ERROR
                totals.error = f"model request token estimate failed: {type(exc).__name__}: {exc}"[:1000]
                totals.error_kind = "token_estimation"
                self._emit("runtime_error", category="budget", error=totals.error)
                totals.status, totals.error = self._persistence_override(totals.status, totals.error)
                return "break", request_output_tokens, token_reservation
        elif totals.pending_output_limit is not None:
            request_output_tokens = totals.pending_output_limit
            totals.pending_output_limit = None
        return "next", request_output_tokens, token_reservation

    def _invoke_model(self, request_messages: list[dict[str, Any]],
                      request_output_tokens: int | None,
                      token_reservation: int, totals: _RunTotals,
                      uses_request_context: bool,
                      tracks_request_budget: bool,
                      diagnostic_request: int | None = None,
                      apply_context_controls: bool = True,
                      ) -> tuple[str, ModelResponse | None]:
        """发出一次模型请求。返回 break 表示 attempt 预算已耗尽。"""
        contextual_complete = getattr(self.model, "complete_with_context", None)
        deps_call_model = getattr(getattr(self, "deps", None), "call_model", None)
        if uses_request_context:
            def _reserve():
                admitted = self.request_budget.reserve_attempt(token_reservation)
                self._emit_budget_snapshot(
                    "reserved" if admitted else "attempt_rejected",
                    attempt_number=(self.request_budget.attempts_used if admitted else None),
                    token_reservation=token_reservation,
                    reason="" if admitted else self.request_budget.exhausted_reason)
                return admitted

            reserve_attempt = _reserve if tracks_request_budget else None
            if not tracks_request_budget and not apply_context_controls:
                # Diagnostics alone may select the contextual adapter entry
                # point, but retain the legacy one-logical-request admission.
                if not self.request_budget.reserve_attempt():
                    self._emit_budget_snapshot(
                        "attempt_rejected", reason=self.request_budget.exhausted_reason)
                    totals.status = RunStatus.BUDGET_EXCEEDED
                    totals.error = "model request attempt budget exhausted"
                    self._emit("budget_exceeded", budget="request_attempts",
                               limit=self.request_budget.max_attempts,
                               used=self.request_budget.attempts_used)
                    totals.status, totals.error = self._persistence_override(
                        totals.status, totals.error)
                    return "break", None
                self._emit_budget_snapshot(
                    "reserved", attempt_number=self.request_budget.attempts_used,
                    token_reservation=0)
            assembler = IncrementalResponseAssembler(
                self._on_assembler_event, tool_specs=self.tool_specs)
            self._current_assembler = assembler
            self._discard_prestarted_tools("next_request")
            if self._skills:
                self._skills.request(request_messages, self._emit)
            try:
                model_call = deps_call_model if callable(deps_call_model) else contextual_complete
                response = model_call(
                    request_messages,
                    ModelRequestContext(
                        self.cancel_event if apply_context_controls else None,
                        reserve_attempt if tracks_request_budget else None,
                        self.deadline if apply_context_controls else None,
                        request_output_tokens if apply_context_controls else None,
                        capabilities=(getattr(self, "_model_capabilities", None)
                                      if apply_context_controls else None),
                        reasoning_effort=(getattr(self, "reasoning_effort", None)
                                          if apply_context_controls else None),
                        allow_tool_calls=True,
                        on_observation=self._model_observation_callback(diagnostic_request),
                        on_model_event=self._on_model_stream_event,
                        provider_cache_handle=getattr(
                            self, "_provider_cache_handle", None),
                    ),
                )
            except BaseException:
                # 请求失败（取消/断流/协议错）：本请求提前起跑的只读工具一律废弃。
                self._finish_draft("model_request_failed")
                self._discard_prestarted_tools("model_request_failed")
                self._current_assembler = None
                raise
            if isinstance(response, ModelResponse):
                try:
                    assembler.finish(response.finish_reason or "stop")
                except Exception:
                    pass
            self._current_assembler = None
        else:
            self._current_assembler = None
            if not self.request_budget.reserve_attempt():
                self._emit_budget_snapshot(
                    "attempt_rejected", reason=self.request_budget.exhausted_reason)
                totals.status = RunStatus.BUDGET_EXCEEDED
                totals.error = "model request attempt budget exhausted"
                self._emit("budget_exceeded", budget="request_attempts",
                           limit=self.request_budget.max_attempts,
                           used=self.request_budget.attempts_used)
                totals.status, totals.error = self._persistence_override(totals.status, totals.error)
                return "break", None
            self._emit_budget_snapshot(
                "reserved", attempt_number=self.request_budget.attempts_used,
                token_reservation=0)
            if self._skills:
                self._skills.request(request_messages, self._emit)
            complete_with_cancel = getattr(self.model, "complete_with_cancel", None)
            if callable(deps_call_model):
                response = deps_call_model(request_messages, None)
            else:
                response = (complete_with_cancel(request_messages, self.cancel_event)
                            if callable(complete_with_cancel) else
                            self.model.complete(request_messages))
        if not isinstance(response, ModelResponse):
            raise ProtocolError("model adapter must return ModelResponse")
        return "ok", response

    def _model_protocol_failure(self, exc: ProtocolError, attempts_before: int,
                                model_started_at: float, tracks: bool,
                                totals: _RunTotals) -> str:
        batch = exc if isinstance(exc, ToolBatchLimitError) else None
        inputs = batch.input_tokens if batch else None
        outputs = batch.output_tokens if batch else None
        self._settle_model_tokens(inputs, outputs)
        elapsed = totals.finish_model_call(model_started_at)
        attempts = (self.request_budget.attempts_used - attempts_before
                    if tracks else batch.request_attempts if batch else 1)
        totals.record_usage(attempts, inputs, outputs)
        decision = self._decide_with_diagnostics(
            ControlEvent.MODEL_PROTOCOL_ERROR,
            oversized_batch_repair=batch is not None and self.repair_oversized_batches,
            turn=totals.turns, max_turns=self.max_turns, needs_followup=batch is not None,
            targeted_recovery_used=bool(totals.rejected_batch_size))
        if batch:
            # 被拒回复没有可核验的缓存明细，不能只用其余轮次的分子。
            totals.cache_read_complete = False
            totals.retryable = False
            self._emit("model_batch_rejected", batch_size=batch.count,
                       batch_limit=MAX_CALLS_PER_RESPONSE, input_tokens=inputs,
                       output_tokens=outputs, request_attempts=attempts,
                       retry_planned=decision.action is NextAction.RETRY)
            if decision.action is NextAction.RETRY and not self._journal_error:
                totals.rejected_batch_size = batch.count
                totals.pending_terminal = (RunStatus.PROTOCOL_ERROR, str(batch), "protocol")
                return "continue"
        totals.status, totals.error = decision.status or RunStatus.PROTOCOL_ERROR, str(exc)
        totals.error_kind = "protocol"
        totals.retryable = False
        self._emit("runtime_error", category="protocol", error=totals.error,
                   duration_seconds=round(elapsed, 3))
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)
        return "break"

    def _model_context_limit_failure(self, exc: ModelRequestError,
                                     totals: _RunTotals) -> str:
        failure = self._compaction_failure(exc)
        decision = self._decide_with_diagnostics(
            ControlEvent.MODEL_CONTEXT_LIMIT,
            compaction_circuit_open=failure["stopped_status"] == RunStatus.BUDGET_EXCEEDED,
            targeted_recovery_used=self._overflow_recovery.targeted_recoveries > 0)
        if decision.action is NextAction.COMPACT_RETRY:
            try:
                self._overflow_recovery.begin_targeted_recovery()
            except CompactionError:
                pass
            else:
                totals.pending_terminal = (
                    RunStatus.MODEL_ERROR,
                    "context compaction could not complete within the turn budget",
                    "context_window",
                )
                return "continue"
        totals.status = failure["stopped_status"]
        totals.error = failure["error"]
        totals.error_kind = failure["error_kind"]
        totals.retryable = failure["retryable"]
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)
        return "break"

    def _model_request_failure(self, exc: ModelRequestError, attempts_before: int,
                               model_started_at: float, tracks: bool,
                               totals: _RunTotals) -> str:
        self._settle_model_tokens(exc.input_tokens, exc.output_tokens)
        elapsed = totals.finish_model_call(model_started_at)
        attempts = (self.request_budget.attempts_used - attempts_before
                    if tracks else exc.request_attempts)
        if not (attempts == 0 and exc.kind in {
                ModelErrorKind.BUDGET_EXCEEDED, ModelErrorKind.INVALID_REQUEST,
                ModelErrorKind.CONTEXT_LIMIT
        } and exc.input_tokens is None and exc.output_tokens is None):
            totals.record_usage(attempts, exc.input_tokens, exc.output_tokens)
            # 异常报告了输入量，却没有缓存明细，命中量无法确认。
            if exc.input_tokens is not None and exc.input_tokens > 0:
                totals.cache_read_complete = False
        if exc.kind == ModelErrorKind.CONTEXT_LIMIT:
            return self._model_context_limit_failure(exc, totals)
        stopped = self._stop_status()
        totals.error = str(exc)[:1000]
        totals.error_kind = exc.kind.value
        totals.retryable = exc.retryable
        transient = exc.kind in (ModelErrorKind.TIMEOUT, ModelErrorKind.CONNECTION,
                                 ModelErrorKind.RATE_LIMIT)
        # D5：连续瞬态失败计数；是否切 fallback、是否重试由 control 决策表给出。
        self._runtime_conn_streak = self._runtime_conn_streak + 1 if transient else 0
        retries_left = (
                        self._runtime_retry_streak < self._max_transient_retries
                        and (exc.kind is ModelErrorKind.RATE_LIMIT
                             or (transient and self._fallback_model is None)))
        retry_permitted = retries_left or (
            self._fallback_model is not None
            and not getattr(self, "_fallback_used", False))
        quota_fallback = exc.kind is ModelErrorKind.QUOTA_EXHAUSTED and retry_permitted
        decision = self._decide_with_diagnostics(
            ControlEvent.MODEL_CONNECTION_FAILURE if transient or quota_fallback
            else ControlEvent.MODEL_OTHER_ERROR,
            connection_streak=1 if quota_fallback else self._runtime_conn_streak,
            fallback_threshold=1 if quota_fallback else self._fallback_threshold,
            fallback_available=self._fallback_model is not None,
            retry_permitted=retry_permitted,
            model_budget_exhausted=(exc.kind == ModelErrorKind.BUDGET_EXCEEDED))
        if decision.action is NextAction.SWITCH_FALLBACK:
            totals.pending_terminal = (RunStatus.MODEL_ERROR, totals.error, totals.error_kind)
            self.model, self._runtime_conn_streak = self._fallback_model, 0
            self.deps = self.deps.with_model(self.model)
            self._apply_model_window(*runtime_model_window(
                self.model, self._explicit_context_window, None))
            self._runtime_retry_streak = 0
            self._fallback_used = True
            self._emit("model_fallback", reason="quota_exhausted" if quota_fallback else "connection_failures",
                       threshold=1 if quota_fallback else self._fallback_threshold, error_kind=totals.error_kind,
                       context_window_tokens=self.context_window_tokens,
                       compact_budget_tokens=self.compact_budget_tokens)
            return "continue"
        if decision.action is NextAction.RETRY:
            totals.pending_terminal = (RunStatus.MODEL_ERROR, totals.error, totals.error_kind)
            self._runtime_retry_streak += 1
            delay = _model_retry_delay(exc, self._runtime_retry_streak,
                                       self.deadline)
            if self._diagnostics_enabled:
                with self._diagnostic_request_lock:
                    request_number = self._diagnostic_request_count
                self._emit_diagnostic(
                    "model_retry", scope="kernel", request=request_number,
                    attempt=request_number, next_attempt=request_number + 1,
                    retries_remaining=max(
                        0, self._max_transient_retries - self._runtime_retry_streak),
                    delay_seconds=delay, error_category=totals.error_kind)
            if delay > 0:
                time.sleep(delay)
            return "continue"
        # 终态归类由 control 决策表给出；loop 只传事实，不再按错误 kind
        # 覆盖 status。事件 kind 选择仍按最终 status，保持既有文案。
        totals.status = stopped or decision.status or RunStatus.MODEL_ERROR
        if stopped is not None:
            self._emit("run_stopped", reason=totals.status.value, phase="model",
                       error_kind=totals.error_kind, error=totals.error,
                       duration_seconds=round(elapsed, 3))
        else:
            budget_reason = self.request_budget.exhausted_reason or "model_requests"
            budget_limit = (self.request_budget.max_tokens
                            if budget_reason == "model_tokens"
                            else self.request_budget.max_attempts)
            budget_used = (self.request_budget.tokens_used
                           if budget_reason == "model_tokens"
                           else self.request_budget.attempts_used)
            self._emit("budget_exceeded" if totals.status == RunStatus.BUDGET_EXCEEDED
                       else "runtime_error", category="model", error_kind=totals.error_kind,
                       retryable=totals.retryable, status_code=exc.status_code, error=totals.error,
                       request_attempts=attempts, input_tokens=exc.input_tokens,
                       output_tokens=exc.output_tokens,
                       duration_seconds=round(elapsed, 3),
                       budget=budget_reason, limit=budget_limit, used=budget_used)
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)
        return "break"

    def _model_unexpected_failure(self, exc: Exception, attempts_before: int,
                                  model_started_at: float, tracks: bool,
                                  totals: _RunTotals) -> str:
        self._settle_model_tokens(None, None)
        elapsed = totals.finish_model_call(model_started_at)
        attempts = (self.request_budget.attempts_used - attempts_before
                    if tracks else 1)
        totals.record_usage(attempts, None, None)
        stopped = self._stop_status()
        if stopped is not None:
            totals.status = stopped
            totals.error = f"model request stopped before returning: {type(exc).__name__}: {exc}"[:1000]
            self._emit("run_stopped", reason=totals.status.value, phase="model",
                       duration_seconds=round(elapsed, 3))
        else:
            decision = self._decide_with_diagnostics(ControlEvent.MODEL_OTHER_ERROR)
            totals.status, totals.error = decision.status or RunStatus.MODEL_ERROR, f"{type(exc).__name__}: {exc}"[:1000]
            totals.error_kind = "unknown"
            totals.retryable = False
            self._emit("runtime_error", category="model", error=totals.error,
                       duration_seconds=round(elapsed, 3))
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)
        return "break"

    def _request_model_turn(self, request_messages: list[dict[str, Any]],
                             request_output_tokens: int | None,
                             token_reservation: int,
                             totals: _RunTotals) -> tuple[str, ModelResponse | None, float, int]:
        """一次模型请求及其失败归因。

        返回 (action, response)：reply 表示拿到完整响应，continue 表示本轮
        结束、下一轮重试，break 表示以当前 totals 终态退出。方法内部只写
        totals 与事件，不构造 RunResult。
        """
        diagnostic_request = self._diagnostic_model_request_started("primary")
        attempts_before = self.request_budget.attempts_used
        model_started_at = time.monotonic()
        self._phase = "model_stream"
        contextual_complete = getattr(self.model, "complete_with_context", None)
        apply_context_controls = (
            self.request_budget.max_attempts is not None
            or self.request_budget.max_tokens is not None
            or self.context_window_tokens is not None
            or self.deadline is not None)
        # Stream delivery is independent of diagnostic telemetry.
        uses_request_context = callable(contextual_complete)
        tracks_request_budget = (uses_request_context
                                and (self.request_budget.max_attempts is not None
                                     or self.request_budget.max_tokens is not None))
        try:
            model_span = self._push_span(
                "model_request",
                attributes={"turn": getattr(totals, "turns", 0),
                            "attempt": attempts_before + 1})
            try:
                action, response = self._invoke_model(
                    request_messages, request_output_tokens, token_reservation,
                    totals, uses_request_context, tracks_request_budget,
                    diagnostic_request=diagnostic_request,
                    apply_context_controls=apply_context_controls)
            except BaseException as exc:
                self._pop_span(model_span, status="error",
                               error=f"{type(exc).__name__}: {exc}"[:300])
                raise
            if action != "ok":
                self._pop_span(model_span, status="error", error=str(action))
                self._diagnostic_model_request_finished(
                    diagnostic_request, "rejected", "budget_exceeded")
                return action, None, 0.0, 0
            self._pop_span(model_span)
        except ProtocolError as exc:
            action = self._model_protocol_failure(
                exc, attempts_before, model_started_at,
                tracks_request_budget, totals)
            self._diagnostic_model_request_finished(
                diagnostic_request, "failed", "protocol")
            return action, None, 0.0, 0
        except ModelRequestError as exc:
            action = self._model_request_failure(
                exc, attempts_before, model_started_at,
                tracks_request_budget, totals)
            self._diagnostic_model_request_finished(
                diagnostic_request, "failed", exc.kind.value)
            return action, None, 0.0, 0
        except Exception as exc:
            action = self._model_unexpected_failure(
                exc, attempts_before, model_started_at,
                tracks_request_budget, totals)
            self._diagnostic_model_request_finished(
                diagnostic_request, "failed", type(exc).__name__)
            return action, None, 0.0, 0

        # 模型已成功返回完整响应：此前的重试残留不再代表终态。
        # 错误字段必须一并清除，否则 COMPLETED 会带着上一轮的失败文本。
        self._phase = ""
        totals.pending_terminal = None
        totals.rejected_batch_size = 0
        totals.error = ""
        totals.error_kind = ""
        totals.retryable = None
        self.lifecycle.transition(LifecycleState.MODEL_STREAMING)
        self.lifecycle.transition(LifecycleState.RESPONSE_COMMITTED)
        model_elapsed = totals.finish_model_call(model_started_at, response)
        self._settle_model_tokens(response.input_tokens, response.output_tokens)
        attempts = (self.request_budget.attempts_used - attempts_before
                    if tracks_request_budget else response.request_attempts)
        totals.record_usage(attempts, response.input_tokens, response.output_tokens)
        totals.record_cache_usage(response)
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
        self._runtime_retry_streak = 0
        self._diagnostic_model_request_finished(
            diagnostic_request, "completed")
        return "reply", response, model_elapsed, attempts

    def _apply_micro_compact(self, request_messages: list[dict[str, Any]]
                             ) -> tuple[list[dict[str, Any]], bool,
                                        dict[str, Any] | None]:
        """轻量压缩按体量触发：历史小于阈值时保留全部工具结果（防失忆、
        保前缀缓存），超过阈值才清空旧工具结果内容。
        """
        micro_compacted = False
        micro_meta: dict[str, Any] | None = None
        if not (_micro_over_threshold(self, request_messages)
                or _micro_idle_expired(self)):
            return request_messages, micro_compacted, micro_meta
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
        return request_messages, micro_compacted, micro_meta

    def _apply_context_window(self, request_messages: list[dict[str, Any]],
                              micro_compacted: bool) -> _TurnContext:
        """上下文窗口适配。返回 stopped 时调用方直接采用其中终态。"""
        if self.context_window_tokens is None:
            if self._skills:
                request_messages = self._skills.with_skills(request_messages)
            return _TurnContext(request_messages=request_messages,
                                compacted=micro_compacted)
        prepared = self._prepare_context_window(request_messages, micro_compacted)
        if prepared.get("stopped_status") is not None:
            stop_status = prepared["stopped_status"]
            stop_error = prepared["error"]
            stop_kind = prepared.get("error_kind", "")
            if stop_kind == "context_window":
                self._emit("context_window_exceeded",
                           limit=self.context_window_tokens,
                           estimated_request_tokens=prepared.get("estimate"),
                           grade=prepared.get("window_grade"))
            stop_status, stop_error = self._persistence_override(
                stop_status, stop_error)
            return _TurnContext(
                request_messages=request_messages, stopped=True,
                status=stop_status, error=stop_error, error_kind=stop_kind,
                retryable=prepared.get("retryable"),
                retryable_set="retryable" in prepared)
        request_messages = prepared["messages"]
        compacted = prepared["compacted"]
        # 压缩结果必须回写会话历史。只改本次请求副本的话，下一轮又从
        # 原始历史重建，越线后还会被 rapid-refill 护栏抑制 auto，
        # 表现为「压过一次就再也压不动」并直接撞端点上下文上限。
        if compacted:
            # Notes and world-state views belong to the current request only.
            self.messages = [dict(item) for item in prepared["history_messages"]]
        return _TurnContext(
            request_messages=request_messages,
            context_output_limit=prepared["output_limit"],
            compacted=compacted,
            context_event_payload=prepared["event"])

    def _prepare_turn_context(self, request_messages: list[dict[str, Any]],
                              original_shape: Mapping[str, Any],
                              calls_seen: list[ToolCall],
                              results_seen: list[ToolResult],
                              totals: _RunTotals) -> _TurnContext:
        """轮次前置：轻量压缩、上下文窗口适配、压缩事件与摘要落盘。

        输入本轮请求副本；返回实际要发送的消息与输出上限。窗口适配
        失败时返回 stopped，由 _run 采用终态并退出。副作用：可能回写
        self.messages、发 model_started/context_compacted 事件、累加
        totals.turns 与 totals.compaction_count。
        """
        request_messages, micro_compacted, micro_meta = self._apply_micro_compact(
            request_messages)
        self._turn_id = self._uuid_factory()
        window = self._apply_context_window(request_messages, micro_compacted)
        if window.stopped:
            return window
        request_messages = window.request_messages
        compacted = window.compacted
        context_output_limit = window.context_output_limit
        context_event_payload = window.context_event_payload
        if totals.rejected_batch_size:
            # 反馈只进入重试请求。拒绝的工具和参数不进入历史，也不会被部分执行。
            note = (f"The previous reply requested {totals.rejected_batch_size} tool calls. "
                    f"None were executed. Use at most {MAX_CALLS_PER_RESPONSE} calls per reply, "
                    "then check the results before continuing.")
            request_messages = [*request_messages, {"role": "system", "content": note}]
            if self.context_window_tokens is not None:
                context_output_limit, estimate = _context_output_limit(
                    self.model, request_messages, self.context_window_tokens)
                if context_output_limit < 1:
                    self._emit("context_window_exceeded", limit=self.context_window_tokens,
                               estimated_request_tokens=estimate)
                    return _TurnContext(request_messages, stopped=True,
                                        status=RunStatus.BUDGET_EXCEEDED,
                                        error="batch feedback exceeds the model context window",
                                        error_kind="context_window")
        if self._skills:
            self._skills.compacted = bool(compacted or micro_compacted)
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
        totals.turns += 1
        # 崩溃兜底路径读不到局部变量，用实例属性留一份进度。
        self._turns_seen = totals.turns
        # 触发点①：每 10 轮落一次 checkpoint；失败由辅助方法留痕，不中断 run。
        if totals.turns % CHECKPOINT_TURN_INTERVAL == 0:
            self._save_checkpoint("turn_interval", totals.turns,
                                  unfinished_calls=_unfinished_ids(calls_seen, results_seen))
        self._emit(
            "model_started", turn=totals.turns,
            message_count=request_shape["message_count"],
            message_chars=request_shape["message_chars"],
            role_counts=request_shape["role_counts"],
            tool_result_count=request_shape["tool_result_count"],
            tool_result_chars=request_shape["tool_result_chars"],
            system_sha256=request_shape["system_sha256"],
            estimated_request_tokens=request_estimate,
            context_window_tokens=self.context_window_tokens,
            output_token_limit=(output_limit_probe
                                if type(output_limit_probe) is int else None),
            micro_compacted=micro_compacted,
            compacted=compacted,
            **(getattr(self, "_handoff_event_fields", {}) or {}))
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
            compaction_payload["compact_budget_tokens"] = self.compact_budget_tokens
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
            totals.compaction_count += 1
            # C2：把带折叠区间的压缩摘要落盘为 summary 消息；失败不中断 run。
            self._persist_summary_message(request_messages, context_event_payload)
        return _TurnContext(request_messages=request_messages,
                            context_output_limit=context_output_limit)

    def _finish_run(self, totals: _RunTotals, calls_seen: list[ToolCall],
                    results_seen: list[ToolResult], run_started_at: float,
                    journal_started: bool) -> RunResult:
        """Loop-exit收口：终态兜底、run_summary、journal 与生命周期收尾。

        职责：轮次用尽后的 pending_terminal 采用、TURN_LIMIT 判定、
        统计汇总事件、finish_run 落库、关闭生命周期并构造 RunResult。
        不负责轮次内的任何分支。
        """
        # 循环因轮次用尽正常退出时，循环内没有收口点；这里补最后一次检查。
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)
        if totals.status == RunStatus.COMPLETED and totals.pending_terminal is not None:
            # 循环因轮次用尽退出，且最后一次动作是重试/截断：以它为准，
            # 不得把未完成的工作报成 COMPLETED。
            totals.status, totals.error, totals.error_kind = totals.pending_terminal
        if (totals.status is RunStatus.COMPLETED
                and self.request_budget.max_tokens is not None
                and self.request_budget.tokens_used > self.request_budget.max_tokens):
            # Provider 可能忽略 max_output_tokens 并返回超额用量。保留真实
            # 账面值，但禁止把超额请求包装成成功完成。
            totals.status = RunStatus.BUDGET_EXCEEDED
            totals.error = "model token budget exceeded by provider usage"
            totals.error_kind = "budget"
            self._emit(
                "budget_exceeded", budget="model_tokens",
                limit=self.request_budget.max_tokens,
                used=self.request_budget.tokens_used,
            )
        if totals.status == RunStatus.COMPLETED:
            self._apply_turn_limit(totals)
        run_seconds = max(0.0, time.monotonic() - run_started_at)
        usage = self._usage_payload(totals, calls_seen, run_seconds)
        self._turn_id = ""
        self._emit_budget_snapshot("final")
        self._emit_diagnostics_summary()
        self._emit_run_summary(totals, usage)
        if journal_started:
            self._journal_run_finished = self._journal_finish_run(
                totals, calls_seen, results_seen, usage)
        self._close_lifecycle(totals.status)
        self._run_lifecycle_hooks(totals.status, totals.error, totals.error_kind, totals.turns)
        try:
            status_text = getattr(totals.status, "value", totals.status)
            self.hooks.call("session_end", SessionEndHookContext(
                self.session_id, self.run_id, str(status_text),
                str(totals.error or ""), totals.turns))
        except Exception:
            pass
        if totals.status is RunStatus.COMPLETED:
            try:
                self.hooks.call("task_completed", TaskCompletedHookContext(
                    self.session_id, self.run_id, "completed", totals.turns))
            except Exception:
                pass
        return RunResult(
            totals.status, self.messages, totals.turns, tuple(calls_seen), tuple(results_seen), totals.error,
            run_id=self.run_id, error_kind=totals.error_kind, retryable=totals.retryable,
            request_attempts=totals.request_attempts,
            max_request_attempts=self.request_budget.max_attempts,
            max_model_tokens=self.request_budget.max_tokens,
            accounted_model_tokens=(self.request_budget.tokens_used
                                    if self.request_budget.max_tokens is not None else None),
            input_tokens=totals.input_tokens if totals.input_usage_complete else None,
            output_tokens=totals.output_tokens if totals.output_usage_complete else None,
            usage_complete=totals.input_usage_complete and totals.output_usage_complete,
        )

    def _apply_turn_limit(self, totals: _RunTotals) -> None:
        """轮次用尽时把 COMPLETED 归因为 MAX_TURNS（若仍有未完成工具批）。"""
        decision = self._decide_with_diagnostics(
            ControlEvent.TURN_LIMIT,
            turn=totals.turns, max_turns=self.max_turns,
            needs_followup=totals.needs_followup)
        if decision.status is not RunStatus.MAX_TURNS:
            return
        totals.status = RunStatus.MAX_TURNS
        totals.error = decision.reason or "model turn limit reached after tools completed"
        self._emit("turn_limit", limit=self.max_turns)
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)

    def _usage_payload(self, totals: _RunTotals, calls_seen: list[ToolCall],
                       run_seconds: float) -> dict[str, Any]:
        """run_summary 与 finish_run 共用的派生统计（口径必须一致）。"""
        cache_read_value = (totals.cache_read_tokens
                            if totals.cache_read_complete and totals.cache_read_reports
                            and totals.input_usage_complete else None)
        cache_hit_rate = (round(cache_read_value / totals.input_tokens, 4)
                          if cache_read_value is not None and totals.input_tokens > 0
                          and cache_read_value <= totals.input_tokens else None)
        return {
            "tool_calls": len(calls_seen),
            "cache_read_tokens": cache_read_value,
            "cache_hit_rate": cache_hit_rate,
            "usage_complete": (totals.input_usage_complete
                               and totals.output_usage_complete),
            "duration_seconds": round(run_seconds, 3),
            "model_seconds": round(totals.model_seconds, 3),
            "tool_seconds": round(self._tool_seconds, 3),
            "model_calls": totals.model_calls,
            "compactions": totals.compaction_count,
        }

    def _emit_run_summary(self, totals: _RunTotals, usage: Mapping[str, Any]) -> None:
        ttft = (round(sum(totals.ttft_samples) / len(totals.ttft_samples), 3)
                if totals.ttft_samples else None)
        self._emit(
            "run_summary", status=totals.status.value, stop_reason=totals.error,
            error_kind=totals.error_kind, retryable=totals.retryable,
            turns=totals.turns, request_attempts=totals.request_attempts,
            input_tokens=(totals.input_tokens if totals.input_usage_complete else None),
            output_tokens=(totals.output_tokens if totals.output_usage_complete else None),
            ttft_seconds_avg=ttft, **usage)

    def _journal_finish_run(self, totals: _RunTotals, calls_seen: list[ToolCall],
                            results_seen: list[ToolResult],
                            usage: Mapping[str, Any]) -> bool:
        # 批量缓冲在 finish_run 前落库；关键事件已在 _emit 直写，此处只刷非关键。
        self._flush_event_buffer()
        # 触发点④：finish_run 之前落最后一次 checkpoint，供下次启动按 E2 顺序恢复。
        self._save_checkpoint("before_finish", totals.turns,
                              unfinished_calls=_unfinished_ids(calls_seen, results_seen))
        totals.status, totals.error = self._persistence_override(totals.status, totals.error)
        # checkpoint_saved 在此前 flush 后发出，须在 finish_run 结束写入前落盘。
        self._flush_event_buffer()
        try:
            self.journal.finish_run(
                self.session_id, self.run_id, totals.status.value,
                {"turns": totals.turns, "error": totals.error,
                 "error_kind": totals.error_kind, "retryable": totals.retryable,
                 "request_attempts": totals.request_attempts,
                 "max_request_attempts": self.request_budget.max_attempts,
                 "max_model_tokens": self.request_budget.max_tokens,
                 "accounted_model_tokens": (self.request_budget.tokens_used
                                             if self.request_budget.max_tokens is not None
                                             else None),
                 "input_tokens": (totals.input_tokens
                                  if totals.input_usage_complete else None),
                 "output_tokens": (totals.output_tokens
                                   if totals.output_usage_complete else None),
                 **usage},
            )
            return True
        except Exception as exc:
            totals.status = RunStatus.PERSISTENCE_ERROR
            totals.error = f"runtime journal failed while finishing: {type(exc).__name__}: {exc}"[:1000]
            return False

    def _finish_text_turn(self, intent, response, status, error, error_kind,
                          totals: _RunTotals, results: list[ToolResult]
                          ) -> tuple[NextAction, RunStatus, str, str]:
        """无工具调用响应的归因与收尾。

        职责：BLOCKED / INCOMPLETE / TEXT / EMPTY 四态判定、before_stop 询问与
        回注、after_response 观察钩子、journal 收口。
        返回：(action, status, error, error_kind)；action 为 "continue" 时调用方
        必须进入下一轮，STOP 时结束本次 run。
        易误解点：本方法不改 needs_followup，也不发 run_summary；那些由 _run 负责。
        """
        turns = totals.turns
        if intent.kind is ResponseIntent.BLOCKED:
            status, error = RunStatus.BLOCKED, intent.reason
            self._emit("model_blocked", text=response.text[:1000],
                       finish_reason=response.finish_reason,
                       error_kind=error_kind)
        elif intent.kind is ResponseIntent.INCOMPLETE:
            status, error = RunStatus.INCOMPLETE, intent.reason
        elif intent.kind is ResponseIntent.TEXT:
            status = self._stop_status() or RunStatus.COMPLETED
            if status != RunStatus.COMPLETED:
                error = "run cancelled after the model response completed"
            else:
                decision = self._ask_stop_hook(status, error, error_kind, turns)
                if self._evidence is not None and not _stop_hook_blocks(decision):
                    self._evidence.last = self.answer_text
                    self.evidence_errors = self._evidence.audit()
                    decision = self._evidence.check_answer(self.evidence_errors)
                    if self.evidence_errors and decision is None:
                        status = RunStatus.STOP_HOOK_PREVENTED
                        error = "unverified evidence: " + ", ".join(self.evidence_errors[:6])
                        error_kind = "stop_hook_prevented"
                # 钩子和审查可能耗时。发布答案或回注之前再检查取消与截止时间。
                stopped = self._stop_status()
                if stopped is not None:
                    status, error, error_kind = stopped, "run stopped during review", ""
                elif _stop_hook_blocks(decision):
                    feedback = _stop_hook_feedback(decision)
                    if ((self.max_turns == 0 or turns < self.max_turns)
                            and totals.allow_review(feedback, self.answer_text, results,
                                                    self._max_stop_reinjections)):
                        self._append(({"role": "user", "content": feedback},))
                        self._emit("stop_hook_reinject", reason=feedback)
                        self.lifecycle.transition(LifecycleState.PAUSED)
                        return NextAction.CONTINUE, status, error, error_kind
                    status = RunStatus.STOP_HOOK_PREVENTED
                    error = feedback
                    error_kind = "stop_hook_prevented"
            if status == RunStatus.COMPLETED:
                self._emit("answer", text=_preview(self.answer_text, ANSWER_PREVIEW))
                if self._skills:
                    self._skills.evaluate(self._emit, answer=self.answer_text)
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
        return NextAction.STOP, status, error, error_kind

    def _run_tool_batch(self, calls, calls_seen, results_seen,
                         invocation_ids, status, error, error_kind, turns,
                         unfinished_ids
                         ) -> tuple[NextAction, RunStatus, str, str, bool]:
        """执行一批工具调用并收口，返回 (action, status, error, error_kind, needs_followup)。

        职责：生命周期推进、工具执行、journal 落账、结果格式化、checkpoint、
        after_results 钩子、对账/审批终态判定。
        返回：action 为 CONTINUE 时调用方进入下一轮，STOP 时结束本次 run。
        易误解点：本方法会原地扩展 calls_seen/results_seen/invocation_ids；
        unfinished_ids 是 _run 的局部闭包，必须在调用时传入。
        """
        # 提前返回路径也要能带上该标志；只有完整执行完工具批才置 True。
        needs_followup = False
        self.lifecycle.transition(LifecycleState.TOOLS_PENDING)
        self.lifecycle.transition(LifecycleState.TOOLS_RUNNING)
        self._phase = "tool_batch"
        calls_seen.extend(calls)
        invocation_ids.update(call.id for call in calls)
        for call in calls:
            self._emit("tool_started", call_id=call.id, name=call.name,
                       ordinal=call.ordinal,
                       arguments=_preview_arguments(call.arguments))
        if self._journal_error:
            hook_status, hook_error = self._persistence_override(status, error)
            self._post_tool_batch_hook(
                calls, (), turns, "journal_failed", hook_status, hook_error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        action, status, error, results = self._execute_tool_batch(
            calls, results_seen, status, error)
        self._phase = ""
        self._discard_prestarted_tools("tool_batch_completed")
        if action == "break":
            self._post_tool_batch_hook(
                calls, results, turns,
                self._tool_execution_hook_outcome(results), status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        action, status, error, result_messages = self._format_and_commit_results(
            results, status, error)
        if action == "break":
            self._post_tool_batch_hook(
                calls, results, turns,
                "commit_failed" if self._journal_error else "format_failed",
                status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        self._append(result_messages)
        self._post_tool_batch_hook(calls, results, turns, "completed", status, error)
        self._emit("tool_batch_summary", **batch_payload(results))
        apply_modifiers = getattr(self, "_apply_tool_context_modifiers", None)
        if callable(apply_modifiers):
            modifier_messages = apply_modifiers(calls, results)
            if modifier_messages:
                self._append(modifier_messages)
        # 工具结果边界：回填后、下一次模型请求前做检查点/收尾/预算阈值/
        # 打断判定；与轮首共用同一套检查函数。
        self._check_tool_result_boundary(turns)
        # 触发点③：工具批完成后落盘，位置已由消息落账事务先行持久化。
        self._save_checkpoint("tool_batch", turns,
                              unfinished_calls=unfinished_ids())
        action, status, error = self._after_results_hook(status, error)
        if action == "break":
            return NextAction.STOP, status, error, error_kind, needs_followup
        needs_followup = True
        return self._tool_batch_terminal(
            calls, results, turns, unfinished_ids, status, error, error_kind,
            needs_followup)

    def _execute_tool_batch(self, calls, results_seen, status, error
                            ) -> tuple[str, RunStatus, str, list[ToolResult]]:
        """执行一批工具调用并记 journal/事件；返回 break 时 status 已收口。"""
        if self.journal is not None:
            try:
                self.journal.start_tool_calls(self.run_id, calls)
            except Exception as exc:
                self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                status, error = self._persistence_override(status, error)
                return "break", status, error, []
        results = self._execute_calls(calls)
        self._tool_seconds += sum(
            self._tool_timings.get(result.call_id, 0.0) for result in results)
        self.lifecycle.transition(LifecycleState.RESULTS_COMMITTED)
        results_seen.extend(results)
        if self.journal is not None:
            finish_error = None
            for result in results:
                try:
                    self.journal.finish_tool_call(self.run_id, result)
                except Exception as exc:
                    if finish_error is None:
                        finish_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
            if finish_error is not None:
                self._journal_error = finish_error
                status, error = self._persistence_override(status, error)
                return "break", status, error, results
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
            if self._skills:
                self._skills.tool_result(result, self._emit)
        if self._journal_error:
            return "break", status, error, results
        return "continue", status, error, results

    def _format_and_commit_results(self, results: list[ToolResult],
                                   status: RunStatus, error: str
                                   ) -> tuple[str, RunStatus, str, list[Any]]:
        """格式化工具结果并提交到 journal，返回待追加的 result 消息。"""
        try:
            result_messages = self.model.format_tool_results(results)
            if any(not isinstance(item, Mapping) for item in result_messages):
                raise ProtocolError("tool result adapter must return message objects")
        except Exception as exc:
            decision = self._decide_with_diagnostics(ControlEvent.MODEL_PROTOCOL_ERROR)
            status, error = decision.status or RunStatus.PROTOCOL_ERROR, f"tool result formatting failed: {exc}"[:1000]
            self._emit("runtime_error", category="protocol", error=error)
            status, error = self._persistence_override(status, error)
            return "break", status, error, []
        if self.journal is not None:
            try:
                self.journal.commit_tool_results(self.session_id, self.run_id,
                                                 results, result_messages)
            except Exception as exc:
                self._journal_error = (f"runtime journal failed: {type(exc).__name__}: {exc}")[:1000]
                status, error = self._persistence_override(status, error)
                return "break", status, error, []
        return "continue", status, error, result_messages

    def _after_results_hook(self, status: RunStatus,
                            error: str) -> tuple[str, RunStatus, str]:
        try:
            self.hooks.call("after_results", self.messages)
        except Exception as exc:
            status, error = RunStatus.RUNTIME_ERROR, f"after-results hook failed: {exc}"[:1000]
            self._emit("runtime_error", category="hook", error=error)
            status, error = self._persistence_override(status, error)
            return "break", status, error
        return "continue", status, error

    def _tool_batch_terminal(self, calls: Sequence[ToolCall],
                             results: list[ToolResult], turns: int,
                             unfinished_ids, status: RunStatus, error: str,
                             error_kind: str, needs_followup: bool
                             ) -> tuple[NextAction, RunStatus, str, str, bool]:
        """工具批完成后的终态判定：对账、审批持久化失败、等待审批、停止。"""
        unknown_ids = [r.call_id for r in results if r.side_effect_unknown]
        approval_ids = [r.call_id for r in results if r.status == "approval_required"]
        failed_approval_records = [r for r in results if r.status == "not_started"
            and r.error.startswith("approval request persistence failed:")]
        repeated = self._repeated_failing_call(calls, results)
        arbitration_available = (
            repeated is not None
            and self._intent_arbitrator is not None
            and self._arbitration_count < self._max_arbitrations)
        facts = dict(
            side_effect_unknown=bool(unknown_ids),
            approval_required=bool(approval_ids),
            approval_persist_failed=bool(failed_approval_records),
            repeated_failing_call=repeated is not None,
            arbitration_available=arbitration_available,
            turn=turns, max_turns=self.max_turns, needs_followup=needs_followup)
        decision = self._decide_with_diagnostics(ControlEvent.TOOLS_COMPLETED,
                                                 **facts)
        if decision.status is RunStatus.NEEDS_RECONCILIATION:
            status, error = RunStatus.NEEDS_RECONCILIATION, "one or more tool side effects have an unknown outcome"
            self._emit("needs_reconciliation", calls=unknown_ids)
            status, error = self._persistence_override(status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        if decision.status is RunStatus.PERSISTENCE_ERROR:
            if failed_approval_records:
                status, error = (RunStatus.PERSISTENCE_ERROR,
                                 failed_approval_records[0].error)
                self._emit("runtime_error", category="approval", error=error)
            else:
                status, error = RunStatus.PERSISTENCE_ERROR, decision.reason or error
            status, error = self._persistence_override(status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        if decision.status is RunStatus.WAITING_APPROVAL:
            status, error = RunStatus.WAITING_APPROVAL, "one or more tool calls require explicit authorization"
            # 触发点②：进入审批等待前落盘，待审批 id 一并记入 checkpoint。
            self._save_checkpoint("before_approval", turns,
                                  unfinished_calls=unfinished_ids(),
                                  pending_approvals=approval_ids)
            self._emit("run_waiting_approval", calls=approval_ids)
            status, error = self._persistence_override(status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        # Global rules (journal failure, deadline, cancellation, request budget)
        # outrank every tool-specific outcome, including the repeat guard.
        if decision.status is not None and decision.status is not RunStatus.RUNTIME_ERROR:
            status = decision.status
            error = decision.reason or error
            status, error = self._persistence_override(status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        # Only a repeat that survived every higher-priority table rule may call
        # the domain judge. A judge that declines or raises then falls through
        # to the original repeat terminal below.
        if decision.action is NextAction.ARBITRATE:
            plan = self._prepare_arbitration(repeated)
            if plan is not None:
                return self._ask_direction(plan, status, error, error_kind,
                                           needs_followup)
        if repeated is not None:
            status, error = RunStatus.RUNTIME_ERROR, _repeated_failure_message(repeated)
            self._emit("runtime_error", category="tool", error=error)
            status, error = self._persistence_override(status, error)
            return NextAction.STOP, status, error, error_kind, needs_followup
        status = self._stop_status() or RunStatus.COMPLETED
        if status != RunStatus.COMPLETED:
            return NextAction.STOP, status, error, error_kind, needs_followup
        return NextAction.CONTINUE, status, error, error_kind, needs_followup

    def _prepare_arbitration(self, failure: ArbitrationEvidence | None
                             ) -> ArbitrationPlan | None:
        """Ask the domain judge whether this repeat may become a question.

        前置：failure 非空表示内核已经判定这次重复失败会终结本次运行。
        返回：领域给出问题时的仲裁计划；预算用尽或领域判定不可恢复时返回 None。
        易误解点：内核不判断"是不是歧义"，只负责预算与记账。
        """
        if failure is None or self._intent_arbitrator is None:
            return None
        attempt = self._arbitration_count + 1
        return plan_arbitration(self._intent_arbitrator, failure, attempt=attempt,
                                attempts_allowed=self._max_arbitrations)

    def _ask_direction(self, plan: ArbitrationPlan, status: RunStatus, error: str,
                       error_kind: str, needs_followup: bool
                       ) -> tuple[NextAction, RunStatus, str, str, bool]:
        """Put the domain's question back to the model and keep the run going."""
        self._arbitration_count += 1
        self._append(({"role": "user", "content": plan.message},))
        self._emit("intent_arbitration", trigger=plan.evidence.trigger.value,
                   tool=plan.evidence.tool_name, status=plan.evidence.status,
                   attempt=plan.attempt,
                   attempts_allowed=plan.attempts_allowed,
                   error=plan.evidence.error[:500])
        self.lifecycle.transition(LifecycleState.PAUSED)
        return NextAction.CONTINUE, status, error, error_kind, needs_followup

    def _repeated_failing_call(self, calls: Sequence[ToolCall],
                               results: list[ToolResult]
                               ) -> ArbitrationEvidence | None:
        """Bound deterministic refusals and exact execution-failure repeats.

        A completed file write can change the result of a check. Only a
        nonzero exit with a previously unseen diagnostic after such a write
        is new evidence. Rejections never qualify for this exception.
        Unknown-tool and policy rejections share their normal buckets;
        a refusal bucket admits at most
        MAX_DISTINCT_FAILED_ARGUMENTS_PER_TOOL distinct argument sets in this
        run. Execution failures are different: a failing command or missing
        file may succeed with different arguments, so those results are cached
        for repeats and never count toward the variant cap.
        Infrastructure failures (``not_started``) and unknown effects are not
        cached; unknown effects still take reconciliation priority.

        Returns the evidence of the repeat that would end the run, or None.
        The evidence carries no question text: a domain judge reads it and
        decides whether the run may ask the model for a new direction.
        """
        arguments_by_id = {call.id: call.arguments for call in calls}
        for result in results:
            if result.status == "completed" and not result.side_effect_unknown and not result.error:
                spec = self.tool_specs.get(result.name)
                if (spec and spec.effect == ToolEffect.WRITE and "filesystem.write" in spec.capabilities
                        and not spec.read_only and result.exit_code in (None, 0)):
                    self._file_revision += 1
                continue
            if result.status not in {"rejected", "failed"}:
                continue
            if result.side_effect_unknown:
                continue
            error = result.error or result.status
            if (result.status == "rejected"
                    and error.startswith("Error: unknown tool ")):
                failure_name = _UNKNOWN_TOOL_FAILURE_BUCKET
            else:
                failure_name = ("tool", result.name)
            key = (failure_name,
                   _call_arguments_key(arguments_by_id.get(result.call_id)))
            previous = self._failing_calls.get(key)
            if previous is not None:
                if previous.seen and previous.observe(self._file_revision, result):
                    continue
                previous.occurrences += 1
                return ArbitrationEvidence(
                    trigger=ArbitrationTrigger.REPEATED_CALL,
                    tool_name=result.name, status=result.status, error=error,
                    arguments=arguments_by_id.get(result.call_id) or {},
                    occurrences=previous.occurrences)
            record = _CallFailures(-1, rejected=result.status == "rejected")
            record.observe(self._file_revision, result)
            self._failing_calls[key] = record
            if result.status != "rejected":
                continue
            distinct_rejections = sum(
                1 for (failed_name, _arguments), entry in self._failing_calls.items()
                if failed_name == failure_name and entry.rejected)
            if distinct_rejections >= MAX_DISTINCT_FAILED_ARGUMENTS_PER_TOOL:
                return ArbitrationEvidence(
                    trigger=ArbitrationTrigger.REPEATED_REJECTION,
                    tool_name=result.name, status=result.status, error=error,
                    arguments=arguments_by_id.get(result.call_id) or {},
                    occurrences=distinct_rejections,
                    distinct_rejections=distinct_rejections)
        return None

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
        if is_failure:
            self._observe_hook("stop_failure", context)
        if status == RunStatus.CANCELLED:
            self._observe_hook("interrupt", context)
