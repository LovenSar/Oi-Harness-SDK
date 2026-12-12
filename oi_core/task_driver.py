"""Shared task driver.

The driver owns task state, the work-unit loop, cancellation and recovery.
Domains supply the concrete model, tools, messages, result handling and stop
decision through a small adapter. Adapters may implement the interface without
subclassing :class:`TaskAdapter`; the base class only documents the contract.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from .contracts import ProtocolError, deadline_hard, deadline_is_cooperative


@dataclass(frozen=True)
class TurnDecision:
    """The driver's next move after one runtime work unit."""

    stop: bool
    task_status: str
    reason: str = ""
    checkpoint_ref: str = ""


class TaskAdapter:
    """Domain contract. Methods raise ``NotImplementedError`` if not overridden."""

    # 期限语义声明（只读）：协作式取消，不抢占进行中的模型调用；取值来自内核
    # 契约常量，声明本身不改变 deadline 的实现语义。
    deadline_is_cooperative: ClassVar[bool] = deadline_is_cooperative
    deadline_hard: ClassVar[bool] = deadline_hard

    session_id: str
    task_id: str
    request_id: str

    def task_budget(self) -> Mapping[str, Any]:
        """Durable budget snapshot written onto the task record."""
        raise NotImplementedError

    def task_deadline(self) -> float | None:
        """Epoch deadline, or ``None`` when no hard deadline applies."""
        raise NotImplementedError

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> Any:
        """Return a configured, not-yet-run AgentRuntime for one work unit.

        ``resume_plan`` 为 E2 续跑计划（见 ``CheckpointMixin.build_resume_plan``）；
        首次运行或无快照时为 None。领域装配可从中取 turn/position/预算提示；旧适配器
        不声明该形参时，驱动按旧两参形式调用，行为不变。
        """
        raise NotImplementedError

    def handle_result(self, result: Any) -> TurnDecision:
        """Apply domain side effects and decide whether the driver continues."""
        raise NotImplementedError

    def handle_skip(self) -> TurnDecision:
        """Decide the next move when a turn runs no runtime.

        Domains return ``None`` from :meth:`build_runtime` when a turn only
        advances domain state (review, pending reconciliation or a planner
        side path). The driver skips ``runtime.run`` and asks for the decision.
        """
        raise NotImplementedError

    def on_cancelled(self) -> None:
        """Optional cleanup after the driver observes an external cancel."""

    def on_stale_generation(self) -> None:
        """Optional notice when a newer generation has superseded this worker."""

    @property
    def subtask_refs(self) -> tuple[str, ...]:
        """Child runs this task dispatched, cited by the checkpoint record."""
        return ()


def _require_adapter_identifier(adapter: Any, name: str) -> str:
    """Check the SDK type. Storage backends enforce their identifier formats."""
    value = getattr(adapter, name, None)
    if not isinstance(value, str):
        raise ProtocolError(f"adapter.{name} must be a string")
    return value


class TaskDriver:
    """Drive durable task records while leaving one-run logic to AgentRuntime."""

    def __init__(self, store: Any, adapter: TaskAdapter, *,
                 cancel_event: Any = None):
        self.store = store
        self.adapter = adapter
        self.cancel_event = cancel_event

    def run(self, *, resume: bool = False,
            allow_finished: bool = False) -> dict[str, Any]:
        """Drive one task, optionally re-entering it for another turn.

        ``resume`` re-dispatches a task that was left in a non-terminal state.
        ``allow_finished`` additionally permits a new generation of a task that
        already finished, which a domain needs when several turns share one
        task identity (a branch that keeps calling tools, for example). It
        does not relax the conditional write: a result from an older
        generation still cannot overwrite a newer state.
        """
        adapter = self.adapter
        session_id = _require_adapter_identifier(adapter, "session_id")
        request_id = _require_adapter_identifier(adapter, "request_id")
        task = self.store.task_by_request(session_id, request_id)
        if task is None:
            new_task_id = _require_adapter_identifier(adapter, "task_id")
            task = self.store.create_task(
                session_id, new_task_id, request_id,
                adapter.task_budget(), deadline=adapter.task_deadline())
        elif resume:
            task = self.store.renew_task_generation(
                task["task_id"], allow_finished=allow_finished)
        task_id = task["task_id"]
        generation = task["generation"]

        # E2：resume 时先按权威账本构造续跑计划。未决调用/待审批直接停在对应状态，
        # 不装配 runtime；可续跑才把计划交给领域 build_runtime。无快照或 store 不提供
        # 构造方法时 resume_plan 为 None，走既有通路。
        resume_plan = self._load_resume_plan(session_id) if resume else None
        blocked = self._blocked_status(resume_plan)
        if blocked is not None:
            committed = self.store.commit_task_turn(
                task_id, generation, blocked, task["checkpoint_ref"])
            if not committed:
                # 新一代已接管：本 worker 不 claimed 结果，停在对账状态。
                adapter.on_stale_generation()
                blocked = "needs_reconciliation"
            return {
                "task_id": task_id,
                "generation": generation,
                "status": blocked,
                "checkpoint_ref": task["checkpoint_ref"],
                "reason": ("reconciliation_required"
                           if blocked == "needs_reconciliation" else "waiting_approval"),
                "resume_plan": resume_plan,
            }

        final_status = task["status"]
        final_ref = task["checkpoint_ref"]
        reason = ""
        while True:
            if self.cancel_event is not None and self.cancel_event.is_set():
                decision = self._with_checkpoint(
                    TurnDecision(True, "cancelled", "cancelled", final_ref), None, None)
                final_ref = decision.checkpoint_ref
                self.store.commit_task_turn(
                    task_id, generation, "cancelled", final_ref)
                adapter.on_cancelled()
                final_status = "cancelled"
                reason = "cancelled"
                break

            runtime = self._build_runtime(adapter, resume_plan)
            result = None
            if runtime is None:
                # A domain-only turn advances state without running a runtime.
                decision = adapter.handle_skip()
            else:
                result = runtime.run()
                decision = adapter.handle_result(result)
            if not isinstance(decision, TurnDecision):
                handler = "handle_skip" if runtime is None else "handle_result"
                raise ProtocolError(f"adapter.{handler}() must return TurnDecision")
            decision = self._with_checkpoint(decision, runtime, result)

            committed = self.store.commit_task_turn(
                task_id, generation, decision.task_status,
                decision.checkpoint_ref)
            if not committed:
                # A newer generation owns the task; this stale worker must not
                # overwrite it and stops without claiming a result.
                adapter.on_stale_generation()
                final_status = "needs_reconciliation"
                reason = "stale_generation"
                break

            final_status = decision.task_status
            final_ref = decision.checkpoint_ref
            reason = decision.reason
            if decision.stop:
                break

        return {
            "task_id": task_id,
            "generation": generation,
            "status": final_status,
            "checkpoint_ref": final_ref,
            "reason": reason,
            "resume_plan": resume_plan,
        }

    @staticmethod
    def _blocked_status(plan: dict[str, Any] | None) -> str | None:
        """把续跑计划状态映射为阻塞续跑的任务状态；可续跑或无计划返回 None。

        职责：驱动据此决定是否直接落阻塞状态、不装配 runtime。输入
        ``build_resume_plan`` 的结果或 None；输出 ``needs_reconciliation`` /
        ``waiting_approval`` / None。前置：plan 结构由存储层构造。易误解点：
        ``resumable`` 与 None 都不阻塞，前者有快照可续跑，后者无快照走旧通路。
        """
        if plan is None:
            return None
        status = plan.get("status")
        if status == "needs_reconciliation":
            return "needs_reconciliation"
        if status == "waiting_approval":
            return "waiting_approval"
        return None

    def _load_resume_plan(self, session_id: str) -> dict[str, Any] | None:
        """调用 store 的 E2 计划构造方法；store 不提供该方法时返回 None 走旧通路。"""
        builder = getattr(self.store, "build_resume_plan", None)
        if not callable(builder):
            return None
        return builder(session_id)

    @staticmethod
    def _accepts_resume_plan(adapter: TaskAdapter) -> bool:
        """探测适配器 build_runtime 是否声明 resume_plan 形参。"""
        try:
            signature = inspect.signature(adapter.build_runtime)
        except (TypeError, ValueError):
            return False
        return "resume_plan" in signature.parameters

    def _build_runtime(self, adapter: TaskAdapter,
                       resume_plan: dict[str, Any] | None) -> Any:
        """装配领域 runtime；仅当适配器声明 resume_plan 形参时才传入续跑计划。

        职责：向后兼容地分发 build_runtime 调用。输入适配器与续跑计划（None 表示
        首次运行或无快照）；输出 runtime 或 None（领域只推进状态的轮次）。前置：
        适配器实现了 build_runtime。易误解点：未声明 resume_plan 形参的旧适配器仍按
        旧两参形式调用，避免批量改动无关领域适配器；计划只在 resume 且可续跑时非空。
        """
        if resume_plan is not None and self._accepts_resume_plan(adapter):
            return adapter.build_runtime(cancel_event=self.cancel_event,
                                         resume_plan=resume_plan)
        return adapter.build_runtime(cancel_event=self.cancel_event)

    def _with_checkpoint(self, decision: TurnDecision, runtime: Any,
                         result: Any) -> TurnDecision:
        if decision.checkpoint_ref:
            return decision
        save = getattr(self.store, "save_checkpoint", None)
        if not callable(save):
            return decision
        version = save(self.adapter.session_id,
                       checkpoint_document(runtime, result,
                                          self.adapter.subtask_refs),
                       run_id=getattr(runtime, "run_id", None) if runtime is not None else None)
        return TurnDecision(decision.stop, decision.task_status, decision.reason, str(version))


def checkpoint_document(runtime: Any, result: Any,
                        subtask_refs: tuple[str, ...] | list[str] = ()) -> dict[str, Any]:
    """Minimal recoverable snapshot for one finished work unit."""
    budget_source = getattr(runtime, "request_budget", None) if runtime is not None else None
    unfinished: list[str] = []
    pending: list[str] = []
    for item in getattr(result, "tool_results", ()) or ():
        status = getattr(item, "status", "")
        call_id = str(getattr(item, "call_id", ""))
        if status == "approval_required":
            pending.append(call_id)
        elif status not in {"completed", "rejected", "failed", "cancelled"} or getattr(
                item, "side_effect_unknown", False):
            unfinished.append(call_id)
    budget = {}
    if budget_source is not None:
        budget = {
            "max_attempts": getattr(budget_source, "max_attempts", None),
            "attempts_used": getattr(budget_source, "attempts_used", None),
            "max_tokens": getattr(budget_source, "max_tokens", None),
            "tokens_used": getattr(budget_source, "tokens_used", None),
        }
    return {
        "schema_version": 1,
        # A3：message_position 不由驱动按内存长度自填，交给 store 在保存事务内
        # 按落盘条数盖章（并防御性夹取）；这里只传语义事实。
        "unfinished_calls": unfinished,
        "pending_approvals": pending,
        "budget": budget,
        "subtask_refs": list(subtask_refs),
    }
