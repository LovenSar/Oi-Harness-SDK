"""把 Goal 的一个 beat 接入现有 TaskDriver 持久任务生命周期。"""
from __future__ import annotations

from dataclasses import replace
import inspect
import math
from typing import Any, Mapping

from .budget import RequestAttemptBudget
from .goal import (
    GoalController,
    GoalDecision,
    GoalState,
    _PAUSE_STATUSES,
    _PENDING_TASK_START_REASON,
    _TERMINAL_STATUSES,
    _check_counter,
)
from .handoff_confirmation import HandoffConfirmation
from .task_driver import TaskAdapter, TaskDriver, TurnDecision


_GOAL_STATUSES = frozenset({
    "running",
    "completed",
    "paused",
    "waiting_approval",
    "needs_reconciliation",
    "failed",
    "cancelled",
    "deadline",
    "budget_exhausted",
})

_TASK_TERMINAL_STATUSES = frozenset({"completed", "cancelled", "failed"})
_BUDGET_PRESERVED_DECISION_STATUSES = frozenset({
    "completed", "paused", "waiting_approval", "needs_reconciliation",
    "cancelled",
})

# pending_task_commit 用 ``(desired Goal status, pending task status)`` 表示
# 两个介质之间的一次预期提交。恢复只接受已经被当前提交路径证明过的组合，
# 其余组合必须停在对账状态，不能把未知状态当成可重放的任务进展。
_PENDING_STATUS_PAIRS = frozenset({
    ("running", "running"),
    ("paused", "running"),
    ("waiting_approval", "waiting_approval"),
    ("needs_reconciliation", "needs_reconciliation"),
    ("needs_reconciliation", "completed"),
    ("needs_reconciliation", "running"),
    ("needs_reconciliation", "failed"),
    ("completed", "completed"),
    ("cancelled", "cancelled"),
    ("failed", "failed"),
    ("failed", "running"),
    ("deadline", "failed"),
    ("deadline", "running"),
    ("budget_exhausted", "failed"),
    ("budget_exhausted", "running"),
})
_PENDING_FAILURE_GOAL_STATUSES = frozenset({
    "budget_exhausted", "failed", "deadline",
})

_CHECKPOINT_FAILURE_CLASSIFICATIONS = {
    "budget": "BUDGET_EXCEEDED",
    "model_refusal": "MODEL_REFUSAL",
    "provider_content_filter": "PROVIDER_CONTENT_FILTER",
    "content_filter": "PROVIDER_CONTENT_FILTER",
    "incomplete_reasoning": "INCOMPLETE_REASONING",
    "transport_error": "TRANSPORT_ERROR",
    "missing_authorization": "MISSING_AUTHORIZATION",
    "ambiguous_request": "AMBIGUOUS_REQUEST",
    "capability_gap": "CAPABILITY_GAP",
    "format_error": "FORMAT_ERROR",
}


def _goal_status_value(status: Any) -> str | None:
    if isinstance(status, str):
        value = status
    else:
        value = getattr(status, "value", None)
    return value if isinstance(value, str) and value in _GOAL_STATUSES else None


def _task_status_for_decision(decision: GoalDecision) -> str:
    """把一个 GoalDecision 映射为 TaskStorage 接受的状态。"""
    status = _goal_status_value(decision.status)
    if status == "completed":
        return "completed" if decision.verified else "failed"
    if status in {"failed", "deadline", "budget_exhausted"}:
        return "failed"
    if status == "cancelled":
        return "cancelled"
    if status == "waiting_approval":
        return "waiting_approval"
    if status == "needs_reconciliation":
        return "needs_reconciliation"
    if status in {"paused", "running"}:
        return "running"
    return "failed"


def _task_status_for_goal_status(status: str) -> str:
    if status not in _GOAL_STATUSES:
        return "failed"
    if status in {"completed"}:
        return "completed"
    if status in {"cancelled"}:
        return "cancelled"
    if status in {"waiting_approval", "needs_reconciliation"}:
        return status
    if status in {"deadline", "budget_exhausted", "failed"}:
        return "failed"
    return "running"


def _validate_task_deadline(value: Any) -> None:
    if type(value) not in (int, float):
        raise ValueError(
            "task_deadline must be a positive finite int or float"
        )
    try:
        valid = math.isfinite(value)
    except (OverflowError, TypeError):
        valid = False
    if not valid or value <= 0:
        raise ValueError(
            "task_deadline must be a positive finite int or float"
        )


def _min_non_none(*values: Any) -> Any:
    limits = [value for value in values if value is not None]
    return min(limits) if limits else None


class _GoalTaskBridge(TaskAdapter):
    """只把 GoalAdapter 的一个决策翻译成一个 TaskDriver work unit。"""

    def __init__(self, runner: "DurableGoalRunner",
                 forced_status: str | None = None,
                 forced_reason: str = "",
                 max_beats: int | None = None,
                 handoff_confirmed_during_runtime: bool = False) -> None:
        self.runner = runner
        self.controller = runner.controller
        self.goal_adapter = runner.controller.adapter
        self._handoff_confirmed_during_runtime = bool(
            handoff_confirmed_during_runtime)
        self.session_id = runner.session_id
        self.task_id = runner.task_id
        self.request_id = runner.request_id
        self._forced_status = forced_status
        self._forced_reason = forced_reason
        self.max_beats = max_beats
        self._decision: GoalDecision | None = None
        self.runtime_status: str | None = None
        self.runtime: Any = None
        self._listener_runtime: Any = None
        self._listener_attached = False
        self.request_budget: Any = None
        self.synthetic = forced_status is not None
        self.stale = False
        self.cancelled = False

    def task_budget(self) -> Mapping[str, Any]:
        return dict(self.runner.task_budget)

    def task_deadline(self) -> int | float | None:
        return self.runner.task_deadline

    @staticmethod
    def _accepts_resume_plan(adapter: Any) -> bool:
        return _GoalTaskBridge._accepts_keyword(adapter, "resume_plan")

    @staticmethod
    def _accepts_request_budget(adapter: Any) -> bool:
        return _GoalTaskBridge._accepts_keyword(adapter, "request_budget")

    @staticmethod
    def _accepts_keyword(adapter: Any, name: str) -> bool:
        try:
            signature = inspect.signature(adapter.build_runtime)
        except (TypeError, ValueError):
            return False
        parameter = signature.parameters.get(name)
        if parameter is not None:
            return parameter.kind in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
        return any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in signature.parameters.values()
        )

    @staticmethod
    def _resume_budget_value(source: Mapping[str, Any], name: str,
                             *, counter: bool) -> tuple[bool, int | None]:
        if name not in source:
            return True, 0 if counter else None
        value = source[name]
        if value is None:
            return True, 0 if counter else None
        if type(value) is not int or value < 0:
            return False, None
        return True, value

    def _restore_request_budget(self, resume_plan: Any) -> None:
        if not isinstance(resume_plan, Mapping):
            return
        try:
            snapshot = resume_plan.get("budget")
            if isinstance(snapshot, RequestAttemptBudget):
                snapshot = {
                    "max_attempts": snapshot.max_attempts,
                    "max_tokens": snapshot.max_tokens,
                    "attempts_used": snapshot.attempts_used,
                    "tokens_used": snapshot.tokens_used,
                }
            elif not isinstance(snapshot, Mapping):
                return
            if not any(name in snapshot for name in ("max_attempts", "max_tokens")):
                return

            existing = getattr(self.runner, "request_budget", None)
            if existing is not None:
                existing_usage = (
                    getattr(existing, "attempts_used"),
                    getattr(existing, "tokens_used"),
                )
                if (any(type(value) is not int for value in existing_usage)
                        or existing_usage != (0, 0)
                        or not any(name in snapshot
                                   for name in ("attempts_used", "tokens_used"))):
                    return

            valid, max_attempts = self._resume_budget_value(
                snapshot, "max_attempts", counter=False)
            if not valid:
                return
            valid, max_tokens = self._resume_budget_value(
                snapshot, "max_tokens", counter=False)
            if not valid:
                return
            valid, attempts_used = self._resume_budget_value(
                snapshot, "attempts_used", counter=True)
            if not valid:
                return
            valid, tokens_used = self._resume_budget_value(
                snapshot, "tokens_used", counter=True)
            if not valid:
                return

            goal_max_tokens = self.controller.spec.max_tokens
            max_attempts = _min_non_none(
                max_attempts,
                self.runner.task_budget.get("max_attempts"),
            )
            max_tokens = _min_non_none(
                max_tokens,
                goal_max_tokens,
                self.runner.task_budget.get("max_tokens"),
            )
            if max_attempts is None and max_tokens is None:
                return
            recovered = RequestAttemptBudget(
                max_attempts=max_attempts,
                max_tokens=max_tokens,
                initial_attempts=attempts_used,
                initial_tokens_used=tokens_used,
            )
            self.request_budget = recovered
            self.runner.request_budget = recovered
        except Exception:
            # 恢复快照是提示数据；非法字段不能覆盖现有预算或阻断恢复。
            return

    @staticmethod
    def _strict_counter(value: Any) -> bool:
        return type(value) is int and value >= 0

    @classmethod
    def _budget_snapshot_incomplete(cls, resume_plan: Any) -> bool:
        """Goal恢复边界对有限预算采取fail-closed，禁止未知用量按零继续。"""
        if not isinstance(resume_plan, Mapping):
            return False
        snapshot: Any = None
        checkpoint = resume_plan.get("checkpoint")
        if isinstance(checkpoint, Mapping):
            state = checkpoint.get("state")
            if isinstance(state, Mapping):
                snapshot = state.get("budget")
        if snapshot is None:
            snapshot = resume_plan.get("budget")
        if isinstance(snapshot, RequestAttemptBudget):
            return not (
                (snapshot.max_tokens is None
                 or cls._strict_counter(snapshot.max_tokens))
                and (snapshot.max_tokens is None
                     or cls._strict_counter(snapshot.tokens_used))
                and (snapshot.max_attempts is None
                     or cls._strict_counter(snapshot.max_attempts))
                and (snapshot.max_attempts is None
                     or cls._strict_counter(snapshot.attempts_used))
            )
        if not isinstance(snapshot, Mapping):
            return False
        for limit_name, counter_names in (
                ("max_tokens", ("tokens_used",)),
                ("max_attempts", ("attempts_used", "request_attempts")),
        ):
            if limit_name not in snapshot or snapshot.get(limit_name) is None:
                continue
            limit = snapshot.get(limit_name)
            if not cls._strict_counter(limit):
                return True
            counter_name = next(
                (name for name in counter_names if name in snapshot), None)
            if counter_name is None or not cls._strict_counter(snapshot.get(counter_name)):
                return True
        return False

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None,
                      request_budget: Any = None) -> Any:
        self.controller._handoff_confirmed_during_runtime = False
        if self._forced_status is not None:
            return None
        if self._budget_snapshot_incomplete(resume_plan):
            self._forced_status = "needs_reconciliation"
            self._forced_reason = "budget_snapshot_incomplete"
            return None
        if request_budget is not None:
            self.request_budget = request_budget
            self.runner.request_budget = request_budget
        else:
            if not getattr(self.runner, "_budget_revision_resume", False):
                self._restore_request_budget(resume_plan)
            if self.runner.request_budget is not None:
                request_budget = self.runner.request_budget
        self.controller._handoff_failed = False
        self.controller._handoff_triggered = False
        self.controller._handoff_repeat_blocked = False
        kwargs = {"cancel_event": cancel_event}
        if self.controller.contract_bundle is not None:
            # Contract-bound runs receive only the engineer projection.  The
            # full Goal context remains in the advisor/controller process.
            kwargs["goal_context"] = None
            kwargs["engineer_context"] = self.controller.engineer_context()
            state = self.controller._require_state()
            handoff = self.controller.contract_bundle.context_handoff
            if handoff is not None and not state.handoff_confirmed:
                if not self._accepts_keyword(
                        self.goal_adapter,
                        "handoff_confirmation_required"):
                    raise RuntimeError(
                        "pending context handoff requires a response-level "
                        "confirmation adapter"
                    )
                kwargs["handoff_confirmation_required"] = True
        else:
            kwargs["goal_context"] = self.controller.goal_context()
        if self._accepts_resume_plan(self.goal_adapter):
            kwargs["resume_plan"] = resume_plan
        if request_budget is not None:
            if not self._accepts_request_budget(self.goal_adapter):
                raise RuntimeError(
                    "GoalAdapter.build_runtime must accept request_budget "
                    "when a request budget is configured"
                )
            kwargs["request_budget"] = request_budget
        # 不用捕获 TypeError 回退；适配器内部 TypeError 必须进入失败快照。
        self.runtime = self.goal_adapter.build_runtime(**kwargs)
        self._bind_runtime_listener(self.runtime)
        self.controller._handoff_confirmed_during_runtime = (
            self._handoff_confirmed_during_runtime
            and self.runtime is not None
        )
        if self.request_budget is None and self.runtime is not None:
            runtime_budget = getattr(self.runtime, "request_budget", None)
            if runtime_budget is not None:
                self.request_budget = runtime_budget
                self.runner.request_budget = runtime_budget
        if request_budget is not None:
            runtime_budget = getattr(self.runtime, "request_budget", None)
            if runtime_budget is not request_budget:
                raise RuntimeError(
                    "durable Goal runtime must use the injected request budget"
                )
        return self.runtime

    def before_runtime_start(self, task_id: str, generation: int) -> None:
        """在 runtime.run 前写入受限启动意图。"""
        task = self.runner._task()
        if (task is None
                or task.get("task_id") != task_id
                or task.get("generation") != generation):
            raise RuntimeError("pending task start identity is invalid")
        checkpoint_ref = task.get("checkpoint_ref", "")
        if not isinstance(checkpoint_ref, str):
            raise RuntimeError("pending task start checkpoint is invalid")
        # TaskDriver may renew the SQLite generation immediately before this
        # hook. Bind the Goal snapshot to that authoritative generation before
        # the pending-start write so both records advance in one state write.
        self.runner._sync_task_binding({
            "task_id": task_id, "generation": generation,
        })
        self.runner._prepare_pending_task_start(
            task_id, generation, checkpoint_ref, _PENDING_TASK_START_REASON,
        )

    def _bind_runtime_listener(self, runtime: Any) -> None:
        """让 Durable beat 复用 GoalController 的现有运行时事件边界。"""
        self._unbind_runtime_listener()
        self.runtime = runtime
        if runtime is None:
            return
        add_listener = getattr(runtime, "add_event_listener", None)
        if not callable(add_listener):
            return
        try:
            add_listener(self.controller._on_runtime_event)
        except Exception:
            remove_listener = getattr(runtime, "remove_event_listener", None)
            if callable(remove_listener):
                try:
                    remove_listener(self.controller._on_runtime_event)
                except Exception:
                    pass
            raise RuntimeError(
                "durable Goal runtime event listener registration failed"
            )
        self.controller._active_runtime = runtime
        self._listener_runtime = runtime
        self._listener_attached = True

    def _unbind_runtime_listener(self) -> None:
        runtime = self._listener_runtime
        if runtime is not None and self._listener_attached:
            remove_listener = getattr(runtime, "remove_event_listener", None)
            if callable(remove_listener):
                try:
                    remove_listener(self.controller._on_runtime_event)
                except Exception:
                    pass
        self._listener_runtime = None
        self._listener_attached = False
        if getattr(self.controller, "_active_runtime", None) is runtime:
            self.controller._active_runtime = None

    def cleanup_runtime_listener(self) -> None:
        """在一个 TaskDriver work unit 完成后释放临时事件绑定。"""
        self._unbind_runtime_listener()
        self.controller._handoff_confirmed_during_runtime = False

    @property
    def decision(self) -> GoalDecision | None:
        return self._decision

    def _turn_for_decision(self, decision: GoalDecision) -> TurnDecision:
        self._decision = decision
        return TurnDecision(
            True,
            _task_status_for_decision(decision),
            decision.reason,
            decision.checkpoint_ref,
        )

    def handle_result(self, result: Any) -> TurnDecision:
        if self.controller._handoff_failed:
            return self._turn_for_decision(GoalDecision(
                stop=True, status="needs_reconciliation",
                phase="context_handoff", next_action="recover",
                reason=self.controller._require_state().reason,
            ))
        if self.controller._handoff_triggered:
            reason = (
                self.controller._require_state().reason
                if self.controller._handoff_repeat_blocked
                else "context handoff requires takeover"
            )
            return self._turn_for_decision(GoalDecision(
                stop=True, status="paused", phase="context_handoff",
                next_action="takeover", reason=reason,
            ))
        bundle = self.controller.contract_bundle
        pending_confirmation = (
            bundle is not None
            and bundle.context_handoff is not None
            and not self.controller._require_state().handoff_confirmed
        )
        runtime_status = (
            result.get("status") if isinstance(result, Mapping)
            else getattr(result, "status", None)
        )
        self.runtime_status = (
            "completed" if _goal_status_value(runtime_status) == "completed"
            else None
        )
        decision = self.goal_adapter.handle_result(result)
        if not isinstance(decision, GoalDecision):
            raise TypeError("adapter must return GoalDecision")
        if pending_confirmation and decision.handoff_confirmation is None:
            if decision.failure_classification:
                return self._turn_for_decision(replace(decision, stop=True))
            return self._turn_for_decision(GoalDecision(
                stop=True,
                status="needs_reconciliation",
                phase="context_handoff",
                next_action="recover",
                reason="handoff_confirmation_response_missing",
            ))
        return self._turn_for_decision(decision)

    def handle_skip(self) -> TurnDecision:
        if self._forced_status is not None:
            return TurnDecision(
                True,
                _task_status_for_goal_status(self._forced_status),
                self._forced_reason,
            )
        decision = self.goal_adapter.handle_skip()
        if not isinstance(decision, GoalDecision):
            raise TypeError("adapter must return GoalDecision")
        return self._turn_for_decision(decision)

    def on_cancelled(self) -> None:
        # GoalController._finish 负责唯一一次领域取消回调；TaskDriver 这里只留痕。
        self.cancelled = True

    def on_stale_generation(self) -> None:
        self.stale = True

    def before_task_commit(self, task_id: str, expected_generation: int,
                           decision: TurnDecision) -> TurnDecision:
        """在 TaskDriver 提交前写入受限 Goal 提交意图。"""
        if self._forced_status is not None:
            goal_decision = GoalDecision(
                True,
                self._forced_status,
                reason=self._forced_reason,
                checkpoint_ref=decision.checkpoint_ref,
            )
        elif self._decision is not None:
            goal_decision = self._decision
            if goal_decision.checkpoint_ref != decision.checkpoint_ref:
                goal_decision = replace(
                    goal_decision,
                    checkpoint_ref=decision.checkpoint_ref,
                )
        elif decision.task_status == "cancelled":
            goal_decision = GoalDecision(
                True, "cancelled", reason="cancelled",
                checkpoint_ref=decision.checkpoint_ref,
            )
        else:
            # 续跑计划已经在 TaskDriver 内部形成阻塞状态；它不是一次新的
            # GoalDecision，不应凭空制造提交意图。
            return
        return self.runner._prepare_pending_task_commit(
            task_id,
            expected_generation,
            decision,
            goal_decision,
            self.max_beats,
        )

    def commit_task_turn(self, task_id: str, expected_generation: int,
                         status: str, checkpoint_ref: str) -> bool:
        """Pair the task CAS with the prepared Goal snapshot when supported."""
        # 保留测试夹具和故障注入对实例级 commit_task_turn 替身的观察能力。
        if "commit_task_turn" in vars(self.runner.store):
            return bool(self.runner.store.commit_task_turn(
                task_id, expected_generation, status, checkpoint_ref,
            ))
        pending = self.controller._require_state().pending_task_commit
        commit = getattr(self.runner.store,
                         "commit_task_turn_with_goal_snapshot", None)
        if callable(commit) and isinstance(pending, Mapping):
            return bool(commit(
                task_id, expected_generation, status, checkpoint_ref,
                pending["desired_state"],
            ))
        return bool(self.runner.store.commit_task_turn(
            task_id, expected_generation, status, checkpoint_ref,
        ))


class DurableGoalRunner:
    """在 Goal JSON 快照和 TaskDriver 任务账本之间做最小编排。"""

    def __init__(self, controller: GoalController, store: Any, *,
                 session_id: str, task_id: str, request_id: str,
                 task_budget: Mapping[str, Any] | None = None,
                 task_deadline: int | float | None = None,
                 diagnostics: bool = True) -> None:
        if not isinstance(controller, GoalController):
            raise TypeError("controller must be a GoalController")
        if task_budget is not None and not isinstance(task_budget, Mapping):
            raise TypeError("task_budget must be a mapping or None")
        if task_deadline is not None:
            _validate_task_deadline(task_deadline)
        if type(diagnostics) is not bool:
            raise TypeError("diagnostics must be a boolean")
        self.controller = controller
        self.store = store
        self.session_id = session_id
        self.task_id = task_id
        self.request_id = request_id
        self._explicit_task_deadline = task_deadline is not None
        budget = {"max_beats": controller.spec.max_beats}
        if controller.spec.max_tokens is not None:
            budget["max_tokens"] = controller.spec.max_tokens
        if task_budget is not None:
            budget.update(dict(task_budget))
        # 账本和请求预算共用有效上限；双方都无上限时保留原有形态。
        max_tokens = _min_non_none(
            controller.spec.max_tokens,
            budget.get("max_tokens"),
        )
        if max_tokens is not None:
            budget["max_tokens"] = max_tokens
        self.task_budget = budget
        max_attempts = _min_non_none(self.task_budget.get("max_attempts"))
        self.request_budget: Any = (
            RequestAttemptBudget(
                max_attempts=max_attempts,
                max_tokens=max_tokens,
            )
            if max_attempts is not None or max_tokens is not None else None
        )
        self.task_deadline = (
            controller.spec.deadline if task_deadline is None else task_deadline
        )
        self.diagnostics = diagnostics
        self._state_write_failure: dict[str, Any] | None = None
        self._reconciliation_evidence: dict[str, Any] | None = None
        self._pending_intent_for_write: dict[str, Any] | None = None
        self._resume_gate_task_status: str | None = None
        self._goal_lease_active = False
        self._budget_revision_resume = False

    @staticmethod
    def _blocked_status(status: Any) -> str | None:
        value = _goal_status_value(status)
        if value in {"waiting_approval", "needs_reconciliation"}:
            return value
        return None

    @staticmethod
    def _blocked_reason(status: str) -> str:
        return ("reconciliation_required"
                if status == "needs_reconciliation" else status)

    @staticmethod
    def _task_binding_mismatch(state: Any,
                               task: Mapping[str, Any] | None) -> bool:
        bound_id = getattr(state, "task_id", "")
        bound_generation = getattr(state, "task_generation", None)
        if not bound_id and bound_generation is None:
            return False
        if task is None:
            return True
        return (bound_id != task.get("task_id")
                or bound_generation != task.get("generation"))

    def _sync_task_binding(self, outcome: Mapping[str, Any] | None = None) -> None:
        state = self.controller._require_state()
        task_id = outcome.get("task_id") if outcome is not None else None
        generation = outcome.get("generation") if outcome is not None else None
        if not isinstance(task_id, str) or type(generation) is not int:
            task = self._task()
            if task is None:
                return
            task_id = task.get("task_id")
            generation = task.get("generation")
        if isinstance(task_id, str) and type(generation) is int:
            state.task_id = task_id
            state.task_generation = generation

    def _preview_goal_state(self, decision: GoalDecision,
                            task_id: str, generation: int,
                            limit: int) -> GoalState:
        """在独立快照上预览一次决策，不触碰当前状态或运行时。"""
        current = self.controller._require_state()
        if current.pending_task_commit is not None:
            raise RuntimeError("another pending task commit is already present")
        preview_state = GoalState.from_dict(current.to_dict())
        preview_state.pending_task_start = None
        preview_state.beat_count += 1
        preview_controller = GoalController(
            self.controller.state_path,
            self.controller.spec,
            self.controller.adapter,
            clock=self.controller.clock,
        )
        preview_controller._state = preview_state
        preview_controller._handoff_failed = self.controller._handoff_failed
        preview_controller._handoff_triggered = self.controller._handoff_triggered
        preview_controller._apply_decision(decision)
        if (preview_state.status not in _TERMINAL_STATUSES
                and preview_state.status not in _PAUSE_STATUSES
                and preview_state.beat_count >= limit):
            preview_state.status = "budget_exhausted"
            preview_state.reason = "max_beats"
        preview_state.task_id = task_id
        preview_state.task_generation = generation
        preview_state.checkpoint_ref = decision.checkpoint_ref
        preview_state.revision = current.revision + 1
        return preview_state

    def _prepare_pending_task_commit(self, task_id: str,
                                     expected_generation: int,
                                     turn: TurnDecision,
                                     decision: GoalDecision,
                                     limit: int | None) -> TurnDecision:
        """在条件任务写入前原子保存安全、可重放的 Goal 意图。"""
        state = self.controller._require_state()
        if state.pending_task_commit is not None:
            raise RuntimeError("pending task commit is not empty")
        if task_id != self.task_id or type(expected_generation) is not int:
            raise RuntimeError("pending task commit identity is invalid")
        pending_start = state.pending_task_start
        if (pending_start is not None
                and (pending_start["task_id"] != task_id
                     or pending_start["generation"] != expected_generation)):
            raise RuntimeError("pending task start identity is invalid")
        effective_limit = self.controller.spec.max_beats if limit is None else limit
        effective_decision = decision
        if effective_decision.checkpoint_ref != turn.checkpoint_ref:
            effective_decision = replace(
                effective_decision,
                checkpoint_ref=turn.checkpoint_ref,
            )
        desired = self._preview_goal_state(
            effective_decision,
            task_id,
            expected_generation,
            effective_limit,
        )
        pending = {
            "task_id": task_id,
            "generation": expected_generation,
            "task_status": turn.task_status,
            "checkpoint_ref": turn.checkpoint_ref,
            "desired_state": desired.to_dict(),
        }
        validated = GoalState.from_dict({
            **state.to_dict(),
            "pending_task_commit": pending,
        })
        if validated.pending_task_commit is None:
            raise ValueError("pending task commit validation returned no value")
        pending = validated.pending_task_commit
        previous_pending_start = state.pending_task_start
        previous_pending = state.pending_task_commit
        previous_revision = state.revision
        state.pending_task_commit = pending
        state.pending_task_start = None
        try:
            self.controller._write_state()
        except BaseException:
            state.pending_task_start = previous_pending_start
            state.pending_task_commit = previous_pending
            state.revision = previous_revision
            raise
        return TurnDecision(
            turn.stop,
            turn.task_status,
            turn.reason,
            turn.checkpoint_ref,
        )

    def _prepare_pending_task_start(self, task_id: str,
                                    expected_generation: int,
                                    checkpoint_ref: str,
                                    reason: str) -> None:
        """在 runtime 启动前原子保存受限的跨介质启动意图。"""
        state = self.controller._require_state()
        if state.pending_task_start is not None:
            raise RuntimeError("pending task start is not empty")
        if state.pending_task_commit is not None:
            raise RuntimeError("pending task commit is already present")
        if task_id != self.task_id or type(expected_generation) is not int:
            raise RuntimeError("pending task start identity is invalid")
        pending = {
            "task_id": task_id,
            "generation": expected_generation,
            "checkpoint_ref": checkpoint_ref,
            "reason": reason,
        }
        validated = GoalState.from_dict({
            **state.to_dict(),
            "pending_task_start": pending,
        })
        if validated.pending_task_start is None:
            raise ValueError("pending task start validation returned no value")
        previous_pending = state.pending_task_start
        previous_revision = state.revision
        state.pending_task_start = validated.pending_task_start
        try:
            self.controller._write_state()
        except BaseException:
            state.pending_task_start = previous_pending
            state.revision = previous_revision
            raise

    @staticmethod
    def _pending_matches_task(pending: Mapping[str, Any],
                              task: Mapping[str, Any] | None) -> bool:
        task_status = (task.get("status") if task is not None else None)
        if task is not None and task_status is None:
            task_status = task.get("task_status")
        return task is not None and all((
            task.get("task_id") == pending.get("task_id"),
            task.get("generation") == pending.get("generation"),
            task_status == pending.get("task_status"),
            task.get("checkpoint_ref") == pending.get("checkpoint_ref"),
        ))

    def _pending_desired_matches_goal(self, state: Any,
                                      pending: Mapping[str, Any]) -> bool:
        try:
            desired = GoalState.from_dict(pending["desired_state"])
        except Exception:
            return False
        for name in (
                "goal_id", "objective", "acceptance", "intent_hash",
                "envelope_hash", "handoff_id"):
            if getattr(desired, name) != getattr(state, name):
                return False
        if desired.context_handoff != state.context_handoff:
            return False
        bundle = self.controller.contract_bundle
        if bundle is None or bundle.context_handoff is None:
            if (desired.handoff_confirmed or desired.handoff_confirmation_sha256
                    or state.handoff_confirmed
                    or state.handoff_confirmation_sha256):
                return False
            if desired.handoff_rollback != state.handoff_rollback:
                return False
        else:
            try:
                expected_confirmation = HandoffConfirmation.for_contract(
                    bundle.context_handoff,
                    bundle.intent_slice,
                    bundle.engineer_envelope,
                ).confirmation_sha256
            except Exception:
                return False
            if desired.handoff_confirmed:
                if desired.handoff_confirmation_sha256 != expected_confirmation:
                    return False
            elif desired.handoff_confirmation_sha256:
                return False
            confirmation_transition = (
                not state.handoff_confirmed
                and desired.handoff_confirmed
            )
            if (desired.handoff_confirmed != state.handoff_confirmed
                    and not confirmation_transition):
                return False
            if (desired.handoff_confirmation_sha256
                    != state.handoff_confirmation_sha256
                    and not confirmation_transition):
                return False
            if confirmation_transition:
                if desired.handoff_rollback is not None:
                    return False
            elif desired.handoff_rollback != state.handoff_rollback:
                return False
        if bundle is None or desired.status != "completed":
            return True
        grade = desired.last_grade
        intent = bundle.intent_slice
        if not self.controller._accepted_grade_verifies_intent(intent, grade):
            return False
        try:
            self.controller._validate_grade(grade)
        except Exception:
            return False
        return True

    def _write_pending_reconciliation(self, state: Any,
                                      task: Mapping[str, Any] | None,
                                      reason: str) -> str:
        checkpoint_ref = ""
        pending = state.pending_task_commit
        if isinstance(pending, Mapping):
            checkpoint_ref = str(pending.get("checkpoint_ref") or "")
        self._set_reconciliation_evidence(
            state, task, reason, checkpoint_ref=checkpoint_ref,
        )
        state.status = "needs_reconciliation"
        state.reason = reason
        try:
            self.controller._write_state()
        except Exception:
            self._state_write_failure = self._result(
                task_status="needs_reconciliation"
            )
            self._state_write_failure["status"] = "needs_reconciliation"
            self._state_write_failure["reason"] = "goal_state_write_failed"
        return "needs_reconciliation"

    def _apply_pending_desired_state(self, state: Any,
                                     task: Mapping[str, Any]) -> str | None:
        pending = state.pending_task_commit
        if not isinstance(pending, Mapping):
            return None
        desired = GoalState.from_dict(pending["desired_state"])
        desired.revision = max(desired.revision, state.revision)
        previous = state
        self._pending_intent_for_write = dict(pending)
        self.controller._state = desired
        try:
            self.controller._write_state()
        except Exception:
            self.controller._state = previous
            previous.status = "needs_reconciliation"
            previous.reason = "goal_state_write_failed"
            self._set_reconciliation_evidence(
                previous, task, "goal_state_write_failed",
                checkpoint_ref=str(pending.get("checkpoint_ref") or ""),
            )
            self._pending_intent_for_write = None
            self._state_write_failure = self._result(
                {"task_id": task["task_id"], "generation": task["generation"]},
                task_status="needs_reconciliation",
            )
            self._state_write_failure["status"] = "needs_reconciliation"
            self._state_write_failure["reason"] = "goal_state_write_failed"
            return "needs_reconciliation"
        self._pending_intent_for_write = None
        return None

    def _resume_pending_task_commit(self, state: Any,
                                    task: Mapping[str, Any] | None) -> str | None:
        pending = state.pending_task_commit
        if pending is None:
            return None
        desired_status = GoalState.from_dict(pending["desired_state"]).status
        pending_task_status = pending.get("task_status")
        if (desired_status, pending_task_status) not in _PENDING_STATUS_PAIRS:
            return self._write_pending_reconciliation(
                state, task, "pending_task_commit_status_pair_unsupported"
            )
        if not self._pending_desired_matches_goal(state, pending):
            return self._write_pending_reconciliation(
                state, task, "pending_task_commit_goal_mismatch"
            )
        if (task is None
                or task.get("task_id") != pending.get("task_id")
                or task.get("generation") != pending.get("generation")):
            return self._write_pending_reconciliation(
                state, task, "pending_task_commit_binding_mismatch"
            )

        task_status = task.get("status")
        if task_status is None:
            task_status = task.get("task_status")

        # The first TaskDriver commit may have been interrupted while the
        # pending intent already says that Goal will end in a terminal failure
        # state.  Never materialize ``running`` for that intent: conditionally
        # close the task as failed first, then apply the Goal snapshot.  If a
        # process dies after that conditional write, the failed task plus the
        # unchanged pending intent is enough to finish recovery on the next run.
        if (pending_task_status in {"running", "failed"}
                and desired_status in _PENDING_FAILURE_GOAL_STATUSES):
            if (task_status == "failed"
                    and task.get("checkpoint_ref") == pending.get("checkpoint_ref")):
                applied = self._apply_pending_desired_state(state, task)
                return applied if applied is not None else "failed"
            if (task_status == "running"
                    and task.get("checkpoint_ref") != pending.get("checkpoint_ref")):
                return self._write_pending_reconciliation(
                    state, task, "pending_task_commit_status_mismatch"
                )
            if task_status not in {"queued", "running"}:
                return self._write_pending_reconciliation(
                    state, task, "pending_task_commit_status_mismatch"
                )
            try:
                committed = self.store.commit_task_turn(
                    pending["task_id"],
                    pending["generation"],
                    "failed",
                    pending["checkpoint_ref"],
                )
            except Exception:
                committed = False
            retried = self._task()
            if (not committed
                    or retried is None
                    or retried.get("task_id") != pending.get("task_id")
                    or retried.get("generation") != pending.get("generation")
                    or retried.get("status") != "failed"
                    or retried.get("checkpoint_ref") != pending.get("checkpoint_ref")):
                return self._write_pending_reconciliation(
                    state, retried, "pending_task_commit_retry_failed"
                )
            applied = self._apply_pending_desired_state(state, retried)
            return applied if applied is not None else "failed"

        if self._pending_matches_task(pending, task):
            applied = self._apply_pending_desired_state(state, task)
            if applied is not None or desired_status != "running":
                return applied if applied is not None else str(task["status"])
            return None
        # A non-matching task is retryable only when it is still the untouched
        # queued row created before the first conditional commit.  Rewriting a
        # different non-terminal status would silently accept an unproven pair.
        if task_status != "queued":
            return self._write_pending_reconciliation(
                state, task, "pending_task_commit_status_mismatch"
            )
        try:
            committed = self.store.commit_task_turn(
                pending["task_id"],
                pending["generation"],
                pending["task_status"],
                pending["checkpoint_ref"],
            )
        except Exception:
            committed = False
        retried = self._task()
        if not committed or not self._pending_matches_task(pending, retried):
            return self._write_pending_reconciliation(
                state, retried, "pending_task_commit_retry_failed"
            )
        if retried is None:
            raise RuntimeError("pending task retry lost its task record")
        applied = self._apply_pending_desired_state(state, retried)
        if applied is not None or desired_status != "running":
            return applied if applied is not None else str(retried["status"])
        return None

    @staticmethod
    def _pending_task_start_matches_task(
            pending: Mapping[str, Any],
            task: Mapping[str, Any] | None) -> bool:
        return task is not None and all((
            task.get("task_id") == pending.get("task_id"),
            task.get("generation") == pending.get("generation"),
            task.get("checkpoint_ref") == pending.get("checkpoint_ref"),
        ))

    def _resume_pending_task_start(self, state: Any,
                                   task: Mapping[str, Any] | None) -> str | None:
        pending = state.pending_task_start
        if pending is None:
            return None
        matches = self._pending_task_start_matches_task(pending, task)
        reason = ("pending_task_start_requires_reconciliation"
                  if matches else "pending_task_start_binding_mismatch")
        current_task = task
        if matches and task is not None:
            task_status = task.get("status")
            if task_status not in _TASK_TERMINAL_STATUSES | {"needs_reconciliation"}:
                try:
                    committed = self.store.commit_task_turn(
                        pending["task_id"], pending["generation"],
                        "needs_reconciliation", pending["checkpoint_ref"],
                    )
                except Exception:
                    committed = False
                current_task = self._task() or task
                if (not committed
                        and current_task.get("status") != "needs_reconciliation"):
                    reason = "pending_task_start_commit_failed"
            elif task_status == "needs_reconciliation":
                current_task = task
        state.status = "needs_reconciliation"
        state.reason = reason
        state.checkpoint_ref = pending["checkpoint_ref"]
        self._set_reconciliation_evidence(
            state, current_task, reason,
            checkpoint_ref=pending["checkpoint_ref"],
        )
        if self._reconciliation_evidence is not None:
            self._reconciliation_evidence["pending_task_start"] = dict(pending)
        write_failure = self._write_state_safely(sync_binding=False)
        if write_failure is not None:
            self._state_write_failure = write_failure
        return "needs_reconciliation"

    def _clear_pending_after_commit(self,
                                    outcome: Mapping[str, Any]) -> bool:
        state = self.controller._require_state()
        pending = state.pending_task_commit
        if (not isinstance(pending, Mapping)
                or not self._pending_matches_task(pending, outcome)):
            return False
        self._pending_intent_for_write = dict(pending)
        state.pending_task_commit = None
        return True

    def _rewrite_pending_for_state_commit(self, state: Any,
                                          task_id: str,
                                          generation: int,
                                          task_status: str) -> bool:
        """把后续领域终态的任务提交替换为新的安全意图。"""
        if state.pending_task_commit is None:
            return False
        payload = state.to_dict()
        payload.pop("pending_task_commit", None)
        desired = GoalState.from_dict(payload)
        desired.task_id = task_id
        desired.task_generation = generation
        desired.checkpoint_ref = state.checkpoint_ref
        desired.revision = state.revision + 1
        pending = {
            "task_id": task_id,
            "generation": generation,
            "task_status": task_status,
            "checkpoint_ref": state.checkpoint_ref,
            "desired_state": desired.to_dict(),
        }
        validated = GoalState.from_dict({
            **payload,
            "pending_task_commit": pending,
        })
        if validated.pending_task_commit is None:
            raise ValueError("pending task commit validation returned no value")
        previous_pending = state.pending_task_commit
        previous_revision = state.revision
        state.pending_task_commit = validated.pending_task_commit
        try:
            self.controller._write_state()
        except BaseException:
            state.pending_task_commit = previous_pending
            state.revision = previous_revision
            raise
        return True

    def _set_reconciliation_evidence(self, state: Any,
                                     task: Mapping[str, Any] | None,
                                     reason: str,
                                     *, checkpoint_ref: str = "") -> None:
        task_id = task.get("task_id") if task is not None else None
        task_generation = task.get("generation") if task is not None else None
        task_status = task.get("status") if task is not None else None
        self._reconciliation_evidence = {
            "goal_id": self.controller.spec.goal_id,
            "task_id": task_id if isinstance(task_id, str) else self.task_id,
            "generation": {
                "goal": (state.task_generation
                          if type(state.task_generation) is int else None),
                "task": (task_generation
                          if type(task_generation) is int else None),
            },
            "status": {
                "goal": str(_goal_status_value(state.status) or "")[:64],
                "task": str(task_status or "")[:64],
            },
            "checkpoint_ref": str(
                checkpoint_ref or state.checkpoint_ref or
                (task.get("checkpoint_ref") if task is not None else "") or ""
            )[:512],
            "reason": str(reason)[:128],
        }

    def _clear_consumed_approval_gate(
            self, state: Any, task: Mapping[str, Any] | None,
            resume_plan: Mapping[str, Any] | None) -> str | None:
        """Advance one consumed approval gate before the next Goal beat.

        ApprovalResumer owns the tool side effect.  It deliberately does not
        mutate the Goal task.  When the durable approval ledger is clear, a
        same-generation resume may therefore promote the stale waiting pair to
        ``running`` through the Goal/task CAS.  Any remaining approval or
        binding mismatch stays fail-closed.
        """
        if not isinstance(resume_plan, Mapping) or resume_plan.get("status") != "resumable":
            return None
        checkpoint = resume_plan.get("checkpoint")
        checkpoint_state = (checkpoint.get("state")
                           if isinstance(checkpoint, Mapping) else None)
        pending_ids = (checkpoint_state.get("pending_approvals")
                       if isinstance(checkpoint_state, Mapping) else None)
        if not isinstance(pending_ids, list) or not pending_ids:
            return None
        source_run_id = resume_plan.get("run_id")
        list_approvals = getattr(self.store, "list_approval_requests", None)
        if not isinstance(source_run_id, str) or not callable(list_approvals):
            return None
        try:
            source_approvals = list_approvals(source_run_id)
        except Exception:
            return None
        pending_call_ids = {
            item for item in pending_ids if isinstance(item, str) and item
        }
        consumed_call_ids = {
            item.get("call_id") for item in source_approvals
            if isinstance(item, Mapping) and item.get("status") == "consumed"
        }
        if not pending_call_ids.intersection(consumed_call_ids):
            return None
        if task is None or state.status != "waiting_approval" or task.get("status") != "waiting_approval":
            return None
        task_id = task.get("task_id")
        generation = task.get("generation")
        if (task_id != self.task_id or state.task_id != task_id
                or state.task_generation != generation
                or type(generation) is not int):
            self._set_reconciliation_evidence(state, task, "approval_resume_binding_mismatch")
            state.status = "needs_reconciliation"
            state.reason = "approval_resume_binding_mismatch"
            return "needs_reconciliation"
        commit = getattr(self.store, "commit_task_turn_with_goal_snapshot", None)
        get_snapshot = getattr(self.store, "get_goal_snapshot", None)
        if not callable(commit) or not callable(get_snapshot):
            self._set_reconciliation_evidence(state, task, "approval_resume_atomic_commit_unavailable")
            state.status = "needs_reconciliation"
            state.reason = "approval_resume_atomic_commit_unavailable"
            return "needs_reconciliation"
        try:
            snapshot = get_snapshot(task_id)
        except Exception:
            snapshot = None
        if not isinstance(snapshot, Mapping):
            self._set_reconciliation_evidence(state, task, "approval_resume_snapshot_unavailable")
            state.status = "needs_reconciliation"
            state.reason = "approval_resume_snapshot_unavailable"
            return "needs_reconciliation"
        if (snapshot.get("task_id") != task_id
                or snapshot.get("generation") != generation
                or snapshot.get("revision") != state.revision
                or snapshot.get("state_sha256") is None):
            self._set_reconciliation_evidence(state, task, "approval_resume_snapshot_mismatch")
            state.status = "needs_reconciliation"
            state.reason = "approval_resume_snapshot_mismatch"
            return "needs_reconciliation"
        resumed = GoalState.from_dict(state.to_dict())
        resumed.status = "running"
        resumed.phase = "resume"
        resumed.next_action = "model_run"
        resumed.reason = ""
        resumed.can_resume = False
        resumed.revision += 1
        try:
            committed = bool(commit(
                task_id, generation, "running",
                str(resumed.checkpoint_ref or task.get("checkpoint_ref") or ""),
                resumed.to_dict(),
                expected_snapshot_revision=int(snapshot["revision"]),
                expected_snapshot_sha256=str(snapshot["state_sha256"]),
                expected_task_status="waiting_approval",
            ))
        except Exception:
            committed = False
        if not committed:
            self._set_reconciliation_evidence(state, task, "approval_resume_commit_conflict")
            state.status = "needs_reconciliation"
            state.reason = "approval_resume_commit_conflict"
            return "needs_reconciliation"
        # Keep the caller's state reference coherent.  The resume gate runs
        # immediately after this helper and must not observe the pre-CAS
        # waiting state through its local variable.
        state.__dict__.update(resumed.__dict__)
        self.controller._state = state
        write_failure = self._write_state_safely(sync_binding=False)
        if write_failure is not None:
            self._state_write_failure = write_failure
            return "needs_reconciliation"
        return None

    def _resume_gate(self, state: Any,
                     task: Mapping[str, Any] | None) -> str | None:
        if self._task_binding_mismatch(state, task):
            state_generation = getattr(state, "task_generation", None)
            task_generation = task.get("generation") if task is not None else None
            can_advance_handoff = (
                getattr(state, "phase", "") == "context_handoff"
                and isinstance(getattr(state, "task_id", ""), str)
                and state.task_id == task.get("task_id")
                and type(state_generation) is int
                and type(task_generation) is int
                and task_generation > state_generation
                and task_generation >= 1
                and task.get("status") not in _TASK_TERMINAL_STATUSES
            )
            if can_advance_handoff:
                previous_binding = (state.task_id, state.task_generation)
                state.task_id = task["task_id"]
                state.task_generation = task_generation
                try:
                    self.controller._write_state()
                except Exception:
                    state.task_id, state.task_generation = previous_binding
                else:
                    # Continue through the existing status and reconciliation
                    # checks after the binding is durably synchronized.
                    task = self._task() or task
            if self._task_binding_mismatch(state, task):
                self._set_reconciliation_evidence(state, task, "task_binding_mismatch")
                state.status = "needs_reconciliation"
                state.reason = "task_binding_mismatch"
                write_failure = self._write_state_safely(sync_binding=False)
                if write_failure is not None:
                    self._state_write_failure = write_failure
                return "needs_reconciliation"
        goal_status_value = _goal_status_value(state.status)
        goal_status = self._blocked_status(goal_status_value)
        task_status_value = task.get("status") if task is not None else None
        task_status = self._blocked_status(task_status_value)
        goal_terminal = goal_status_value in _TERMINAL_STATUSES
        task_terminal = task_status_value in _TASK_TERMINAL_STATUSES

        # A matching terminal pair is already consistent.  Leave the normal
        # terminal return path to ``run`` so this gate performs no writes.
        if goal_terminal and task is not None:
            expected_task_status = _task_status_for_goal_status(
                goal_status_value)
            if expected_task_status == task_status_value:
                return None
            # Any present task state that disagrees with a terminal Goal is
            # an unreconciled pair, including a non-terminal task state.
            blocked_status = "needs_reconciliation"
        elif task_terminal:
            # A terminal task cannot be silently downgraded by a running,
            # paused, or blocked Goal.  It must remain untouched for review.
            blocked_status = "needs_reconciliation"
        elif goal_status is None and task_status is None:
            return None
        elif goal_status is None:
            blocked_status = task_status
        elif task_status is None:
            blocked_status = goal_status
        elif goal_status == task_status:
            blocked_status = goal_status
        else:
            blocked_status = "needs_reconciliation"

        if blocked_status is None:
            raise RuntimeError("blocked status resolution returned no status")
        if blocked_status == "needs_reconciliation":
            self._set_reconciliation_evidence(
                state, task, "status_pair_mismatch", checkpoint_ref=state.checkpoint_ref,
            )
        checkpoint_ref = state.checkpoint_ref
        if task is None and goal_status is not None:
            self.store.create_task(
                self.session_id,
                self.task_id,
                self.request_id,
                self.task_budget,
                deadline=self.task_deadline,
                status=blocked_status,
                checkpoint_ref=checkpoint_ref,
            )
        elif task is not None and not task_terminal:
            task_checkpoint = task.get("checkpoint_ref")
            if isinstance(task_checkpoint, str) and task_checkpoint:
                checkpoint_ref = task_checkpoint
            if task.get("status") != blocked_status:
                try:
                    committed = self.store.commit_task_turn(
                        task["task_id"], task["generation"], blocked_status,
                        checkpoint_ref,
                    )
                except Exception:
                    committed = False
                if not committed:
                    try:
                        current_task = self._task()
                    except Exception:
                        current_task = None
                    current_task = current_task or task
                    current_status = current_task.get("status")
                    if current_status is None:
                        current_status = current_task.get("task_status")
                    self._resume_gate_task_status = (
                        current_status if isinstance(current_status, str) else None
                    )
                    current_checkpoint = current_task.get("checkpoint_ref")
                    if isinstance(current_checkpoint, str) and current_checkpoint:
                        checkpoint_ref = current_checkpoint
                        state.checkpoint_ref = current_checkpoint
                    self._set_reconciliation_evidence(
                        state, current_task, "resume_gate_commit_failed",
                        checkpoint_ref=checkpoint_ref,
                    )
                    state.status = "needs_reconciliation"
                    state.reason = "resume_gate_commit_failed"
                    write_failure = self._write_state_safely(sync_binding=False)
                    if write_failure is not None:
                        self._state_write_failure = write_failure
                    return "needs_reconciliation"

        state.status = blocked_status
        if (goal_status != blocked_status or task_status != blocked_status
                or not state.reason):
            state.reason = self._blocked_reason(blocked_status)
        if checkpoint_ref:
            state.checkpoint_ref = checkpoint_ref
        write_failure = self._write_state_safely()
        if write_failure is not None:
            self._state_write_failure = write_failure
        return blocked_status

    def _explicit_deadline_expired(self) -> bool:
        return (self._explicit_task_deadline
                and self.controller.clock() >= self.task_deadline)

    def _task(self) -> dict[str, Any] | None:
        return self.store.task_by_request(self.session_id, self.request_id)

    def _goal_lease_key(self) -> str:
        return f"goal:{self.session_id}:{self.controller.spec.goal_id}"

    def _goal_lease_busy_result(self) -> dict[str, Any]:
        return {
            "status": "paused",
            "goal_id": self.controller.spec.goal_id,
            "reason": "goal_lease_busy",
            "task_id": self.task_id,
            "generation": None,
            "task_status": "running",
        }

    def _budget_snapshot_resume_block(self,
                                      task: Mapping[str, Any] | None) -> dict[str, Any] | None:
        """在TaskDriver续代前闭锁不完整预算，避免先推进generation再对账。"""
        if task is None:
            return None
        builder = getattr(self.store, "build_resume_plan", None)
        if not callable(builder):
            return None
        try:
            resume_plan = builder(self.session_id, task_id=task["task_id"])
        except Exception:
            checkpoint_ref = task.get("checkpoint_ref", "")
            state = self.controller._require_state()
            self._set_reconciliation_evidence(
                state, task, "budget_snapshot_read_failed",
                checkpoint_ref=checkpoint_ref,
            )
            state.status = "needs_reconciliation"
            state.reason = "budget_snapshot_read_failed"
            write_failure = self._write_state_safely(sync_binding=False)
            if write_failure is not None:
                self._state_write_failure = write_failure
                return write_failure
            return self._result(
                {
                    "task_id": task["task_id"],
                    "generation": task["generation"],
                    "status": "needs_reconciliation",
                },
                task_status=(
                    task.get("status")
                    if isinstance(task.get("status"), str) else None
                ),
            )
        if resume_plan is None:
            finite_budget = any(
                _min_non_none(
                    self.task_budget.get(name),
                    getattr(self.controller.spec, name, None),
                ) is not None
                for name in ("max_tokens", "max_attempts")
            )
            task_status = task.get("status")
            if finite_budget and task_status not in _TASK_TERMINAL_STATUSES:
                checkpoint_ref = task.get("checkpoint_ref", "")
                state = self.controller._require_state()
                self._set_reconciliation_evidence(
                    state, task, "budget_snapshot_missing",
                    checkpoint_ref=checkpoint_ref,
                )
                state.status = "needs_reconciliation"
                state.reason = "budget_snapshot_missing"
                write_failure = self._write_state_safely(sync_binding=False)
                if write_failure is not None:
                    self._state_write_failure = write_failure
                    return write_failure
                return self._result(
                    {
                        "task_id": task["task_id"],
                        "generation": task["generation"],
                        "status": "needs_reconciliation",
                    },
                    task_status=(
                        task_status if isinstance(task_status, str) else None
                    ),
                )
        checkpoint_classification = (
            self._preserve_checkpoint_failure_classification(resume_plan))
        if self._state_write_failure is not None:
            return self._state_write_failure
        if checkpoint_classification in {
                "MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER"}:
            state = self.controller._require_state()
            state.status = "paused"
            state.reason = checkpoint_classification
            write_failure = self._write_state_safely(sync_binding=False)
            if write_failure is not None:
                self._state_write_failure = write_failure
                return write_failure
            return self._result(task_status=(
                task.get("status") if isinstance(task.get("status"), str)
                else "running"))
        snapshot_missing_usage = False
        if isinstance(resume_plan, Mapping):
            snapshot = None
            checkpoint = resume_plan.get("checkpoint")
            if isinstance(checkpoint, Mapping):
                checkpoint_state = checkpoint.get("state")
                if isinstance(checkpoint_state, Mapping):
                    snapshot = checkpoint_state.get("budget")
            if snapshot is None:
                snapshot = resume_plan.get("budget")
            if isinstance(snapshot, Mapping):
                finite_tokens = (
                    _min_non_none(
                        self.task_budget.get("max_tokens"),
                        getattr(self.controller.spec, "max_tokens", None),
                    ) is not None
                )
                finite_attempts = (
                    _min_non_none(self.task_budget.get("max_attempts"))
                    is not None
                )
                snapshot_missing_usage = (
                    (finite_tokens and "tokens_used" not in snapshot)
                    or (finite_attempts and "attempts_used" not in snapshot)
                )
        if (not _GoalTaskBridge._budget_snapshot_incomplete(resume_plan)
                and not snapshot_missing_usage):
            return None
        checkpoint_ref = task.get("checkpoint_ref", "")
        try:
            committed = self.store.commit_task_turn(
                task["task_id"], task["generation"], "needs_reconciliation",
                checkpoint_ref,
            )
        except Exception:
            committed = False
        if not committed:
            try:
                current_task = self._task()
            except Exception:
                current_task = None
            current_task = current_task or task
            current_checkpoint = current_task.get("checkpoint_ref")
            if isinstance(current_checkpoint, str) and current_checkpoint:
                checkpoint_ref = current_checkpoint
                self.controller._require_state().checkpoint_ref = current_checkpoint
            current_status = current_task.get("status")
            if current_status is None:
                current_status = current_task.get("task_status")
            state = self.controller._require_state()
            self._set_reconciliation_evidence(
                state, current_task, "budget_snapshot_commit_failed",
                checkpoint_ref=checkpoint_ref,
            )
            state.status = "needs_reconciliation"
            state.reason = "budget_snapshot_commit_failed"
            write_failure = self._write_state_safely(sync_binding=False)
            if write_failure is not None:
                self._state_write_failure = write_failure
                return write_failure
            outcome = {
                "task_id": current_task.get("task_id") or self.task_id,
                "generation": current_task.get("generation"),
                "status": "needs_reconciliation",
            }
            return self._result(
                outcome,
                task_status=(
                    current_status if isinstance(current_status, str) else None
                ),
            )
        self._persist_external(
            "needs_reconciliation", "budget_snapshot_incomplete",
            checkpoint_ref,
        )
        if self._state_write_failure is not None:
            return self._state_write_failure
        return self._result({
            "task_id": task["task_id"],
            "generation": task["generation"],
            "status": "needs_reconciliation",
        }, task_status="needs_reconciliation")

    def _preserve_checkpoint_failure_classification(
            self, resume_plan: Mapping[str, Any] | None) -> str | None:
        """恢复时保留已落盘的错误分类，不据此自动重试或切换模型。"""
        if not isinstance(resume_plan, Mapping):
            return None
        error_kind = resume_plan.get("error_kind")
        if not isinstance(error_kind, str):
            return None
        classification = _CHECKPOINT_FAILURE_CLASSIFICATIONS.get(
            error_kind.strip().lower())
        if not classification:
            return None
        state = self.controller._require_state()
        if state.failure_classification == classification:
            return classification
        if not state.failure_classification:
            state.failure_classification = classification
            write_failure = self._write_state_safely(sync_binding=False)
            if write_failure is not None:
                self._state_write_failure = write_failure
        return classification

    def _result(self, outcome: Mapping[str, Any] | None = None,
                *, task_status: str | None = None) -> dict[str, Any]:
        state = self.controller._require_state()
        result = self.controller._result()
        outcome = outcome or {}
        task_id = outcome.get("task_id") or self.task_id
        generation = outcome.get("generation")
        status = task_status if task_status is not None else outcome.get("status")
        if generation is None or status is None:
            task = self._task()
            if task is not None:
                task_id = task["task_id"]
                generation = task["generation"] if generation is None else generation
                status = task["status"] if status is None else status
        result.update({
            "task_id": task_id,
            "generation": generation,
            "task_status": status,
            "checkpoint_ref": state.checkpoint_ref,
        })
        if self._reconciliation_evidence is not None:
            result["reconciliation_evidence"] = dict(self._reconciliation_evidence)
        return result

    def _goal_state_write_failure(self, outcome: Mapping[str, Any] | None = None
                                  ) -> dict[str, Any]:
        state = self.controller._require_state()
        state.status = "needs_reconciliation"
        state.reason = "goal_state_write_failed"
        try:
            task = self._task()
        except Exception:
            task = None
        task_id = outcome.get("task_id") if outcome is not None else None
        generation = outcome.get("generation") if outcome is not None else None
        if (not isinstance(task_id, str) or type(generation) is not int) and task is not None:
            task_id = task["task_id"]
            generation = task["generation"]
        checkpoint_ref = state.checkpoint_ref
        if (not checkpoint_ref and task is not None
                and isinstance(task.get("checkpoint_ref"), str)):
            checkpoint_ref = task["checkpoint_ref"]
        if self._pending_intent_for_write is not None:
            state.pending_task_commit = dict(self._pending_intent_for_write)
            self._set_reconciliation_evidence(
                state, task, "goal_state_write_failed",
                checkpoint_ref=str(
                    self._pending_intent_for_write.get("checkpoint_ref")
                    or checkpoint_ref or ""
                ),
            )
            result = self._result(outcome, task_status="needs_reconciliation")
            result["status"] = "needs_reconciliation"
            result["reason"] = "goal_state_write_failed"
            self._pending_intent_for_write = None
            return result
        if isinstance(task_id, str) and type(generation) is int:
            try:
                self.store.commit_task_turn(
                    task_id, generation, "needs_reconciliation", checkpoint_ref
                )
            except Exception:
                pass
        # A transient write failure can still be recovered by persisting the
        # reconciliation marker.  If this retry also fails, the prior disk
        # snapshot remains untouched and the in-memory state is authoritative
        # for the returned result.
        try:
            self.controller._write_state()
        except Exception:
            pass
        result = self._result(outcome, task_status="needs_reconciliation")
        result["status"] = "needs_reconciliation"
        result["reason"] = "goal_state_write_failed"
        return result

    def _write_state_safely(self, outcome: Mapping[str, Any] | None = None,
                            *, sync_binding: bool = True
                            ) -> dict[str, Any] | None:
        try:
            if sync_binding:
                self._sync_task_binding(outcome)
            self.controller._write_state()
        except Exception:
            return self._goal_state_write_failure(outcome)
        self._pending_intent_for_write = None
        return None

    def _write_adapter_failure(self) -> dict[str, Any] | None:
        state = self.controller._require_state()
        state.failure_count += 1
        state.status = "failed"
        state.reason = "adapter_error"
        state.failure_classification = "UNKNOWN_ERROR"
        return self._write_state_safely()

    @staticmethod
    def _budget_field(source: Any, name: str) -> Any:
        if source is None:
            return None
        if isinstance(source, Mapping):
            return source.get(name)
        return getattr(source, name, None)

    @staticmethod
    def _normalize_budget_reason(value: Any) -> str | None:
        if not isinstance(value, str):
            value = getattr(value, "value", None)
        if not isinstance(value, str):
            return None
        normalized = value.strip().lower()
        if normalized in {"model_tokens", "request_attempts"}:
            return normalized
        if "token" in normalized:
            return "model_tokens"
        if "request" in normalized or "attempt" in normalized:
            return "request_attempts"
        return None

    def _budget_exhaustion_reason(self, bridge: _GoalTaskBridge,
                                  outcome: Mapping[str, Any]) -> str | None:
        runtime = bridge.runtime
        candidates: list[Any] = []
        for source in (
            bridge,
            getattr(runtime, "request_budget", None),
            runtime,
            bridge.request_budget,
            self.request_budget,
            outcome.get("request_budget"),
            outcome.get("budget"),
            self.task_budget,
        ):
            if (source is not None
                    and all(source is not candidate for candidate in candidates)):
                candidates.append(source)

        for source in candidates:
            nested = self._budget_field(source, "request_budget")
            if (nested is not None and nested is not source
                    and all(nested is not candidate for candidate in candidates)):
                candidates.append(nested)

        for source in candidates:
            exhausted = self._budget_field(source, "exhausted")
            reason = self._normalize_budget_reason(
                self._budget_field(source, "exhausted_reason")
            )
            if exhausted is not True and not (exhausted is None and reason is not None):
                continue
            if reason is not None:
                return reason
            if any(
                self._budget_field(source, key) is True
                for key in ("model_tokens_exhausted", "tokens_exhausted")
            ):
                return "model_tokens"
            if any(
                self._budget_field(source, key) is True
                for key in ("request_attempts_exhausted", "attempts_exhausted")
            ):
                return "request_attempts"
            if any(
                self._budget_field(source, key) is not None
                for key in ("max_tokens", "model_tokens", "token_limit")
            ):
                return "model_tokens"
            if any(
                self._budget_field(source, key) is not None
                for key in ("max_requests", "max_attempts", "request_attempts")
            ):
                return "request_attempts"
        return None

    def _budget_token_overrun(self, bridge: _GoalTaskBridge) -> bool:
        """严格区分实际用量超上限与恰好用尽上限。"""
        candidates: list[Any] = []
        for source in (
                bridge.request_budget,
                getattr(bridge.runtime, "request_budget", None),
                self.request_budget,
        ):
            if source is not None and all(source is not item for item in candidates):
                candidates.append(source)
        for source in candidates:
            maximum = self._budget_field(source, "max_tokens")
            used = self._budget_field(source, "tokens_used")
            if type(maximum) is int and type(used) is int and used > maximum:
                return True
        return False

    def _apply_budget_exhaustion(self, outcome: Mapping[str, Any],
                                 reason: str) -> tuple[bool, str]:
        state = self.controller._require_state()
        state.beat_count += 1
        checkpoint_ref = outcome.get("checkpoint_ref")
        if isinstance(checkpoint_ref, str) and checkpoint_ref:
            state.checkpoint_ref = checkpoint_ref
        state.status = "budget_exhausted"
        state.reason = reason
        state.failure_classification = "BUDGET_EXCEEDED"

        task = self._task()
        task_id = outcome.get("task_id")
        generation = outcome.get("generation")
        if (not isinstance(task_id, str) or type(generation) is not int) and task is not None:
            task_id = task["task_id"]
            generation = task["generation"]
        task_status = "failed"
        if isinstance(task_id, str) and type(generation) is int:
            self._rewrite_pending_for_state_commit(
                state, task_id, generation, "failed",
            )
            if not self.store.commit_task_turn(
                    task_id, generation, "failed", state.checkpoint_ref):
                state.status = "needs_reconciliation"
                state.reason = "stale_generation"
                task_status = "needs_reconciliation"
                state.pending_task_commit = None
            else:
                self._clear_pending_after_commit(self._task() or outcome)
        else:
            self._clear_pending_after_commit(outcome)
        write_failure = self._write_state_safely(outcome)
        if write_failure is not None:
            self._state_write_failure = write_failure
            task_status = "needs_reconciliation"
        return True, task_status

    def _commit_failed_if_owned(self, outcome: Mapping[str, Any],
                                state: Any) -> str:
        status = outcome.get("status")
        if status != "running":
            return str(status)
        task_id = outcome.get("task_id")
        generation = outcome.get("generation")
        if not isinstance(task_id, str) or type(generation) is not int:
            return "failed"
        committed = self.store.commit_task_turn(
            task_id, generation, "failed", state.checkpoint_ref)
        if committed:
            return "failed"
        return "needs_reconciliation"

    def _apply_decision(self, bridge: _GoalTaskBridge,
                        outcome: Mapping[str, Any], limit: int) -> tuple[bool, str]:
        decision = bridge.decision
        if decision is None:
            raise RuntimeError("TaskDriver returned without a GoalDecision")
        checkpoint_ref = outcome.get("checkpoint_ref") or decision.checkpoint_ref
        if checkpoint_ref and checkpoint_ref != decision.checkpoint_ref:
            decision = replace(decision, checkpoint_ref=str(checkpoint_ref))

        state = self.controller._require_state()
        state.beat_count += 1
        should_stop = self.controller._apply_decision(decision)
        if (state.status not in _TERMINAL_STATUSES
                and state.status not in _PAUSE_STATUSES
                and state.beat_count >= limit):
            state.status = "budget_exhausted"
            state.reason = "max_beats"
            should_stop = True

        task_status = str(outcome.get("status", "failed"))
        if state.status in {"failed", "budget_exhausted"}:
            task_id = outcome.get("task_id")
            generation = outcome.get("generation")
            if (outcome.get("status") == "running"
                    and isinstance(task_id, str)
                    and type(generation) is int):
                self._rewrite_pending_for_state_commit(
                    state, task_id, generation, "failed",
                )
            task_status = self._commit_failed_if_owned(outcome, state)
            if task_status == "failed":
                self._clear_pending_after_commit(self._task() or outcome)
            elif task_status == "needs_reconciliation":
                state.pending_task_commit = None
        if task_status == "needs_reconciliation":
            state.status = "needs_reconciliation"
            write_failure = self._write_state_safely(outcome)
            if write_failure is not None:
                self._state_write_failure = write_failure
                return True, task_status
            return True, task_status
        self._clear_pending_after_commit(outcome)
        write_failure = self._write_state_safely(outcome)
        if write_failure is not None:
            self._state_write_failure = write_failure
        return should_stop, task_status

    def _handle_exception(self) -> dict[str, Any]:
        write_failure = self._write_adapter_failure()
        if write_failure is not None:
            return write_failure
        task = self._task()
        if task is not None:
            committed = self.store.commit_task_turn(
                task["task_id"], task["generation"], "failed",
                task.get("checkpoint_ref", ""),
            )
            if not committed:
                result = self._result({
                    "task_id": task["task_id"],
                    "generation": task["generation"],
                    "status": "failed",
                }, task_status="needs_reconciliation")
                return result
        return self._result({
            "task_id": task["task_id"] if task is not None else self.task_id,
            "generation": task["generation"] if task is not None else None,
            "status": "failed",
        })

    def _load_state_with_snapshot(self) -> None:
        """Prefer a newer transactionally paired snapshot after a crash."""
        snapshot = getattr(self.store, "get_goal_snapshot", lambda _task_id: None)(
            self.task_id)
        if snapshot is None:
            self.controller.load_state()
            return
        try:
            disk_state = self.controller.load_state()
        except ValueError:
            disk_state = None
        snapshot_state = GoalState.from_dict(snapshot["state"])
        snapshot_is_newer = (
            disk_state is None
            or snapshot_state.revision > disk_state.revision
        )
        snapshot_conflicts_at_revision = (
            disk_state is not None
            and snapshot_state.revision == disk_state.revision
            and snapshot_state.to_dict() != disk_state.to_dict()
            # A pending intent is the recovery contract for an interrupted
            # cross-store commit. Keep it so the existing reconciliation gate
            # can validate the task status and Binary Grade before applying it.
            and disk_state.pending_task_start is None
            and disk_state.pending_task_commit is None
        )
        if snapshot_is_newer or snapshot_conflicts_at_revision:
            if snapshot_state.goal_id != self.controller.spec.goal_id:
                raise ValueError("goal snapshot does not match controller spec")
            self.controller._validate_state_contract(
                snapshot_state,
                source="goal snapshot",
                spec_error="goal snapshot does not match controller spec",
            )
            self.controller._state = snapshot_state
            # SQLite is the transactionally paired authority. Repair both a
            # stale projection and a same-revision divergent projection.
            self.controller._replace_state_projection()

    def run(self, max_beats: int | None = None, *,
            resume: bool = True,
            allow_finished: bool = False) -> dict[str, Any]:
        """运行若干个单 beat TaskDriver 调用，直到 Goal 达到边界或停止。"""
        if not self._goal_lease_active:
            acquire = getattr(self.store, "try_acquire_run_lease", None)
            release = getattr(self.store, "release_run_lease", None)
            if callable(acquire) and callable(release):
                lease_key = self._goal_lease_key()
                try:
                    if not acquire(lease_key):
                        return self._goal_lease_busy_result()
                except Exception:
                    return self._goal_lease_busy_result()
                self._goal_lease_active = True
                try:
                    return self.run(max_beats, resume=resume,
                                    allow_finished=allow_finished)
                finally:
                    self._goal_lease_active = False
                    try:
                        release(lease_key)
                    except Exception:
                        pass
        self._state_write_failure = None
        self._reconciliation_evidence = None
        self._pending_intent_for_write = None
        self._resume_gate_task_status = None
        if max_beats is not None:
            _check_counter("max_beats", max_beats)
        limit = self.controller.spec.max_beats if max_beats is None else max_beats
        if resume:
            self._load_state_with_snapshot()
        elif self.controller._state is None and self.controller.state_path.exists():
            # A caller may deliberately start a fresh task generation after a
            # human reconciliation.  ``resume=False`` skips the resume gates
            # and generation renewal, but it must still use the persisted Goal
            # snapshot.  Recreating the initial state here would make the
            # subsequent paired task/Goal write look like a revision conflict.
            self.controller.load_state()
        else:
            self.controller._require_state()
        state = self.controller._require_state()
        existing = self._task()
        budget_revision_resume = False
        if resume:
            pending_start_status = self._resume_pending_task_start(state, existing)
            existing = self._task()
            state = self.controller._require_state()
            if self._state_write_failure is not None:
                return self._state_write_failure
            if pending_start_status is not None:
                return self._result(task_status=pending_start_status)
            if state.pending_task_commit is not None:
                budget_block = self._budget_snapshot_resume_block(existing)
                if budget_block is not None:
                    return budget_block
            pending_status = self._resume_pending_task_commit(state, existing)
            existing = self._task()
            state = self.controller._require_state()
            if self._state_write_failure is not None:
                return self._state_write_failure
            if pending_status is not None:
                return self._result(task_status=pending_status)
            budget_revision_resume = (
                allow_finished and resume
                and _goal_status_value(state.status) == "budget_exhausted"
                and isinstance(existing, Mapping)
                and existing.get("status") == "failed"
            )
            self._budget_revision_resume = budget_revision_resume
            resume_plan = None
            if isinstance(existing, Mapping):
                builder = getattr(self.store, "build_resume_plan", None)
                if callable(builder):
                    try:
                        resume_plan = builder(
                            self.session_id, task_id=existing["task_id"])
                    except Exception:
                        resume_plan = None
            approval_gate_status = (
                None if budget_revision_resume
                else self._clear_consumed_approval_gate(
                    state, existing, resume_plan)
            )
            if approval_gate_status is not None:
                return self._result(task_status=approval_gate_status)
            if not budget_revision_resume:
                # The CAS above may have promoted the paired task.  Reload both
                # projections before the normal resume gate sees the old row.
                existing = self._task()
                state = self.controller._require_state()
            blocked_status = (
                None if budget_revision_resume
                else self._resume_gate(state, existing)
            )
            if self._state_write_failure is not None:
                return self._state_write_failure
            if blocked_status is not None:
                task_status = self._resume_gate_task_status
                if task_status is None:
                    task_status = blocked_status
                return self._result(task_status=task_status)
            budget_block = self._budget_snapshot_resume_block(existing)
            if budget_block is not None:
                return budget_block
        elif state.pending_task_commit is not None:
            pending_status = self._write_pending_reconciliation(
                state, existing, "pending_task_commit_requires_resume"
            )
            if self._state_write_failure is not None:
                return self._state_write_failure
            return self._result(task_status=pending_status)
        if state.status in _TERMINAL_STATUSES and not budget_revision_resume:
            return self._result()
        driver_resume = bool(existing is not None and resume)
        confirmed_for_next_beat = False
        while True:
            boundary = (("failed", "deadline")
                        if self._explicit_deadline_expired()
                        else self.controller._preflight(limit))
            forced_status = boundary[0] if boundary is not None else None
            forced_reason = boundary[1] if boundary is not None else ""
            bridge = _GoalTaskBridge(
                self, forced_status, forced_reason, max_beats=limit,
                handoff_confirmed_during_runtime=confirmed_for_next_beat,
            )
            confirmed_for_next_beat = False
            driver = TaskDriver(
                self.store,
                bridge,
                cancel_event=self.controller.cancel_event,
                diagnostics=self.diagnostics,
            )
            try:
                outcome = driver.run(
                    resume=driver_resume,
                    allow_finished=allow_finished and driver_resume,
                )
            except Exception:
                return self._handle_exception()
            finally:
                bridge.cleanup_runtime_listener()
            driver_resume = True

            if outcome.get("status") == "cancelled":
                self._clear_pending_after_commit(outcome)
                try:
                    self.controller._finish("cancelled", "cancelled")
                except Exception:
                    return self._goal_state_write_failure(outcome)
                return self._result(outcome)

            if bridge.stale or (
                    outcome.get("status") == "needs_reconciliation"
                    and outcome.get("reason") == "stale_generation"):
                self._persist_external(
                    "needs_reconciliation", "stale_generation",
                    outcome.get("checkpoint_ref"),
                )
                if self._state_write_failure is not None:
                    return self._state_write_failure
                result = self._result(outcome, task_status="needs_reconciliation")
                result["status"] = "needs_reconciliation"
                result["reason"] = "stale_generation"
                return result

            budget_reason = self._budget_exhaustion_reason(bridge, outcome)
            decision_status = (
                _goal_status_value(bridge.decision.status)
                if bridge.decision is not None else None
            )
            preserve_decision = (
                bridge.runtime_status == "completed"
                and bridge.decision is not None
                and not bridge.decision.failure
                and decision_status in _BUDGET_PRESERVED_DECISION_STATUSES
                and not self._budget_token_overrun(bridge)
            )
            if budget_reason is not None and not preserve_decision:
                try:
                    _, task_status = self._apply_budget_exhaustion(
                        outcome, budget_reason
                    )
                except Exception:
                    return self._handle_exception()
                if self._state_write_failure is not None:
                    return self._state_write_failure
                result = self._result(outcome, task_status=task_status)
                if task_status == "needs_reconciliation":
                    result["status"] = "needs_reconciliation"
                return result

            if (bridge.decision is None
                    and outcome.get("status") in {
                        "waiting_approval", "needs_reconciliation"
                    }):
                self._persist_external(
                    str(outcome["status"]), str(outcome.get("reason") or outcome["status"]),
                    outcome.get("checkpoint_ref"),
                )
                if self._state_write_failure is not None:
                    return self._state_write_failure
                return self._result(outcome)

            if bridge.synthetic:
                self._clear_pending_after_commit(outcome)
                goal_status = forced_status or "failed"
                checkpoint_ref = outcome.get("checkpoint_ref")
                if isinstance(checkpoint_ref, str) and checkpoint_ref:
                    self.controller._require_state().checkpoint_ref = checkpoint_ref
                if goal_status == "cancelled":
                    try:
                        self.controller._finish("cancelled", forced_reason)
                    except Exception:
                        return self._goal_state_write_failure(outcome)
                else:
                    try:
                        self.controller._finish(goal_status, forced_reason)
                    except Exception:
                        return self._goal_state_write_failure(outcome)
                return self._result(outcome)

            if bridge.decision is None:
                return self._handle_exception()

            try:
                should_stop, task_status = self._apply_decision(
                    bridge, outcome, limit)
            except Exception:
                return self._handle_exception()
            if self._state_write_failure is not None:
                return self._state_write_failure
            if (bridge.decision is not None
                    and bridge.decision.handoff_confirmation is not None
                    and self.controller._require_state().handoff_confirmed):
                confirmed_for_next_beat = True
            if should_stop:
                result = self._result(outcome, task_status=task_status)
                if task_status == "needs_reconciliation":
                    result["status"] = "needs_reconciliation"
                return result

    def _persist_external(self, status: str, reason: str,
                          checkpoint_ref: Any = None) -> None:
        state = self.controller._require_state()
        if isinstance(checkpoint_ref, str) and checkpoint_ref:
            state.checkpoint_ref = checkpoint_ref
        state.status = status
        state.reason = reason
        state.failure_classification = ""
        write_failure = self._write_state_safely()
        if write_failure is not None:
            self._state_write_failure = write_failure


__all__ = ["DurableGoalRunner"]
