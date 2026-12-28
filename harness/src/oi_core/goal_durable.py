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
    _PAUSE_STATUSES,
    _TERMINAL_STATUSES,
    _check_counter,
)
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
                 forced_reason: str = "") -> None:
        self.runner = runner
        self.controller = runner.controller
        self.goal_adapter = runner.controller.adapter
        self.session_id = runner.session_id
        self.task_id = runner.task_id
        self.request_id = runner.request_id
        self._forced_status = forced_status
        self._forced_reason = forced_reason
        self._decision: GoalDecision | None = None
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
            self._restore_request_budget(resume_plan)
            if self.runner.request_budget is not None:
                request_budget = self.runner.request_budget
        kwargs = {"cancel_event": cancel_event}
        if self.controller.contract_bundle is not None:
            # Contract-bound runs receive only the engineer projection.  The
            # full Goal context remains in the advisor/controller process.
            kwargs["goal_context"] = None
            kwargs["engineer_context"] = self.controller.engineer_context()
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
            return self._turn_for_decision(GoalDecision(
                stop=True, status="paused", phase="context_handoff",
                next_action="takeover", reason="context handoff requires takeover",
            ))
        decision = self.goal_adapter.handle_result(result)
        if not isinstance(decision, GoalDecision):
            raise TypeError("adapter must return GoalDecision")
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
        self._goal_lease_active = False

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

    def _resume_gate(self, state: Any,
                     task: Mapping[str, Any] | None) -> str | None:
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

        assert blocked_status is not None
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
                self.store.commit_task_turn(
                    task["task_id"], task["generation"], blocked_status,
                    checkpoint_ref,
                )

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
            resume_plan = builder(self.session_id)
        except Exception:
            return None
        if not _GoalTaskBridge._budget_snapshot_incomplete(resume_plan):
            return None
        self.store.commit_task_turn(
            task["task_id"], task["generation"], "needs_reconciliation",
            task.get("checkpoint_ref", ""),
        )
        self._persist_external(
            "needs_reconciliation", "budget_snapshot_incomplete",
            task.get("checkpoint_ref", ""),
        )
        if self._state_write_failure is not None:
            return self._state_write_failure
        return self._result({
            "task_id": task["task_id"],
            "generation": task["generation"],
            "status": "needs_reconciliation",
        }, task_status="needs_reconciliation")

    def _result(self, outcome: Mapping[str, Any] | None = None,
                *, task_status: str | None = None) -> dict[str, Any]:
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
        return None

    def _write_adapter_failure(self) -> dict[str, Any] | None:
        state = self.controller._require_state()
        state.failure_count += 1
        state.status = "failed"
        state.reason = "adapter_error"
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

    def _apply_budget_exhaustion(self, outcome: Mapping[str, Any],
                                 reason: str) -> tuple[bool, str]:
        state = self.controller._require_state()
        state.beat_count += 1
        checkpoint_ref = outcome.get("checkpoint_ref")
        if isinstance(checkpoint_ref, str) and checkpoint_ref:
            state.checkpoint_ref = checkpoint_ref
        state.status = "budget_exhausted"
        state.reason = reason

        task = self._task()
        task_id = outcome.get("task_id")
        generation = outcome.get("generation")
        if (not isinstance(task_id, str) or type(generation) is not int) and task is not None:
            task_id = task["task_id"]
            generation = task["generation"]
        task_status = "failed"
        if isinstance(task_id, str) and type(generation) is int:
            if not self.store.commit_task_turn(
                    task_id, generation, "failed", state.checkpoint_ref):
                state.status = "needs_reconciliation"
                state.reason = "stale_generation"
                task_status = "needs_reconciliation"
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
            task_status = self._commit_failed_if_owned(outcome, state)
        if task_status == "needs_reconciliation":
            state.status = "needs_reconciliation"
            state.reason = "stale_generation"
            write_failure = self._write_state_safely(outcome)
            if write_failure is not None:
                self._state_write_failure = write_failure
                return True, task_status
            return True, task_status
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

    def run(self, max_beats: int | None = None, *,
            resume: bool = True) -> dict[str, Any]:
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
                    return self.run(max_beats, resume=resume)
                finally:
                    self._goal_lease_active = False
                    try:
                        release(lease_key)
                    except Exception:
                        pass
        self._state_write_failure = None
        self._reconciliation_evidence = None
        if max_beats is not None:
            _check_counter("max_beats", max_beats)
        limit = self.controller.spec.max_beats if max_beats is None else max_beats
        if resume:
            self.controller.load_state()
        else:
            self.controller._require_state()
        state = self.controller._require_state()
        existing = self._task()
        if resume:
            blocked_status = self._resume_gate(state, existing)
            if self._state_write_failure is not None:
                return self._state_write_failure
            if blocked_status is not None:
                return self._result(task_status=blocked_status)
            budget_block = self._budget_snapshot_resume_block(existing)
            if budget_block is not None:
                return budget_block
        if state.status in _TERMINAL_STATUSES:
            return self._result()
        driver_resume = bool(existing is not None and resume)
        while True:
            boundary = (("failed", "deadline")
                        if self._explicit_deadline_expired()
                        else self.controller._preflight(limit))
            forced_status = boundary[0] if boundary is not None else None
            forced_reason = boundary[1] if boundary is not None else ""
            bridge = _GoalTaskBridge(self, forced_status, forced_reason)
            driver = TaskDriver(
                self.store,
                bridge,
                cancel_event=self.controller.cancel_event,
                diagnostics=self.diagnostics,
            )
            try:
                outcome = driver.run(resume=driver_resume)
            except Exception:
                return self._handle_exception()
            finally:
                bridge.cleanup_runtime_listener()
            driver_resume = True

            if outcome.get("status") == "cancelled":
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
            if budget_reason is not None:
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
                    result["reason"] = "stale_generation"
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
            if should_stop:
                result = self._result(outcome, task_status=task_status)
                if task_status == "needs_reconciliation":
                    result["status"] = "needs_reconciliation"
                    result["reason"] = "stale_generation"
                return result

    def _persist_external(self, status: str, reason: str,
                          checkpoint_ref: Any = None) -> None:
        state = self.controller._require_state()
        if isinstance(checkpoint_ref, str) and checkpoint_ref:
            state.checkpoint_ref = checkpoint_ref
        state.status = status
        state.reason = reason
        write_failure = self._write_state_safely()
        if write_failure is not None:
            self._state_write_failure = write_failure


__all__ = ["DurableGoalRunner"]
