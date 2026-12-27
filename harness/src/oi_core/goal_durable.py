"""把 Goal 的一个 beat 接入现有 TaskDriver 持久任务生命周期。"""
from __future__ import annotations

from dataclasses import replace
import inspect
import math
from typing import Any, Mapping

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
        self.synthetic = forced_status is not None
        self.stale = False
        self.cancelled = False

    def task_budget(self) -> Mapping[str, Any]:
        return dict(self.runner.task_budget)

    def task_deadline(self) -> int | float | None:
        return self.runner.task_deadline

    @staticmethod
    def _accepts_resume_plan(adapter: Any) -> bool:
        try:
            signature = inspect.signature(adapter.build_runtime)
        except (TypeError, ValueError):
            return False
        return "resume_plan" in signature.parameters

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        if self._forced_status is not None:
            return None
        kwargs = {
            "cancel_event": cancel_event,
            "goal_context": self.controller.goal_context(),
        }
        if self._accepts_resume_plan(self.goal_adapter):
            kwargs["resume_plan"] = resume_plan
        # 不用捕获 TypeError 回退；适配器内部 TypeError 必须进入失败快照。
        return self.goal_adapter.build_runtime(**kwargs)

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
        if task_budget is not None:
            budget.update(dict(task_budget))
        self.task_budget = budget
        self.task_deadline = (
            controller.spec.deadline if task_deadline is None else task_deadline
        )
        self.diagnostics = diagnostics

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

    def _resume_gate(self, state: Any,
                     task: Mapping[str, Any] | None) -> str | None:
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
        self.controller._write_state()
        return blocked_status

    def _explicit_deadline_expired(self) -> bool:
        return (self._explicit_task_deadline
                and self.controller.clock() >= self.task_deadline)

    def _task(self) -> dict[str, Any] | None:
        return self.store.task_by_request(self.session_id, self.request_id)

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
        return result

    def _write_adapter_failure(self) -> None:
        state = self.controller._require_state()
        state.failure_count += 1
        state.status = "failed"
        state.reason = "adapter_error"
        self.controller._write_state()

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
            self.controller._write_state()
            return True, task_status
        self.controller._write_state()
        return should_stop, task_status

    def _handle_exception(self) -> dict[str, Any]:
        self._write_adapter_failure()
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
            if blocked_status is not None:
                return self._result(task_status=blocked_status)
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
            driver_resume = True

            if outcome.get("status") == "cancelled":
                self.controller._finish("cancelled", "cancelled")
                return self._result(outcome)

            if bridge.stale or (
                    outcome.get("status") == "needs_reconciliation"
                    and outcome.get("reason") == "stale_generation"):
                self._persist_external(
                    "needs_reconciliation", "stale_generation",
                    outcome.get("checkpoint_ref"),
                )
                result = self._result(outcome, task_status="needs_reconciliation")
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
                return self._result(outcome)

            if bridge.synthetic:
                goal_status = forced_status or "failed"
                checkpoint_ref = outcome.get("checkpoint_ref")
                if isinstance(checkpoint_ref, str) and checkpoint_ref:
                    self.controller._require_state().checkpoint_ref = checkpoint_ref
                if goal_status == "cancelled":
                    self.controller._finish("cancelled", forced_reason)
                else:
                    self.controller._finish(goal_status, forced_reason)
                return self._result(outcome)

            if bridge.decision is None:
                return self._handle_exception()

            try:
                should_stop, task_status = self._apply_decision(
                    bridge, outcome, limit)
            except Exception:
                return self._handle_exception()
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
        self.controller._write_state()


__all__ = ["DurableGoalRunner"]
