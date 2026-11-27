"""Shared turn driver for synchronous model and tool adapters."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import math
import os
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
from uuid import uuid4

from ..capabilities import DomainCapabilities, default_capabilities
from ..model_capabilities import ModelCapabilities
from ..contracts import (
    ModelResponse,
    ModelRequestContext,
    ProtocolError,
    RunRequest,
    RunResult,
    RunStatus,
    Lifecycle,
    LifecycleState,
    RuntimeEvent,
    ToolCall,
    ToolHookContext,
    ToolHookDecision,
    ToolResult,
)
from ..deadlines import schedule_deadline_cancellation
from ..budget import RequestAttemptBudget
from ..context import (
    DEFAULT_AUTO_COMPACT_RATIO,
    CompactionError,
    OverflowRecovery,
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
)
from ..errors import ModelErrorKind, ModelRequestError
from ..observability.event_policy import must_flush
from ..engine.hooks import (
    HookTimeoutError,
    LifecycleHookContext,
    invoke_hook_with_timeout,
)
from ..policy import (
    CapabilityPolicy,
    PolicyDecision,
    ToolPolicy,
)
from ..tools import TOOL_SPECS, ToolSpec
from .adapters import (
    ContextualModelAdapter,
    ModelAdapter,
    RuntimeHooks,
    RuntimeJournal,
    ToolExecutor,
    _context_output_limit,
    _estimate_request_tokens,
)
from .context_prep import ContextPrepMixin
from .loop import RunLoopMixin
from .tools import ToolExecutionMixin


def _default_uuid_factory() -> str:
    return uuid4().hex


def _env_int(name: str, default: int) -> int:
    """Read a positive-ish int from ``name``; blank/unset falls back to default.

    Kept parity with the old module-level constant parsing: a present but
    non-numeric value still raises ValueError rather than being guessed.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


class AgentRuntime(ToolExecutionMixin, ContextPrepMixin, RunLoopMixin):
    """Drive complete model/tool turns while keeping domain effects injected."""

    def __init__(
        self,
        model: ModelAdapter,
        tools: ToolExecutor,
        messages: list[dict[str, Any]],
        *,
        tool_specs: Mapping[str, ToolSpec] = TOOL_SPECS,
        hooks: RuntimeHooks | None = None,
        session_id: str | None = None,
        max_turns: int = 0,
        max_request_attempts: int | None = None,
        max_model_tokens: int | None = None,
        context_window_tokens: int | None = None,
        compact_budget_tokens: int | None = None,
        request_budget: RequestAttemptBudget | None = None,
        max_parallel_tools: int = 4,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        journal: RuntimeJournal | None = None,
        start_messages: Sequence[Mapping[str, Any]] = (),
        start_input_id: str | None = None,
        run_request: RunRequest | None = None,
        policy: ToolPolicy | None = None,
        workspace: str = "",
        task_id: str = "",
        auto_compact_ratio: float = DEFAULT_AUTO_COMPACT_RATIO,
        overflow_recovery: OverflowRecovery | None = None,
        uuid_factory: Callable[[], str] | None = None,
        micro_compact: Callable[..., Any] | None = None,
        auto_compact: Callable[..., Any] | None = None,
        compact_to_fit: Callable[..., Any] | None = None,
        trace_id: str | None = None,
        parent_run_id: str | None = None,
        fallback_model: ModelAdapter | None = None,
        fallback_threshold: int = 3,
        capabilities: DomainCapabilities | None = None,
        model_capabilities: ModelCapabilities | None = None,
        max_output_continuations: int = 2,
        micro_compact_min_chars: int | None = None,
        micro_compact_keep_recent: int | None = None,
        micro_compact_idle_secs: int | None = None,
        micro_compact_window_ratio: float | None = None,
        event_batch_size: int = 1,
    ) -> None:
        """Assemble the runtime: model/tools/context plus injectable tunables.

        输入各适配器与配置，无返回；前置为模型/工具满足对应协议。易误解点：
        ``capabilities`` 是领域能力钩子，``model_capabilities`` 才是上游模型能力契约。
        """
        if not isinstance(task_id, str):
            raise TypeError("task_id must be a string")
        if capabilities is None:
            capabilities = default_capabilities()
        elif not isinstance(capabilities, DomainCapabilities):
            raise TypeError("capabilities must be a DomainCapabilities or None")
        self._capabilities = capabilities
        if run_request is not None:
            if not isinstance(run_request, RunRequest):
                raise TypeError("run_request must be a RunRequest or None")
            if session_id is not None and session_id != run_request.session_id:
                raise ValueError("run request belongs to a different session")
            if run_request.operation != "send":
                raise ValueError("only send requests can start an agent run")
            if start_input_id is not None and start_input_id != run_request.request_id:
                raise ValueError("run request id does not match the active input id")
            if not any(message.get("role") == "user" and
                       message.get("content") == run_request.input_text
                       for message in start_messages):
                raise ValueError("run request text is missing from the active messages")
            if max_turns not in (0, run_request.max_turns):
                raise ValueError("max_turns conflicts with the run request budget")
            if (max_request_attempts is not None and
                    max_request_attempts != run_request.max_request_attempts):
                raise ValueError("request-attempt limit conflicts with the run request budget")
            if max_model_tokens is not None and max_model_tokens != run_request.max_model_tokens:
                raise ValueError("model-token limit conflicts with the run request budget")
            if request_budget is not None:
                raise ValueError("pass either run_request or request_budget, not both")
            if deadline is not None and run_request.timeout_seconds is not None:
                raise ValueError("deadline conflicts with the run request timeout")
            max_turns = run_request.max_turns
            max_request_attempts = run_request.max_request_attempts
            max_model_tokens = run_request.max_model_tokens
            start_input_id = run_request.request_id
            if run_request.timeout_seconds is not None:
                deadline = time.monotonic() + run_request.timeout_seconds
        if max_turns < 0:
            raise ValueError("max_turns cannot be negative")
        try:
            valid_deadline = (deadline is None or
                              (type(deadline) in (int, float) and math.isfinite(deadline)))
        except (OverflowError, TypeError):
            valid_deadline = False
        if not valid_deadline:
            raise ValueError("deadline must be a finite monotonic timestamp or None")
        if (max_request_attempts is not None
                and (type(max_request_attempts) is not int or max_request_attempts < 0)):
            raise ValueError("max_request_attempts must be a non-negative integer or None")
        if (max_model_tokens is not None
                and (type(max_model_tokens) is not int or max_model_tokens < 0)):
            raise ValueError("max_model_tokens must be a non-negative integer or None")
        if (context_window_tokens is not None and
                (type(context_window_tokens) is not int or context_window_tokens < 1)):
            raise ValueError("context_window_tokens must be a positive integer or None")
        if (compact_budget_tokens is not None and
                (type(compact_budget_tokens) is not int or compact_budget_tokens < 1)):
            raise ValueError("compact_budget_tokens must be a positive integer or None")
        if type(auto_compact_ratio) not in {int, float} or not 0 < auto_compact_ratio <= 1:
            raise ValueError("auto_compact_ratio must be within (0, 1]")
        if request_budget is not None and not isinstance(request_budget, RequestAttemptBudget):
            raise TypeError("request_budget must be a RequestAttemptBudget")
        if request_budget is not None and (max_request_attempts is not None
                                           or max_model_tokens is not None):
            raise ValueError("pass either request_budget or individual budget limits, not both")
        budget = (request_budget if request_budget is not None else
                  RequestAttemptBudget(max_request_attempts, max_model_tokens))
        bounded_attempts = (budget.max_attempts is not None or budget.max_tokens is not None
                            or context_window_tokens is not None)
        if ((bounded_attempts or deadline is not None)
                and not callable(getattr(model, "complete_with_context", None))):
            raise ValueError(
                "model budgets, context windows, and deadlines require a context-aware model adapter"
            )
        if budget.max_tokens is not None or context_window_tokens is not None:
            if not callable(getattr(model, "estimate_request_tokens", None)):
                raise ValueError("model token limits require a request token estimator")
        if max_parallel_tools < 1:
            raise ValueError("max_parallel_tools must be positive")
        # Micro-compact thresholds fall back to the same environment variables
        # the old module-level constants read; an explicit injection wins and is
        # validated below. A blank/empty env var behaves like an unset one.
        if micro_compact_min_chars is None:
            micro_compact_min_chars = _env_int("CHAMPION_MICRO_COMPACT_MIN_CHARS", 200_000)
        if micro_compact_keep_recent is None:
            micro_compact_keep_recent = _env_int("CHAMPION_MICRO_COMPACT_KEEP_RECENT", 8)
        if micro_compact_idle_secs is None:
            micro_compact_idle_secs = _env_int("CHAMPION_MICRO_COMPACT_IDLE_SECS", 300)
        for name, value in (
            ("micro_compact_min_chars", micro_compact_min_chars),
            ("micro_compact_keep_recent", micro_compact_keep_recent),
            ("micro_compact_idle_secs", micro_compact_idle_secs),
        ):
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if (micro_compact_window_ratio is not None
                and (type(micro_compact_window_ratio) not in {int, float}
                     or not 0 < micro_compact_window_ratio <= 1)):
            raise ValueError("micro_compact_window_ratio must be within (0, 1] or None")
        if type(max_output_continuations) is not int or max_output_continuations < 0:
            raise ValueError("max_output_continuations must be a non-negative integer")
        if model_capabilities is not None and not isinstance(model_capabilities, ModelCapabilities):
            raise TypeError("model_capabilities must be a ModelCapabilities or None")
        for name, callback in (
                ("uuid_factory", uuid_factory),
                ("micro_compact", micro_compact),
                ("auto_compact", auto_compact),
                ("compact_to_fit", compact_to_fit)):
            if callback is not None and not callable(callback):
                raise TypeError(f"{name} must be callable or None")
        self._uuid_factory = uuid_factory or _default_uuid_factory
        self._micro_compact = micro_compact or micro_compact_messages
        # 只有默认实现接受 token 估算器；注入的自定义回调保持原调用签名。
        self._micro_compact_is_default = micro_compact is None
        self._auto_compact = auto_compact or maybe_auto_compact_messages
        self._compact_to_fit = compact_to_fit or compact_messages_to_fit
        self.model = model
        self.tools = tools
        self.messages = messages
        self.tool_specs = tool_specs
        self.hooks = hooks or RuntimeHooks()
        self.session_id = session_id or (run_request.session_id if run_request else self._uuid_factory())
        self.task_id = task_id
        self.run_id = self._uuid_factory()
        # D4 链路：trace_id 贯穿父/规划/子任务；缺省自生成，parent_run_id 反向关联。
        self.trace_id = trace_id or self.run_id
        self.parent_run_id = parent_run_id
        # D5 运行期降级：连续连接失败达阈值切换 fallback；缺省 None 保持现状。
        self._fallback_model = fallback_model
        self._fallback_threshold = max(1, int(fallback_threshold))
        self._runtime_conn_streak = 0
        # Injected tunables: continuation budget and micro-compact thresholds
        # are per-run so they can be ablated without editing module globals.
        self._model_capabilities = model_capabilities
        self._max_output_continuations = max_output_continuations
        self._micro_compact_min_chars = micro_compact_min_chars
        # 按窗口比例触发轻量压缩：窗口存在且给了比例时，阈值换成 token 预算，
        # 与 auto 触发共用同一把已校准的尺子，只是提前到更低的占比。
        if (micro_compact_window_ratio is not None
                and context_window_tokens is not None):
            self._micro_compact_min_tokens: int | None = int(
                context_window_tokens * micro_compact_window_ratio)
        else:
            self._micro_compact_min_tokens = None
        self._micro_compact_keep_recent = micro_compact_keep_recent
        self._micro_compact_idle_secs = micro_compact_idle_secs
        # C1：上一轮 provider 返回的真实输入用量；None 表示本轮触发尺子只能
        # 退回本地估算。C4：上一轮是否发生过 auto 压缩，供 rapid refill 护栏。
        self._last_provider_input_tokens: int | None = None
        self._auto_compacted_last_turn = False
        self._turn_id = ""
        self.max_turns = max_turns
        self.request_budget = budget
        self.context_window_tokens = context_window_tokens
        # 压缩预算可以和物理窗口不同：物理窗口决定输出上限与硬阻塞，
        # 压缩预算决定什么时候开始折叠。真实模型窗口动辄 1M，按窗口比例
        # 触发压缩等于永不触发，成本会失控；预算默认回落到物理窗口，
        # 显式给定时只影响 auto/to_fit 的触发点。
        self.compact_budget_tokens = (
            compact_budget_tokens
            if compact_budget_tokens is not None else context_window_tokens)
        self.auto_compact_ratio = auto_compact_ratio
        if overflow_recovery is None:
            overflow_recovery = OverflowRecovery()
        elif not isinstance(overflow_recovery, OverflowRecovery):
            raise TypeError("overflow_recovery must be an OverflowRecovery or None")
        self._overflow_recovery = overflow_recovery
        self.lifecycle = Lifecycle()
        self.max_parallel_tools = max_parallel_tools
        self.cancel_event = cancel_event or threading.Event()
        self.deadline = deadline
        self.journal = journal
        self.start_messages = tuple(start_messages)
        self.start_input_id = start_input_id
        self.run_request = run_request
        self.policy = policy if policy is not None else CapabilityPolicy(frozenset())
        self.workspace = workspace
        self._sequence = 0
        self._journal_error = ""
        if type(event_batch_size) is not int or event_batch_size < 1:
            raise ValueError("event_batch_size must be a positive integer")
        self._event_batch_size = event_batch_size
        self._event_buffer: list[RuntimeEvent] = []
        # 非关键事件落盘失败被丢弃的计数；可选可观测字段，不进 _journal_error。
        self._dropped_events = 0
        self._tool_timings: dict[str, float] = {}
        self._tool_seconds = 0.0

    def emit_event(self, kind: str, **payload: Any) -> None:
        """Append an adapter-owned probe without letting observation stop the run."""
        try:
            self._emit(kind, **payload)
        except Exception:
            return

    def _emit(self, kind: str, **payload: Any) -> None:
        """Emit a runtime event; persistence follows the critical/non-critical policy.

        职责：构造事件并按事件级别决定落盘时机。前置：journal 满足 RuntimeJournal
        协议。易误解点：``must_flush`` 判定的关键事件在返回前直写库（立即可见，
        写失败按 fail-closed 记入 ``_journal_error``）；非关键事件在批量关闭
        （``event_batch_size=1``）时逐条落盘并立即可见，批量开启时进入缓冲，在批次末
        或显式 flush 时落库，``on_event`` 对这类事件变为「本轮末可见」。非关键落盘
        失败只累加 ``_dropped_events``，不污染 ``_journal_error``。
        """
        self._sequence += 1
        payload.setdefault("trace_id", getattr(self, "trace_id", None))
        payload.setdefault("parent_run_id", getattr(self, "parent_run_id", None))
        event = RuntimeEvent(
            event_id=self._uuid_factory(),
            session_id=self.session_id,
            run_id=self.run_id,
            turn_id=self._turn_id,
            sequence=self._sequence,
            kind=kind,
            payload=payload,
        )
        if self.journal is None:
            self._deliver_hook(event)
            return
        if must_flush(kind):
            # 关键事件：先刷出已缓冲的非关键事件，再直写；失败 fail-closed。
            self._flush_event_buffer()
            try:
                event = self.journal.append_event(event)
            except Exception as exc:
                self._journal_error = f"runtime journal failed: {type(exc).__name__}: {exc}"[:1000]
                return
            self._sequence = event.sequence
            self._deliver_hook(event)
            return
        if self._event_batch_size <= 1:
            # 默认逐条路径：成功后立即可见；非关键失败只计数，不否决运行。
            try:
                event = self.journal.append_event(event)
            except Exception:
                self._dropped_events += 1
                return
            self._sequence = event.sequence
            self._deliver_hook(event)
            return
        self._event_buffer.append(event)
        if len(self._event_buffer) >= self._event_batch_size:
            self._flush_event_buffer()

    def _flush_event_buffer(self) -> None:
        """Persist buffered non-critical events in one batch; failures degrade by count.

        职责：把缓冲的非关键事件一次性批量落库。无缓冲则直接返回。前置：journal 已
        注入。易误解点：缓冲内不含关键事件（关键已在 ``_emit`` 直写）；批量失败时整批
        非关键事件丢弃并累加 ``_dropped_events``，不重试、不进 ``_journal_error``；
        成功后把运行时序列回填为库内最后一个连续号，并对每条投递 hook。
        """
        if not self._event_buffer:
            return
        pending = self._event_buffer
        self._event_buffer = []
        try:
            persisted = self.journal.append_events(pending)
        except Exception:
            self._dropped_events += len(pending)
            return
        if persisted:
            self._sequence = persisted[-1].sequence
        for event in persisted:
            self._deliver_hook(event)

    def _deliver_hook(self, event: RuntimeEvent) -> None:
        try:
            self.hooks.call("on_event", event)
        except Exception:
            # Event consumers are observers; their failures cannot corrupt or stop a run.
            return

    def _persistence_failure(self) -> tuple[RunStatus, str]:
        return RunStatus.PERSISTENCE_ERROR, self._journal_error

    def _save_checkpoint(self, trigger: str, turn: int, *,
                         unfinished_calls: Sequence[str] = (),
                         pending_approvals: Sequence[str] = ()) -> None:
        """Persist a recoverable snapshot at one of the four runtime triggers.

        职责：把当前轮次、预算快照与未完成/待审批/子任务 id 引用交给 journal 落盘。
        输入：触发点名、当前轮次、两组 id 列表；无返回。前置：journal 存在且实现了
        可选的 save_checkpoint；未实现（MemoryJournal、旧调用方）直接返回，行为不变。
        易误解点：checkpoint 是冗余恢复加速，抛错不中断 run，只发独立
        checkpoint_failed 事件，不写入 _journal_error（那是权威持久化否决）；三律
        只存 id 引用，明细由 tool_invocations / approval_requests 反查（A2）；预留
        额度不落盘，重启后按 0 恢复（A4）。
        """
        save = getattr(self.journal, "save_checkpoint", None)
        if not callable(save):
            return
        budget = self.request_budget
        state: dict[str, Any] = {
            "turn": turn,
            "trigger": trigger,
            "budget": {
                "request_attempts": budget.attempts_used,
                "tokens_used": budget.tokens_used,
                "max_attempts": budget.max_attempts,
                "max_tokens": budget.max_tokens,
            },
            "unfinished_calls": list(dict.fromkeys(unfinished_calls)),
            "pending_approvals": list(dict.fromkeys(pending_approvals)),
            "subtask_refs": [ref for ref in (self.parent_run_id,) if ref],
        }
        try:
            save(self.session_id, self.run_id, state)
        except Exception as exc:
            self._emit("checkpoint_failed", trigger=trigger,
                       error=f"{type(exc).__name__}: {exc}"[:1000])

    def _stop_status(self) -> RunStatus | None:
        if self.deadline is not None and time.monotonic() >= self.deadline:
            return RunStatus.DEADLINE_EXCEEDED
        if self.cancel_event.is_set():
            return RunStatus.CANCELLED
        return None

    def _append(self, items: Sequence[Mapping[str, Any]]) -> None:
        lock = self.hooks.history_lock
        if lock is None:
            self.messages.extend(deepcopy(list(items)))
            return
        with lock:
            self.messages.extend(deepcopy(list(items)))

