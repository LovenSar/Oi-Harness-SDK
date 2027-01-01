"""Shared turn driver for synchronous model and tool adapters."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
import math
import os
import threading
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
from uuid import uuid4

from ..capabilities import DomainCapabilities, default_capabilities
from ..model_capabilities import ModelCapabilities, runtime_model_window
from ..contracts import (
    ModelEvent,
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
)
from ..errors import ModelErrorKind, ModelRequestError
from ..prefetch import ParallelPrefetcher
from .deps import RuntimeDeps
from ..observability.event_policy import must_flush
from ..observability.spans import (
    SpanHandle,
    SpanRecorder,
    export_spans,
)
from ..observability.skill_trace import SkillTrace
from ..skills import SkillCard
from ..observability.diagnostics import (
    RuntimeDiagnostics,
    is_diagnostic_event,
)
from ..policy import (
    CapabilityPolicy,
    PolicyAction,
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
    _notify_observer,
    _observer,
    _context_output_limit,
    _estimate_request_tokens,
)
from .arbitration import IntentArbitrator
from .context_prep import ContextPrepMixin
from .hooks import CheckpointHookContext
from .loop import RunLoopMixin, _CallFailures
from .streaming import IncrementalResponseAssembler, StreamingToolExecutor
from .termination import Termination, classify_termination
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


def _env_checkpoint_leads() -> tuple[int, ...]:
    """Read deadline-relative checkpoint leads, sorted earliest first.

    ``OI_CHECKPOINT_LEADS_SECONDS`` is a comma-separated list (for example
    ``2380,1198`` for checkpoints 20 and 40 minutes into a 60-minute run).
    The legacy single-value ``OI_CHECKPOINT_LEAD_SECONDS`` stays supported.
    """
    raw = os.environ.get("OI_CHECKPOINT_LEADS_SECONDS")
    if raw is not None and raw.strip():
        values = [int(part.strip()) for part in raw.split(",") if part.strip()]
    else:
        values = [_env_int("OI_CHECKPOINT_LEAD_SECONDS", 0)]
    return tuple(sorted({value for value in values if value > 0}, reverse=True))


def _check_run_request_identity(
    run_request: RunRequest,
    session_id: str | None,
    start_input_id: str | None,
    start_messages: Sequence[Mapping[str, Any]],
) -> None:
    """Check that the request object and the active input belong together."""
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


def _check_run_request_limits(
    run_request: RunRequest,
    max_turns: int,
    max_request_attempts: int | None,
    max_model_tokens: int | None,
    request_budget: RequestAttemptBudget | None,
    deadline: float | None,
) -> None:
    """Reject explicit limits that conflict with the run request budget."""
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


def _resolve_run_request(
    run_request: RunRequest | None,
    *,
    session_id: str | None,
    start_input_id: str | None,
    start_messages: Sequence[Mapping[str, Any]],
    max_turns: int,
    max_request_attempts: int | None,
    max_model_tokens: int | None,
    request_budget: RequestAttemptBudget | None,
    deadline: float | None,
) -> tuple[int, int | None, int | None, float | None, str | None]:
    """Validate the run request and return the normalized budget fields."""
    if run_request is None:
        return max_turns, max_request_attempts, max_model_tokens, deadline, start_input_id
    _check_run_request_identity(run_request, session_id, start_input_id, start_messages)
    _check_run_request_limits(run_request, max_turns, max_request_attempts,
                              max_model_tokens, request_budget, deadline)
    max_turns = run_request.max_turns
    max_request_attempts = run_request.max_request_attempts
    max_model_tokens = run_request.max_model_tokens
    start_input_id = run_request.request_id
    if run_request.timeout_seconds is not None:
        deadline = time.monotonic() + run_request.timeout_seconds
    return max_turns, max_request_attempts, max_model_tokens, deadline, start_input_id


def _validate_turn_and_deadline(max_turns: int, deadline: float | None) -> None:
    """Validate the turn cap and that the deadline is a finite timestamp."""
    if max_turns < 0:
        raise ValueError("max_turns cannot be negative")
    try:
        valid_deadline = (deadline is None or
                          (type(deadline) in (int, float) and math.isfinite(deadline)))
    except (OverflowError, TypeError):
        valid_deadline = False
    if not valid_deadline:
        raise ValueError("deadline must be a finite monotonic timestamp or None")


def _validate_budget_scalars(
    *,
    max_request_attempts: int | None,
    max_model_tokens: int | None,
    context_window_tokens: int | None,
    compact_budget_tokens: int | None,
    auto_compact_ratio: float,
) -> None:
    """Validate request/context/compaction scalar bounds (bool is not int)."""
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


def _build_request_budget(
    request_budget: RequestAttemptBudget | None,
    max_request_attempts: int | None,
    max_model_tokens: int | None,
) -> RequestAttemptBudget:
    """Validate the budget injection and build the effective budget object."""
    if request_budget is not None and not isinstance(request_budget, RequestAttemptBudget):
        raise TypeError("request_budget must be a RequestAttemptBudget")
    if request_budget is not None and (max_request_attempts is not None
                                       or max_model_tokens is not None):
        raise ValueError("pass either request_budget or individual budget limits, not both")
    return (request_budget if request_budget is not None else
            RequestAttemptBudget(max_request_attempts, max_model_tokens))


def _validate_model_adapter(
    model: ModelAdapter,
    budget: RequestAttemptBudget,
    context_window_tokens: int | None,
    deadline: float | None,
) -> None:
    """Require the model adapter capabilities that the active limits consume."""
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
    if context_window_tokens is not None:
        # 上下文窗口在 _fit_context_window 里必须拿到正的输出上限；
        # 缺这个属性的适配器在构造期拒绝，而不是运行期抛裸 ProtocolError。
        output_limit = getattr(model, "output_token_limit", None)
        if type(output_limit) is not int or output_limit < 1:
            raise ValueError(
                "context windows require the model adapter to expose "
                "a positive output_token_limit")


def _validate_budget_and_model(
    model: ModelAdapter,
    *,
    max_turns: int,
    max_request_attempts: int | None,
    max_model_tokens: int | None,
    context_window_tokens: int | None,
    compact_budget_tokens: int | None,
    request_budget: RequestAttemptBudget | None,
    auto_compact_ratio: float,
    deadline: float | None,
) -> RequestAttemptBudget:
    """Validate turn/deadline, budget bounds, and model capability gates."""
    _validate_turn_and_deadline(max_turns, deadline)
    _validate_budget_scalars(
        max_request_attempts=max_request_attempts,
        max_model_tokens=max_model_tokens,
        context_window_tokens=context_window_tokens,
        compact_budget_tokens=compact_budget_tokens,
        auto_compact_ratio=auto_compact_ratio,
    )
    budget = _build_request_budget(request_budget, max_request_attempts, max_model_tokens)
    _validate_model_adapter(model, budget, context_window_tokens, deadline)
    return budget


def _resolve_micro_compact_defaults(
    min_chars: int | None,
    keep_recent: int | None,
    idle_secs: int | None,
    *,
    env_prefix: str = "OI",
) -> tuple[int, int, int]:
    """Apply environment fallbacks for the micro-compact thresholds.

    A blank/empty env var behaves like an unset one; explicit injections win.
    """
    prefix = env_prefix.rstrip("_")
    if min_chars is None:
        min_chars = _env_int(f"{prefix}_MICRO_COMPACT_MIN_CHARS", 200_000)
    if keep_recent is None:
        keep_recent = _env_int(f"{prefix}_MICRO_COMPACT_KEEP_RECENT", 8)
    if idle_secs is None:
        idle_secs = _env_int(f"{prefix}_MICRO_COMPACT_IDLE_SECS", 300)
    return min_chars, keep_recent, idle_secs


def _validate_compact_thresholds(
    *,
    micro_compact_min_chars: int,
    micro_compact_keep_recent: int,
    micro_compact_idle_secs: int,
    micro_compact_window_ratio: float | None,
    max_output_continuations: int,
    compact_keep_recent_tokens: int | None,
    compact_keep_min_tokens: int,
) -> None:
    """Validate micro threshold/ratio knobs and the auto-compaction tail knobs."""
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
    # 压缩尾部保留旋钮：keep_recent_tokens 为 None 时退回既有按条数 keep_recent
    # 路径；runtime 只存原始两值，合并后的有效预算由 context_prep 计算，本层
    # 不做合并、也不预算 max。前置：类型为 int 且为正整数（bool 不算 int）。
    if (compact_keep_recent_tokens is not None
            and (type(compact_keep_recent_tokens) is not int
                 or compact_keep_recent_tokens < 1)):
        raise ValueError(
            "compact_keep_recent_tokens must be a positive integer or None")
    if type(compact_keep_min_tokens) is not int or compact_keep_min_tokens < 1:
        raise ValueError("compact_keep_min_tokens must be a positive integer")


def _validate_compact_tuning(
    *,
    micro_compact_min_chars: int | None,
    micro_compact_keep_recent: int | None,
    micro_compact_idle_secs: int | None,
    micro_compact_window_ratio: float | None,
    max_output_continuations: int,
    compact_keep_recent_tokens: int | None,
    compact_keep_min_tokens: int,
    micro_compact_tool_allowlist: Sequence[str] | None,
    micro_compact_min_saved_tokens: int,
    auto_compact_max_consecutive_failures: int,
) -> tuple[int, int, int]:
    """Normalize and validate the micro/auto compaction knobs."""
    (micro_compact_min_chars,
     micro_compact_keep_recent,
     micro_compact_idle_secs) = _resolve_micro_compact_defaults(
        micro_compact_min_chars, micro_compact_keep_recent, micro_compact_idle_secs)
    _validate_compact_thresholds(
        micro_compact_min_chars=micro_compact_min_chars,
        micro_compact_keep_recent=micro_compact_keep_recent,
        micro_compact_idle_secs=micro_compact_idle_secs,
        micro_compact_window_ratio=micro_compact_window_ratio,
        max_output_continuations=max_output_continuations,
        compact_keep_recent_tokens=compact_keep_recent_tokens,
        compact_keep_min_tokens=compact_keep_min_tokens,
    )
    # 工具名白名单：None 不按工具名过滤（现状不变）；给定时必须是非 str 的
    # Sequence[str]，元素非法抛 TypeError；落地为不可变 tuple，供内置 micro
    # 回调消费。易误解点：str 本身是 Sequence，必须先显式排除，不能只判
    # Sequence 成员。
    if micro_compact_tool_allowlist is not None:
        if (isinstance(micro_compact_tool_allowlist, str)
                or not isinstance(micro_compact_tool_allowlist, Sequence)):
            raise TypeError(
                "micro_compact_tool_allowlist must be a Sequence[str] or None")
        for tool_name in micro_compact_tool_allowlist:
            if not isinstance(tool_name, str):
                raise TypeError(
                    "micro_compact_tool_allowlist entries must be strings")
    if (type(micro_compact_min_saved_tokens) is not int
            or micro_compact_min_saved_tokens < 0):
        raise ValueError(
            "micro_compact_min_saved_tokens must be a non-negative integer")
    # 熔断判定为 streak >= 上限；上限必须为正整数，取 0 会让熔断第一轮就
    # 永久打开、静默停掉 auto 压缩，与默认 3 的用法不自洽。
    if (type(auto_compact_max_consecutive_failures) is not int
            or auto_compact_max_consecutive_failures < 1):
        raise ValueError(
            "auto_compact_max_consecutive_failures must be a positive integer")
    return micro_compact_min_chars, micro_compact_keep_recent, micro_compact_idle_secs


def _validate_injectables(
    model_capabilities: ModelCapabilities | None,
    uuid_factory: Callable[[], str] | None,
    micro_compact: Callable[..., Any] | None,
    auto_compact: Callable[..., Any] | None,
    compact_to_fit: Callable[..., Any] | None,
) -> None:
    """Validate the optional capability contract and injected callbacks."""
    if model_capabilities is not None and not isinstance(model_capabilities, ModelCapabilities):
        raise TypeError("model_capabilities must be a ModelCapabilities or None")
    for name, callback in (
            ("uuid_factory", uuid_factory),
            ("micro_compact", micro_compact),
            ("auto_compact", auto_compact),
            ("compact_to_fit", compact_to_fit)):
        if callback is not None and not callable(callback):
            raise TypeError(f"{name} must be callable or None")


def _micro_compact_token_threshold(
    context_window_tokens: int | None,
    micro_compact_window_ratio: float | None,
) -> int | None:
    """Token budget that triggers micro compaction, or None when ratio-driven off."""
    if micro_compact_window_ratio is not None and context_window_tokens is not None:
        return int(context_window_tokens * micro_compact_window_ratio)
    return None


def _resolve_overflow_recovery(
    overflow_recovery: OverflowRecovery | None,
) -> OverflowRecovery:
    """Validate the overflow recovery injection, defaulting to a fresh instance."""
    if overflow_recovery is None:
        return OverflowRecovery()
    if not isinstance(overflow_recovery, OverflowRecovery):
        raise TypeError("overflow_recovery must be an OverflowRecovery or None")
    return overflow_recovery


def _validate_event_batch_size(event_batch_size: int) -> None:
    """Event batching requires a positive integer; 1 disables buffering."""
    if type(event_batch_size) is not int or event_batch_size < 1:
        raise ValueError("event_batch_size must be a positive integer")


class AgentRuntime(ToolExecutionMixin, ContextPrepMixin, RunLoopMixin):
    """Drive complete model/tool turns while keeping domain effects injected."""

    def __init__(
        self,
        model: ModelAdapter | None = None,
        tools: ToolExecutor | None = None,
        messages: list[dict[str, Any]] | None = None,
        *,
        sources: Mapping[str, str] | None = None,
        tool_specs: Mapping[str, ToolSpec] = TOOL_SPECS,
        hooks: RuntimeHooks | None = None,
        session_id: str | None = None,
        max_turns: int = 0,
        max_request_attempts: int | None = None,
        max_model_tokens: int | None = None,
        context_window_tokens: int | None = None,
        compact_budget_tokens: int | None = None,
        minimum_context_output_tokens: int | None = None,
        request_budget: RequestAttemptBudget | None = None,
        max_parallel_tools: int = 10,
        cancel_event: threading.Event | None = None,
        interrupt_checker: Callable[[], bool] | None = None,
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
        compact_keep_recent_tokens: int | None = None,
        compact_keep_min_tokens: int = 10_000,
        micro_compact_tool_allowlist: Sequence[str] | None = None,
        micro_compact_min_saved_tokens: int = 256,
        auto_compact_max_consecutive_failures: int = 3,
        reasoning_effort: str | None = None,
        diagnostics: bool = True,
        repair_oversized_batches: bool = False,
        intent_arbitrator: IntentArbitrator | None = None,
        max_arbitrations: int = 1,
        max_stop_reinjections: int = 3,
        prefetch_tasks: Mapping[str, Callable[[], Any]] | None = None,
        deps: RuntimeDeps | None = None,
        tool_presentation: Any = None,
        skills: Sequence[SkillCard] = (),
        prompt_profile_metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Assemble the runtime: model/tools/context plus injectable tunables.

        sources 接受已授权发给模型的文本快照，独占工具集及模型适配器。
        运行后从 answer_text 获取合并答复，evidence_errors 反映引用覆盖问题。
        输入各适配器与配置，无返回；前置为模型/工具满足对应协议。易误解点：
        ``capabilities`` 是领域能力钩子，``model_capabilities`` 才是上游模型能力契约。
        尾部保留 token 两值、micro 白名单/净省门槛、auto 熔断阈值与失败 streak
        均为本层只落地原始值：有效预算合并、过滤判定与计数消费由 context_prep
        / loop 完成，runtime 不预先算合并预算、也不复用 OverflowRecovery 熔断。
        """
        if deps is not None:
            if not isinstance(deps, RuntimeDeps):
                raise TypeError("deps must be a RuntimeDeps or None")
            if model is None:
                model = deps.model
            if tools is None:
                tools = deps.tools
            if hooks is None:
                hooks = deps.hooks
            if capabilities is None:
                capabilities = deps.capabilities
            if model_capabilities is None:
                model_capabilities = deps.model_capabilities
            if micro_compact is None:
                micro_compact = deps.micro_compact
            if auto_compact is None:
                auto_compact = deps.auto_compact
            if compact_to_fit is None:
                compact_to_fit = deps.compact_to_fit
            if uuid_factory is None:
                uuid_factory = deps.uuid_factory
            if prefetch_tasks is None:
                prefetch_tasks = deps.prefetch_tasks
        if model is None:
            raise TypeError("model is required (pass model or deps)")
        self.answer_text = ""
        allowed_prompt_profile_fields = {
            "prompt_profile_id": 128,
            "prompt_profile_version": 64,
            "prompt_profile_model_id": 128,
            "prompt_profile_template_sha256": 64,
        }
        profile_metadata = (prompt_profile_metadata
                            if isinstance(prompt_profile_metadata, Mapping)
                            else {})
        self._prompt_profile_metadata = {
            key: value[:limit]
            for key, limit in allowed_prompt_profile_fields.items()
            for value in [profile_metadata.get(key)]
            if isinstance(value, str) and value
        }
        self._continuing_text = False
        self.evidence_errors: list[str] = []
        if type(max_stop_reinjections) is not int or max_stop_reinjections < 0:
            raise ValueError("max_stop_reinjections must be a non-negative integer")
        self._max_stop_reinjections = max_stop_reinjections
        self._source_guide = None
        self._evidence = None
        if sources is not None:
            from ..evidence import GUIDE, SPECS, SourceReview
            if tools is not None or tool_specs is not TOOL_SPECS:
                raise ValueError("sources requires an exclusive snapshot tool set")
            question = next((m.get("content") for m in reversed(messages or ())
                             if m.get("role") == "user"), "")
            tools = self._evidence = SourceReview(
                sources, index_allowed=policy is None,
                question=question if isinstance(question, str) else "")
            tool_specs = dict(SPECS)
            if policy is None:
                policy = CapabilityPolicy({"filesystem.read"}, read_only=True)
            guide = GUIDE + ", ".join(tools.files) + "\n" + tools.index()
            self._source_guide = {"role": "system", "content": guide}
            if messages and messages[0] == self._source_guide:
                messages = messages[1:]
            messages = [self._source_guide.copy(), *(messages or ())]
            for adapter in (model, fallback_model):
                if adapter is not None and hasattr(adapter, "set_tool_specs"):
                    adapter.set_tool_specs(tool_specs)
        if tools is None:
            raise TypeError("tools are required (pass tools or deps)")
        if messages is None:
            messages = []
        if not isinstance(task_id, str):
            raise TypeError("task_id must be a string")
        if type(diagnostics) is not bool:
            raise TypeError("diagnostics must be a boolean")
        if type(repair_oversized_batches) is not bool:
            raise TypeError("repair_oversized_batches must be a boolean")
        if type(max_arbitrations) is not int or max_arbitrations < 0:
            raise ValueError("max_arbitrations must be a non-negative integer")
        if interrupt_checker is not None and not callable(interrupt_checker):
            raise TypeError("interrupt_checker must be callable or None")
        self.repair_oversized_batches = repair_oversized_batches
        if reasoning_effort is not None and (
                not isinstance(reasoning_effort, str) or not reasoning_effort.strip()):
            raise ValueError("reasoning_effort must be a non-empty string or None")
        if (minimum_context_output_tokens is not None
                and (type(minimum_context_output_tokens) is not int
                     or minimum_context_output_tokens < 1)):
            raise ValueError(
                "minimum_context_output_tokens must be a positive integer or None")
        self.minimum_context_output_tokens = minimum_context_output_tokens
        self._explicit_context_window = context_window_tokens
        self._explicit_compact_budget = compact_budget_tokens
        self._micro_compact_window_ratio = micro_compact_window_ratio
        model_capabilities, context_window_tokens = runtime_model_window(
            model, context_window_tokens, model_capabilities)
        if (reasoning_effort is not None and model_capabilities is not None
                and model_capabilities.reasoning_levels
                and reasoning_effort not in model_capabilities.reasoning_levels):
            raise ValueError(
                f"reasoning_effort {reasoning_effort!r} is not supported by this "
                f"model; choose from {model_capabilities.reasoning_levels}")
        if capabilities is None:
            capabilities = default_capabilities()
        elif not isinstance(capabilities, DomainCapabilities):
            raise TypeError("capabilities must be a DomainCapabilities or None")
        self._capabilities = capabilities
        (max_turns, max_request_attempts, max_model_tokens,
         deadline, start_input_id) = _resolve_run_request(
            run_request,
            session_id=session_id,
            start_input_id=start_input_id,
            start_messages=start_messages,
            max_turns=max_turns,
            max_request_attempts=max_request_attempts,
            max_model_tokens=max_model_tokens,
            request_budget=request_budget,
            deadline=deadline,
        )
        budget = _validate_budget_and_model(
            model,
            max_turns=max_turns,
            max_request_attempts=max_request_attempts,
            max_model_tokens=max_model_tokens,
            context_window_tokens=context_window_tokens,
            compact_budget_tokens=compact_budget_tokens,
            request_budget=request_budget,
            auto_compact_ratio=auto_compact_ratio,
            deadline=deadline,
        )
        if max_parallel_tools < 1:
            raise ValueError("max_parallel_tools must be positive")
        if prefetch_tasks is None:
            tasks: dict[str, Callable[[], Any]] = {}
        elif isinstance(prefetch_tasks, Mapping):
            tasks = {}
            for name, fn in prefetch_tasks.items():
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("prefetch task name must be a non-empty string")
                if not callable(fn):
                    raise TypeError(f"prefetch task {name!r} must be callable")
                tasks[name] = fn
        else:
            raise TypeError("prefetch_tasks must be a mapping or None")
        self._prefetch_tasks = tasks
        self.prefetch_results: Any = None
        # Micro-compact thresholds fall back to the same environment variables
        # the old module-level constants read; an explicit injection wins and is
        # validated below. A blank/empty env var behaves like an unset one.
        (micro_compact_min_chars,
         micro_compact_keep_recent,
         micro_compact_idle_secs) = _validate_compact_tuning(
            micro_compact_min_chars=micro_compact_min_chars,
            micro_compact_keep_recent=micro_compact_keep_recent,
            micro_compact_idle_secs=micro_compact_idle_secs,
            micro_compact_window_ratio=micro_compact_window_ratio,
            max_output_continuations=max_output_continuations,
            compact_keep_recent_tokens=compact_keep_recent_tokens,
            compact_keep_min_tokens=compact_keep_min_tokens,
            micro_compact_tool_allowlist=micro_compact_tool_allowlist,
            micro_compact_min_saved_tokens=micro_compact_min_saved_tokens,
            auto_compact_max_consecutive_failures=auto_compact_max_consecutive_failures,
        )
        _validate_injectables(
            model_capabilities, uuid_factory, micro_compact, auto_compact, compact_to_fit)
        self._uuid_factory = uuid_factory or _default_uuid_factory
        effective_hooks = hooks or RuntimeHooks()
        if deps is None:
            self.deps = RuntimeDeps.from_inputs(
                model, tools,
                call_model=None,
                micro_compact=micro_compact,
                auto_compact=auto_compact,
                compact_to_fit=compact_to_fit,
                hooks=effective_hooks,
                uuid_factory=uuid_factory,
                prefetch_tasks=tasks or None,
                capabilities=capabilities,
                model_capabilities=model_capabilities,
                cancel_event=cancel_event,
            )
        elif deps.hooks is None:
            self.deps = deps.replace(hooks=effective_hooks)
        else:
            self.deps = deps
        self.deps = self.deps.bind_cancel_event(cancel_event)
        # 默认实现统一由 RuntimeDeps 装配；这里只读取门面结果。
        self._micro_compact = self.deps.micro_compact
        self._micro_compact_is_default = self.deps.micro_compact_is_default
        self._auto_compact = self.deps.auto_compact
        self._compact_to_fit = self.deps.compact_to_fit
        self.model = model
        self.tools = tools
        self.reasoning_effort = reasoning_effort
        self.messages = messages
        self.tool_specs = tool_specs
        if tool_presentation is None:
            from ..tools.presentation import default_presentation
            tool_presentation = default_presentation()
        self.tool_presentation = tool_presentation
        self.tool_context_state: dict[str, Any] = {}
        self.hooks = effective_hooks
        self._skills = SkillTrace(skills) if skills else None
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
        # 瞬态失败（429/超时/连接）的统一重试预算；配置 fallback 时连接连续
        # 失败达阈值优先切 fallback，5xx 由适配器重试。并发启动时上游限流窗口
        # 常持续数十秒到数分钟，旧值 2 次（每次最多睡 5 秒）会在窗口结束前把
        # worker 判成 MODEL_ERROR；默认给足 8 次指数退避，同时保留环境变量覆盖，
        # 便于受控降级或测试。
        self._runtime_retry_streak = 0
        self._max_transient_retries = max(
            0, _env_int("OI_MAX_TRANSIENT_RETRIES", 8))
        # Injected tunables: continuation budget and micro-compact thresholds
        # are per-run so they can be ablated without editing module globals.
        self._apply_model_window(model_capabilities, context_window_tokens)
        self._max_output_continuations = max_output_continuations
        self._micro_compact_min_chars = micro_compact_min_chars
        self._micro_compact_keep_recent = micro_compact_keep_recent
        self._micro_compact_idle_secs = micro_compact_idle_secs
        # 净省 token 门槛与工具名白名单：白名单 None 表示不过滤，落地为
        # None 或不可变 tuple[str, ...]；自定义注入回调由 loop 侧按签名透传。
        self._micro_compact_min_saved_tokens = micro_compact_min_saved_tokens
        self._micro_compact_tool_allowlist = (
            tuple(micro_compact_tool_allowlist)
            if micro_compact_tool_allowlist is not None else None)
        # C4：上一轮是否发生过 auto 压缩，供 rapid refill 护栏。
        self._auto_compacted_last_turn = False
        # 尾部保留 token 原始两值原样落地，有效预算由 context_prep 合并计算；
        # keep_recent_tokens 为 None 时沿用既有按条数 keep_recent 路径，行为不变。
        self._compact_keep_recent_tokens = compact_keep_recent_tokens
        self._compact_keep_min_tokens = compact_keep_min_tokens
        # auto 压缩失败计数（本链路自管，与 OverflowRecovery 熔断互不复用、
        # 互不改写）：
        #   - _auto_compact_failure_streak：连续失败次数，成功一次归零，达阈值
        #     触发本层熔断；runtime 只落地阈值与初值 0，增减/消费在 context_prep。
        #   - _auto_compact_failure_total：本实例生命周期内非取消失败的累计总数，
        #     只增不减、成功不归零，仅新建 Runtime（新 run）时复位 0；用于可观测
        #     总量，避免连续多轮静默降级时运维只看到逐轮事件、看不出失败规模。
        # 两条熔断链路边界：OverflowRecovery.consecutive_failures 只统计逃出
        # _fit_context_window 的压缩异常（外层通用 except 路径）；auto 的非取消
        # 失败在 context_prep 内吞掉，不进那条路，两者互不读写对方计数。
        self._auto_compact_max_consecutive_failures = auto_compact_max_consecutive_failures
        self._auto_compact_failure_streak = 0
        self._auto_compact_failure_total = 0
        self._turn_id = ""
        self.max_turns = max_turns
        self.request_budget = budget
        self.auto_compact_ratio = auto_compact_ratio
        self._overflow_recovery = _resolve_overflow_recovery(overflow_recovery)
        self.lifecycle = Lifecycle(observer=self._observe_lifecycle)
        self.max_parallel_tools = max_parallel_tools
        self.cancel_event = cancel_event or threading.Event()
        self._interrupt_checker = interrupt_checker
        self.deadline = deadline
        # 截止前分多段提醒：中途检查点催办验证打包并允许验收即停；收尾窗口
        # 只提示收束路线，同样不禁用工具，避免模型被禁用工具卡死而交不出产物。
        self.finalize_lead_seconds = max(0, _env_int("OI_FINAL_ANSWER_LEAD_SECONDS", 0))
        self._final_answer_requested = False
        self._budget_threshold_prompted = False
        self.checkpoint_leads_seconds = _env_checkpoint_leads()
        self.checkpoint_lead_seconds = (
            self.checkpoint_leads_seconds[0]
            if self.checkpoint_leads_seconds else 0
        )
        self._fired_checkpoint_leads: set[int] = set()
        self.journal = journal
        self.start_messages = tuple(start_messages)
        self.start_input_id = start_input_id
        self.run_request = run_request
        self.policy = policy if policy is not None else CapabilityPolicy(frozenset())
        self.workspace = workspace
        self._sequence = 0
        self._last_live_sequence = 0
        # B14：span 全链路。根 span 覆盖整次运行，模型/工具各自开子 span；
        # 事件默认携带当前线程栈顶 span_id，跨线程工具执行在入口显式开子 span。
        self._span_local = threading.local()
        self.span_recorder = SpanRecorder(self.trace_id)
        self._root_span = self.span_recorder.start(
            "run", "", {"run_id": self.run_id, "trace_id": self.trace_id})
        self.root_span_id = self._root_span.span_id
        # 并发 emit 时 sequence、缓冲队列、丢弃计数和错误标记必须原子协同，
        # 仅在内存态更新时持锁；落盘与钩子回调始终在锁外执行，避免把 IO 带进临界区。
        self._event_lock = threading.RLock()
        self._publish_gate = threading.Condition(self._event_lock)
        self._publishing = False
        self._observed_event: RuntimeEvent | None = None
        self._observer_probes: list[tuple[str, dict[str, Any]]] = []
        self._draining_probes = False
        # 事件监听器：绕过带超时的钩子线程池，按发射顺序同步回调（RunEventStream
        # 用它做拉式背压）；单个监听器抛错不影响运行。只在 _emit 的锁外调用。
        self._event_listeners: list[Callable[[RuntimeEvent], None]] = []
        self._journal_error = ""
        _validate_event_batch_size(event_batch_size)
        self._event_batch_size = event_batch_size
        self._event_buffer: list[RuntimeEvent] = []
        # 非关键事件落盘失败被丢弃的计数；可选可观测字段，不进 _journal_error。
        self._dropped_events = 0
        self._diagnostic_journal_drops = 0
        self._diagnostics_enabled = diagnostics
        self._diagnostics = RuntimeDiagnostics(self._emit)
        self._diagnostic_request_lock = threading.Lock()
        self._diagnostic_request_count = 0
        self._tool_timings: dict[str, float] = {}
        self._tool_seconds = 0.0
        # 崩溃兜底路径用于报告已跑轮次；正常路径每轮覆盖。
        self._turns_seen = 0
        # Deterministic failures keyed by normalized failure-name bucket and args.
        # Unknown-tool names share a bucket; other tools keep their registered name.
        self._file_revision = 0
        self._failing_calls: dict[tuple[tuple[str, str], str], _CallFailures] = {}
        # 意图仲裁：领域注入判断实现，内核只管预算与记账。未注入时重复失败
        # 仍按原样终结，不改变既有行为。
        self._intent_arbitrator = intent_arbitrator
        self._max_arbitrations = max_arbitrations
        self._arbitration_count = 0
        # 工具批执行期间才临时赋值的状态，给出默认值让流式提前起跑的只读
        # 工具也能走同一条 _execute_one 检查链（批次入口随后会重新初始化）。
        self._prepared_calls: dict[str, ToolCall] = {}
        self._auth_cache: dict[Any, Any] = {}
        self._sibling_cancel: threading.Event | None = None
        self._batch_cancel: threading.Event | None = None
        # E1 流式（A10/A11）：当前请求的增量装配器、输入已完整并提前起跑的
        # 只读工具槽位，以及复用的流式工具执行器。
        self._draft_id: str | None = None
        self._draft_number = 0
        self._current_assembler: IncrementalResponseAssembler | None = None
        self._prestarted_tools: dict[str, dict[str, Any]] = {}
        self._stream_executor: StreamingToolExecutor | None = None
        self._phase: str = ""
        self._last_tombstones: list[str] = []

    def followup(self, prompt: str, *, sources: Mapping[str, str] | None = None,
                 **options: Any) -> AgentRuntime:
        """同一信任范围内续聊。复用模型、工具与权限，显式传入新运行预算和相同快照。"""
        if self.lifecycle.state is not LifecycleState.COMPLETED:
            raise RuntimeError("followup requires a completed run")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("followup requires a non-empty prompt")
        if any(k in options for k in ("model", "tools", "policy", "deps", "fallback_model",
                                      "hooks", "capabilities", "tool_specs")):
            raise ValueError("followup cannot change execution bindings")
        # 历史含工具原文。换快照时必须另起会话，不把旧证据带进新授权范围。
        policy = self.policy
        if self._evidence is not None:
            if sources is None or self._evidence.files != {
                    name: tuple(text.splitlines()) for name, text in sources.items()}:
                raise ValueError("followup requires the same source snapshot")
            if self._evidence.index_allowed:
                policy = None  # 重新装配内置只读策略与索引
        elif sources is not None:
            raise ValueError("cannot switch to snapshot tools in followup")
        history = deepcopy(self.messages)
        if history and self._source_guide is not None and history[0] == self._source_guide:
            history.pop(0)
        history.append({"role": "user", "content": prompt})
        options.setdefault("max_stop_reinjections", self._max_stop_reinjections)
        options.setdefault("max_turns", self.max_turns)
        if "request_budget" not in options and "run_request" not in options:
            options.setdefault("max_request_attempts", self.request_budget.max_attempts)
            options.setdefault("max_model_tokens", self.request_budget.max_tokens)
        options.setdefault("workspace", self.workspace)
        child = AgentRuntime(self.model, None if sources is not None else self.tools,
                            history, sources=sources, hooks=self.hooks, policy=policy,
                            tool_specs=TOOL_SPECS if sources is not None else self.tool_specs,
                            capabilities=self._capabilities, session_id=self.session_id,
                            trace_id=self.trace_id, parent_run_id=self.run_id, **options)
        if self._evidence is not None:
            child._evidence.inherit_reads(self._evidence)
        return child

    def add_event_listener(self, listener: Callable[[RuntimeEvent], None]) -> None:
        """注册同步事件监听器（返回 RuntimeEvent，抛错被吞掉）。"""
        if not callable(listener):
            raise TypeError("event listener must be callable")
        with self._event_lock:
            if listener not in self._event_listeners:
                self._event_listeners.append(listener)

    def remove_event_listener(self, listener: Callable[[RuntimeEvent], None]) -> bool:
        with self._event_lock:
            if listener in self._event_listeners:
                self._event_listeners.remove(listener)
                return True
            return False

    # ── E1 流式：模型增量事件 → 增量装配 → 只读工具提前起跑 ──────────────

    def _stream_tool_executor(self) -> StreamingToolExecutor:
        executor = self._stream_executor
        if executor is None:
            executor = StreamingToolExecutor(max_workers=max(1, self.max_parallel_tools))
            self._stream_executor = executor
        return executor

    def _draft(self) -> str:
        # A provider can replay several attempts inside a single turn.
        if self._draft_id is None:
            self._draft_number += 1
            self._draft_id = f"{self.run_id}:{self._draft_number}"
        return self._draft_id

    def _finish_draft(self, reason: str | None = None) -> None:
        message_id, self._draft_id = self._draft_id, None
        if message_id is None:
            return
        if reason is None:
            self._emit("message_committed", message_id=message_id)
        else:
            self._emit("message_tombstoned", message_id=message_id, reason=reason)
        # Deliver buffered deltas before the response hook renders the final text.
        self._flush_event_buffer()

    def _on_model_stream_event(self, event: ModelEvent) -> None:
        """适配器流式回调入口：把原始增量喂给当前装配器。"""
        if not isinstance(event, ModelEvent):
            return
        if event.kind == "stream_reset":
            assembler = self._current_assembler
            if assembler is not None:
                assembler.reset()
            self._finish_draft("stream_reset")
            self._discard_prestarted_tools("stream_reset")
            self._emit("model_stream_reset")
            return
        assembler = self._current_assembler
        if assembler is None:
            return
        if event.kind == "text_delta":
            assembler.feed_text(event.text)
        elif event.kind == "reasoning_delta":
            assembler.feed_reasoning(event.text)
        elif event.kind == "tool_delta":
            payload = event.payload
            index = payload.get("index")
            phase = str(payload.get("phase") or "")
            if type(index) is not int:
                return
            if phase == "start" and (payload.get("id") or payload.get("name")):
                assembler.start_tool(
                    index, call_id=str(payload.get("id") or ""),
                    name=str(payload.get("name") or ""))
            elif phase == "delta":
                assembler.feed_tool_arguments(
                    index, str(payload.get("arguments_delta") or ""))

    def _on_assembler_event(self, event: ModelEvent) -> None:
        """装配器规范化事件出口：发运行时事件，tool_ready 时尝试提前起跑。"""
        payload = dict(event.payload) if isinstance(event.payload, Mapping) else {}
        if event.kind == "text_delta":
            self._emit("model_text_delta", message_id=self._draft(), text=event.text)
        elif event.kind == "reasoning_delta":
            self._emit("model_reasoning_delta", message_id=self._draft(), text=event.text)
        elif event.kind == "tool_delta":
            phase = str(payload.get("phase") or "")
            if phase == "error":
                self._emit("model_tool_input_error",
                           call_id=str(payload.get("id") or ""),
                           name=str(payload.get("name") or ""),
                           error=str(payload.get("error") or "")[:500])
            else:
                self._emit("model_tool_call_delta", message_id=self._draft(),
                           call_id=str(payload.get("id") or ""),
                           name=str(payload.get("name") or ""),
                           phase=phase,
                           arguments_delta=str(payload.get("arguments_delta") or "")[:2000])
        elif event.kind == "tool_ready":
            call_id = str(payload.get("call_id") or "")
            self._emit("tool_call_ready", call_id=call_id,
                       name=str(payload.get("name") or ""),
                       ordinal=payload.get("ordinal"))
            assembler = self._current_assembler
            if assembler is not None:
                for call in assembler.ready_calls:
                    if call.id == call_id:
                        self._maybe_prestart_tool(call)
                        break

    def _maybe_prestart_tool(self, call: ToolCall) -> bool:
        """输入已完整且预检为无条件放行的并行安全只读工具可提前起跑。

        需要审批或被拒绝的调用绝不提前执行；结果只有在正常进入工具批时才会
        被认领，响应被协议拒绝/截断/回退时由 ``_discard_prestarted_tools``
        打墓碑废弃，过时结果不会泄漏进模型消息。
        """
        if not isinstance(call, ToolCall) or call.id in self._prestarted_tools:
            return False
        if call.ordinal != len(self._prestarted_tools):
            return False
        spec = self.tool_specs.get(call.name)
        if not self._can_prestart(spec):
            return False
        if self._has_active_hook("before_tool"):
            # before_tool 可能拒绝调用或改写参数，因此跳过预执行。
            return False
        try:
            blocked, decision = self._preflight(call)
        except Exception:
            return False
        if (blocked is not None or decision is None
                or decision.action is not PolicyAction.ALLOW):
            return False
        executor = self._stream_tool_executor()
        timing: dict[str, float] = {}

        def run_prestarted() -> ToolResult:
            started = time.monotonic()
            try:
                return self._spanned_execute_one(call, decision)
            finally:
                timing["seconds"] = time.monotonic() - started

        try:
            executor.enqueue(call, run_prestarted, start_immediately=True)
        except Exception:
            return False
        self._prestarted_tools[call.id] = {"call": call, "timing": timing}
        self._emit("tool_call_prestarted", call_id=call.id, name=call.name)
        return True

    def _discard_prestarted_tools(self, reason: str) -> int:
        """废弃尚未被工具批认领的提前起跑槽位并记墓碑事件。"""
        pending = list(self._prestarted_tools)
        self._prestarted_tools = {}
        executor = self._stream_executor
        if not pending or executor is None:
            return 0
        discarded = 0
        for call_id in pending:
            if executor.discard(call_id, reason):
                discarded += 1
                self._last_tombstones.append(call_id)
                self._emit("tool_tombstoned", call_id=call_id, reason=reason)
        return discarded

    def _claim_prestarted_tool(self, call: ToolCall) -> ToolResult | None:
        """认领提前起跑结果；参数指纹不符或槽位已成墓碑返回 None。"""
        entry = self._prestarted_tools.pop(call.id, None)
        if entry is None:
            return None
        stored = entry.get("call")
        if (not isinstance(stored, ToolCall) or stored.name != call.name
                or dict(stored.arguments) != dict(call.arguments)):
            if self._stream_executor is not None and self._stream_executor.discard(
                    call.id, "argument_mismatch"):
                self._last_tombstones.append(call.id)
                self._emit("tool_tombstoned", call_id=call.id, reason="argument_mismatch")
            return None
        executor = self._stream_executor
        if executor is None:
            return None
        result = executor.take_result(call.id, timeout=120.0)
        if result is None:
            self._last_tombstones.append(call.id)
            self._emit("tool_tombstoned", call_id=call.id, reason="prestart_unavailable")
            return None
        seconds = float(entry.get("timing", {}).get("seconds", 0.0) or 0.0)
        if seconds > 0:
            self._tool_timings[call.id] = seconds
        self._emit("tool_call_prestart_consumed", call_id=call.id, name=call.name)
        return result

    def run_startup_prefetch(self) -> Any:
        """A13：启动时并行预取互不依赖的资源，只执行一次。

        返回 PrefetchBatch 或 None；单项异常记录在结果里，不抛给调用方。
        结果保存在 ``self.prefetch_results``，供工具/适配器按需读取。
        """
        tasks = getattr(self, "_prefetch_tasks", None)
        if not tasks:
            return self.prefetch_results
        if getattr(self, "_prefetch_ran", False):
            return self.prefetch_results
        self._prefetch_ran = True
        try:
            batch = ParallelPrefetcher(tasks).run()
        except Exception as exc:  # noqa: BLE001 - 预取失败不得阻断主循环
            self._emit("startup_prefetch", ok=False,
                       error=f"{type(exc).__name__}: {exc}"[:300])
            return self.prefetch_results
        self.prefetch_results = batch
        self._emit("startup_prefetch", ok=True, **batch.to_event())
        return batch

    @classmethod
    def from_deps(cls, deps: RuntimeDeps, messages: list[dict[str, Any]],
                  **kwargs: Any) -> "AgentRuntime":
        """A4：通过统一依赖门面构造运行时，所有可替换项来自 deps。"""
        if not isinstance(deps, RuntimeDeps):
            raise TypeError("deps must be a RuntimeDeps")
        if "deps" in kwargs:
            raise TypeError("pass deps positionally or via keyword, not both")
        return cls(deps.model, deps.tools, messages, deps=deps, **kwargs)

    def state_snapshot(self, **fields: Any) -> Any:
        """A3：把当前运行状态固化为一等不可变快照，供日志/恢复比对。"""
        base: dict[str, Any] = {
            "run_id": getattr(self, "run_id", ""),
            "session_id": getattr(self, "session_id", ""),
            "turn": getattr(self, "_turns_seen", 0),
        }
        base.update(fields)
        return self.lifecycle.snapshot(**base)

    def _span_stack(self) -> list[SpanHandle]:
        stack = getattr(self._span_local, "stack", None)
        if stack is None:
            stack = []
            self._span_local.stack = stack
        return stack

    def _push_span(self, name: str, *,
                   parent_span_id: str | None = None,
                   attributes: Mapping[str, Any] | None = None) -> SpanHandle:
        """开一个子 span 并压当前线程栈；缺省父 span 为栈顶或根 span。"""
        stack = self._span_stack()
        parent = (parent_span_id if parent_span_id is not None
                  else (stack[-1].span_id if stack else self.root_span_id))
        handle = self.span_recorder.start(name, parent, attributes)
        stack.append(handle)
        return handle

    def _pop_span(self, handle: SpanHandle, *, status: str = "ok",
                  error: str = "") -> None:
        stack = getattr(self._span_local, "stack", None)
        if isinstance(stack, list):
            for index in range(len(stack) - 1, -1, -1):
                if stack[index].span_id == handle.span_id:
                    del stack[index]
                    break
        self.span_recorder.finish(handle, status=status, error=error)

    def _current_span_handle(self) -> SpanHandle | None:
        stack = getattr(self._span_local, "stack", None)
        if isinstance(stack, list) and stack:
            return stack[-1]
        return None

    def _current_span_id(self) -> str:
        handle = self._current_span_handle()
        if handle is not None:
            return handle.span_id
        root = getattr(self, "root_span_id", "")
        return str(root or "")

    def _current_parent_span_id(self) -> str:
        handle = self._current_span_handle()
        if handle is not None:
            return handle.parent_span_id
        return ""

    def finish_trace(self, *, status: str = "ok", error: str = "") -> None:
        """收尾根 span（幂等）；运行结束或导出前调用。"""
        handle = getattr(self, "_root_span", None)
        if handle is not None:
            self.span_recorder.finish(handle, status=status, error=error)

    def export_traces(self, **kwargs: Any) -> dict[str, Any]:
        """可选 OTLP 导出当前 span 记录（默认不联网，失败不抛异常）。"""
        self.finish_trace()
        return export_spans(self.span_recorder.spans(), **kwargs)

    def termination_for(self, result: RunResult) -> Termination:
        """按当前阶段与墓碑记录把运行结果归类成统一终止语义。"""
        return classify_termination(
            result.status,
            phase=self._phase,
            error_kind=getattr(result, "error_kind", "") or "",
            tombstones=tuple(self._last_tombstones),
            detail=getattr(result, "error", "") or "",
        )

    def emit_event(self, kind: str, **payload: Any) -> None:
        """Append an adapter-owned probe without letting observation stop the run."""
        try:
            self._emit(kind, **payload)
        except Exception:
            return

    def _emit_diagnostic(self, kind: str, **payload: Any) -> None:
        """Emit one allowlisted non-critical diagnostic without affecting a run."""
        if not self._diagnostics_enabled:
            return
        if must_flush(kind):
            self._diagnostics.note_drop()
            return
        self._diagnostics.emit(kind, **payload)

    def _emit_budget_snapshot(self, phase: str, **details: Any) -> None:
        try:
            if not self._diagnostics_enabled:
                return
            budget = self.request_budget
            payload = dict(details)
            payload.update({
                "phase": phase,
                "max_attempts": budget.max_attempts,
                "attempts_used": budget.attempts_used,
                "attempts_remaining": budget.attempts_remaining,
                "max_tokens": budget.max_tokens,
                "tokens_used": budget.tokens_used,
                "tokens_reserved": budget.tokens_reserved,
                "tokens_remaining": budget.tokens_remaining,
            })
            self._emit_diagnostic("budget_snapshot", **payload)
        except Exception:
            try:
                self._diagnostics.note_drop()
            except Exception:
                pass

    def _diagnostic_model_request_started(self, purpose: str) -> int | None:
        try:
            if not self._diagnostics_enabled:
                return None
            with self._diagnostic_request_lock:
                self._diagnostic_request_count += 1
                request_number = self._diagnostic_request_count
            self._emit_diagnostic(
                "model_attempt", scope="logical", phase="started",
                request=request_number, purpose=purpose)
            return request_number
        except Exception:
            try:
                self._diagnostics.note_drop()
            except Exception:
                pass
            return None

    def _diagnostic_model_request_finished(
            self, request_number: int | None, phase: str,
            error_category: str | None = None) -> None:
        if request_number is None:
            return
        try:
            self._emit_diagnostic(
                "model_attempt", scope="logical", phase=phase,
                request=request_number, error_category=error_category)
        except Exception:
            try:
                self._diagnostics.note_drop()
            except Exception:
                pass

    def _apply_model_window(self, capabilities: ModelCapabilities | None,
                            window: int | None) -> None:
        """Keep the physical limit, compaction triggers and the request snapshot in sync."""
        self._model_capabilities = capabilities
        self.context_window_tokens = window
        budget = self._explicit_compact_budget
        self.compact_budget_tokens = (window if budget is None else
                                      min(budget, window) if window is not None else budget)
        self._micro_compact_min_tokens = _micro_compact_token_threshold(
            window, self._micro_compact_window_ratio)
        self._last_provider_input_tokens = None

    def _model_observation_callback(self, request_number: int | None):
        try:
            if (request_number is None or type(request_number) is not int
                    or request_number < 1 or not self._diagnostics_enabled):
                return None
        except Exception:
            try:
                self._diagnostics.note_drop()
            except Exception:
                pass
            return None

        def observe(kind: str, payload: Mapping[str, Any]) -> None:
            try:
                if (type(kind) is not str
                        or kind not in {"model_attempt", "model_retry"}
                        or not isinstance(payload, Mapping)):
                    raise ValueError("unsupported model observation")
                if kind == "model_attempt":
                    attempt = payload.get("attempt")
                    if (payload.get("phase") != "started"
                            or type(attempt) is not int
                            or not 1 <= attempt <= (1 << 53) - 1):
                        raise ValueError("invalid model attempt observation")
                    safe_payload = {
                        "scope": "adapter", "request": request_number,
                        "phase": "started", "attempt": attempt,
                    }
                else:
                    attempt = payload.get("attempt")
                    next_attempt = payload.get("next_attempt")
                    delay = payload.get("delay_seconds")
                    category = payload.get("error_category")
                    error_categories = {item.value for item in ModelErrorKind}
                    if (type(attempt) is not int or type(next_attempt) is not int
                            or not 1 <= attempt < (1 << 53) - 1
                            or next_attempt != attempt + 1
                            or type(delay) not in (int, float)
                            or not math.isfinite(delay) or not 0 <= delay <= 86_400
                            or type(category) is not str
                            or category not in error_categories):
                        raise ValueError("invalid model retry observation")
                    safe_payload = {
                        "scope": "adapter", "request": request_number,
                        "attempt": attempt, "next_attempt": next_attempt,
                        "delay_seconds": delay, "error_category": category,
                    }
                self._emit_diagnostic(kind, **safe_payload)
            except Exception:
                try:
                    self._diagnostics.note_drop()
                except Exception:
                    pass

        return observe

    def _emit_diagnostics_summary(self) -> None:
        try:
            if not self._diagnostics_enabled:
                return
            with self._event_lock:
                total_journal_dropped = self._dropped_events
                journal_dropped = self._diagnostic_journal_drops
            ordinary_dropped = max(0, total_journal_dropped - journal_dropped)
            diagnostic_dropped = self._diagnostics.dropped_events
            self._emit_diagnostic(
                "diagnostics_summary",
                dropped_events=ordinary_dropped,
                diagnostic_dropped_events=diagnostic_dropped,
                journal_dropped_events=journal_dropped,
            )
        except Exception:
            try:
                self._diagnostics.note_drop()
            except Exception:
                pass

    def _observe_lifecycle(self, previous: LifecycleState,
                           target: LifecycleState) -> None:
        """Record one legal lifecycle transition. Observation never decides."""
        if self.journal is not None and getattr(self, "_journal_run_finished", False):
            return
        try:
            self._emit("lifecycle_transition", previous=previous.value,
                       target=target.value, turn=getattr(self, "_turns_seen", 0))
        except Exception:
            pass

    def _emit(self, kind: str, **payload: Any) -> None:
        parent = getattr(_observer, "event", None)
        if parent is not None and parent.run_id == self.run_id:
            # One generation only. A timed-out observer must not inject a
            # stale probe into a subsequent delivery or wait on its caller.
            with self._event_lock:
                if self._draining_probes or parent is not self._observed_event:
                    self._dropped_events += 1
                else:
                    self._observer_probes.append((kind, payload))
            return
        self._publish(kind, payload)

    def _flush_event_buffer(self) -> None:
        self._publish(None, {})

    def _publish(self, kind: str | None, payload: dict[str, Any]) -> None:
        # Serialize assignment through delivery, not just sequence allocation.
        # Producers backpressure here. No mutex is held during IO or callbacks.
        with self._publish_gate:
            self._publish_gate.wait_for(lambda: not self._publishing)
            self._publishing = True
        try:
            if kind is None:
                self._flush_pending()
            else:
                self._record_event(kind, **payload)
            if self._observer_probes:
                self._draining_probes = True
                for probe, fields in self._observer_probes:
                    self._record_event(probe, **fields)
                self._flush_pending()
        finally:
            with self._publish_gate:
                self._observer_probes.clear()
                self._draining_probes = False
                self._publishing = False
                self._publish_gate.notify_all()

    def _record_event(self, kind: str, **payload: Any) -> None:
        """Emit a runtime event; persistence follows the critical/non-critical policy.

        职责：构造事件并按事件级别决定落盘时机。前置：journal 满足 RuntimeJournal
        协议。易误解点：``must_flush`` 判定的关键事件在返回前直写库（立即可见，
        写失败按 fail-closed 记入 ``_journal_error``）；非关键事件在批量关闭
        （``event_batch_size=1``）时逐条落盘并立即可见，批量开启时进入缓冲，在批次末
        或显式 flush 时落库，``on_event`` 对这类事件变为「本轮末可见」。非关键落盘
        失败只累加 ``_dropped_events``，不污染 ``_journal_error``。
        """
        event_id = self._uuid_factory()
        payload.setdefault("trace_id", getattr(self, "trace_id", None))
        payload.setdefault("parent_run_id", getattr(self, "parent_run_id", None))
        current_span = getattr(self, "_current_span_id", None)
        if callable(current_span):
            payload.setdefault("span_id", current_span())
            payload.setdefault("parent_span_id", self._current_parent_span_id())
        critical = must_flush(kind)
        pending_batch: list[RuntimeEvent] = []
        with self._event_lock:
            self._sequence += 1
            event = RuntimeEvent(
                event_id=event_id,
                session_id=self.session_id,
                run_id=self.run_id,
                turn_id=self._turn_id,
                sequence=self._sequence,
                kind=kind,
                payload=payload,
            )
            if self.journal is not None and not critical and self._event_batch_size > 1:
                self._event_buffer.append(event)
                if len(self._event_buffer) >= self._event_batch_size:
                    pending_batch = self._event_buffer
                    self._event_buffer = []
                else:
                    return
        if self.journal is None:
            self._deliver_hook(event)
            return
        if critical:
            # 关键事件：先刷出已缓冲的非关键事件，再直写；失败 fail-closed。
            self._flush_pending()
            try:
                event = self.journal.append_event(event)
            except Exception as exc:
                with self._event_lock:
                    self._journal_error = f"runtime journal failed: {type(exc).__name__}: {exc}"[:1000]
                return
            with self._event_lock:
                self._sequence = max(self._sequence, event.sequence)
            self._deliver_hook(event)
            return
        if pending_batch:
            self._persist_event_batch(pending_batch)
            return
        # 默认逐条路径：成功后立即可见；非关键失败只计数，不否决运行。
        try:
            event = self.journal.append_event(event)
        except Exception:
            with self._event_lock:
                self._dropped_events += 1
                if is_diagnostic_event(kind):
                    self._diagnostic_journal_drops += 1
            self._deliver_unpersisted_control(event)
            return
        with self._event_lock:
            self._sequence = max(self._sequence, event.sequence)
        self._deliver_hook(event)

    def _flush_pending(self) -> None:
        """Persist buffered non-critical events in one batch; failures degrade by count.

        职责：把缓冲的非关键事件一次性批量落库。无缓冲则直接返回。前置：journal 已
        注入。易误解点：缓冲内不含关键事件（关键已在 ``_emit`` 直写）；批量失败时整批
        非关键事件丢弃并累加 ``_dropped_events``，不重试、不进 ``_journal_error``；
        成功后把运行时序列回填为库内最后一个连续号，并对每条投递 hook。
        """
        with self._event_lock:
            if not self._event_buffer:
                return
            pending = self._event_buffer
            self._event_buffer = []
        self._persist_event_batch(pending)

    def _persist_event_batch(self, pending: list[RuntimeEvent]) -> None:
        try:
            persisted = self.journal.append_events(pending)
        except Exception:
            with self._event_lock:
                self._dropped_events += len(pending)
                self._diagnostic_journal_drops += sum(
                    is_diagnostic_event(event.kind) for event in pending)
            for item in pending:
                self._deliver_unpersisted_control(item)
            return
        if persisted:
            with self._event_lock:
                self._sequence = max(self._sequence, persisted[-1].sequence)
        for event in persisted:
            self._deliver_hook(event)

    def _deliver_unpersisted_control(self, event: RuntimeEvent) -> None:
        # Losing the journal copy must not leave an invalid live draft visible.
        if event.kind in {"message_tombstoned", "message_committed", "tool_batch_summary"}:
            self._deliver_hook(replace(event, payload={**event.payload, "persisted": False}))

    def _deliver_hook(self, event: RuntimeEvent) -> None:
        # A failed append did not reserve a database position. Keep live order
        # monotone and retain the durable cursor when the two diverge.
        if event.sequence <= self._last_live_sequence:
            event = replace(event, sequence=self._last_live_sequence + 1,
                            payload={**event.payload, "journal_sequence": event.sequence})
        self._last_live_sequence = event.sequence
        with self._event_lock:
            self._observed_event = event
        try:
            self._notify_consumers(event)
        finally:
            with self._event_lock:
                self._observed_event = None

    def _notify_consumers(self, event: RuntimeEvent) -> None:
        try:
            self.hooks.call("on_event", event)
        except Exception:
            # Event consumers are observers; their failures cannot corrupt or stop a run.
            pass
        with self._event_lock:
            listeners = tuple(self._event_listeners)
        for listener in listeners:
            try:
                _notify_observer(listener, event)
            except Exception:
                continue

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
            self._emit("checkpoint_saved", trigger=trigger, turn=turn,
                       unfinished_calls=len(state["unfinished_calls"]),
                       pending_approvals=len(state["pending_approvals"]))
            try:
                self.hooks.call("checkpoint_saved", CheckpointHookContext(
                    self.session_id, self.run_id, trigger, turn))
            except Exception:
                pass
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

