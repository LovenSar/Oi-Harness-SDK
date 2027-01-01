"""Shared task driver.

The driver owns task state, the work-unit loop, cancellation and recovery.
Domains supply the concrete model, tools, messages, result handling and stop
decision through a small adapter. Adapters may implement the interface without
subclassing :class:`TaskAdapter`; the base class only documents the contract.
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, ClassVar, Mapping

from .contracts import ProtocolError, deadline_hard, deadline_is_cooperative
from .observability.diagnostics import (
    RuntimeDiagnostics,
    safe_diagnostic_identifier,
)


_LOGGER = logging.getLogger(__name__)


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
        首次运行或无快照时为 None。领域装配可从中取 turn/position/预算提示；适配器
        未声明该形参时，驱动只传入 ``cancel_event``。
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

    def before_runtime_start(self, task_id: str, generation: int) -> None:
        """Optional hook immediately before a runtime is started."""

    def before_task_commit(self, task_id: str, expected_generation: int,
                           decision: TurnDecision) -> TurnDecision | None:
        """Optional pre-commit hook for adapters that need a safe intent record."""
        return None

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


class _TaskDiagnosticEmitter:
    """Best-effort structured diagnostics tied to one durable task generation."""

    def __init__(self, store: Any, session_id: str, task_id: str,
                 generation: int, *, enabled: bool = True):
        try:
            self._append = getattr(store, "append_task_diagnostic", None)
        except Exception:
            self._append = None
        self._session_id = session_id
        self._task_id = task_id
        self._generation = generation
        self._run_id: str | None = None
        self._diagnostics = (RuntimeDiagnostics(self._write)
                             if enabled and callable(self._append) else None)

    def set_generation(self, generation: int) -> None:
        self._generation = generation

    def _write(self, kind: str, **payload: Any) -> None:
        if callable(self._append):
            self._append(
                self._session_id, self._task_id, self._generation,
                kind, payload, run_id=self._run_id)

    def emit(self, kind: str, *, run_id: str | None = None,
             **payload: Any) -> None:
        if self._diagnostics is None:
            return
        self._run_id = run_id
        try:
            self._diagnostics.emit(kind, **payload)
        finally:
            self._run_id = None

    def report_drops(self) -> None:
        if self._diagnostics is None:
            return
        dropped = self._diagnostics.dropped_events
        if dropped:
            self.emit("diagnostics_summary", dropped_events=dropped)
            total_dropped = self._diagnostics.dropped_events
            if total_dropped > dropped:
                try:
                    _LOGGER.warning(
                        "TaskDriver diagnostic persistence unavailable; dropped_events=%d",
                        total_dropped,
                    )
                except Exception:
                    pass

    def note_drop(self) -> None:
        if self._diagnostics is not None:
            self._diagnostics.note_drop()


class TaskDriver:
    """Drive durable task records while leaving one-run logic to AgentRuntime."""

    def __init__(self, store: Any, adapter: TaskAdapter, *,
                 cancel_event: Any = None, diagnostics: bool = True):
        if type(diagnostics) is not bool:
            raise TypeError("diagnostics must be a boolean")
        self.store = store
        self.adapter = adapter
        self.cancel_event = cancel_event
        self._diagnostics_enabled = diagnostics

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
        diagnostics: _TaskDiagnosticEmitter | None = None
        stage = "task_lookup"
        source_run_id: str | None = None
        try:
            session_id = _require_adapter_identifier(adapter, "session_id")
            request_id = _require_adapter_identifier(adapter, "request_id")
            task = self.store.task_by_request(session_id, request_id)
            if task is None:
                new_task_id = _require_adapter_identifier(adapter, "task_id")
                stage = "task_create"
                task = self.store.create_task(
                    session_id, new_task_id, request_id,
                    adapter.task_budget(), deadline=adapter.task_deadline())
                action = "created"
            else:
                diagnostics = self._new_diagnostics(
                    session_id, task["task_id"], task["generation"])
                if resume:
                    stage = "generation_renew"
                    task = self.store.renew_task_generation(
                        task["task_id"], allow_finished=allow_finished,
                        budget=(adapter.task_budget()
                                if allow_finished else None))
                    action = "resumed"
                else:
                    action = "existing"

            task_id = task["task_id"]
            generation = task["generation"]
            if diagnostics is None:
                diagnostics = self._new_diagnostics(session_id, task_id, generation)
            else:
                diagnostics.set_generation(generation)
            diagnostics.emit("task_generation_entered", action=action)

            # E2：resume 时先按权威账本构造续跑计划。未决调用/待审批直接停在对应状态，
            # 不装配 runtime；可续跑才把计划交给领域 build_runtime。无快照或 store 不提供
            # 构造方法时 resume_plan 为 None，走既有通路。
            stage = "resume_plan"
            resume_plan = self._load_resume_plan(session_id, task_id=task_id) if resume else None
            if resume:
                if isinstance(resume_plan, Mapping):
                    try:
                        plan_payload = {
                            "status": resume_plan.get("status"),
                            "checkpoint_version": resume_plan.get("version"),
                            "position": resume_plan.get("position"),
                            "message_count": resume_plan.get("message_count"),
                            "position_clamped": resume_plan.get("position_clamped"),
                            "pending_approvals": self._plan_count(
                                resume_plan.get("pending_approvals")),
                            "unfinished_calls": self._plan_count(
                                resume_plan.get("unfinished_calls")),
                            "source_run_id": resume_plan.get("run_id"),
                            "run_status": resume_plan.get("run_status", ""),
                            "error_kind": resume_plan.get("error_kind", ""),
                            "error": resume_plan.get("error", ""),
                        }
                        source_run_id = plan_payload["source_run_id"]
                    except Exception:
                        plan_payload = None
                        source_run_id = None
                        diagnostics.note_drop()
                    if plan_payload is not None:
                        diagnostics.emit("task_resume_plan", **plan_payload)
                elif resume_plan is None:
                    source_run_id = None
                    diagnostics.emit(
                        "task_resume_plan", status="no_checkpoint",
                        checkpoint_version=None, position=None, message_count=None,
                        pending_approvals=0, unfinished_calls=0,
                    )
                else:
                    source_run_id = None
                    diagnostics.note_drop()

            blocked = self._blocked_status(resume_plan)
            if blocked is not None:
                stage = "blocked_commit"
                decision = self._before_task_commit(
                    adapter,
                    task_id,
                    generation,
                    TurnDecision(
                        True,
                        blocked,
                        ("reconciliation_required"
                         if blocked == "needs_reconciliation" else "waiting_approval"),
                        task["checkpoint_ref"],
                    ),
                )
                committed = self._commit_task_turn(
                    adapter, task_id, generation, blocked, task["checkpoint_ref"])
                outcome = blocked if committed else "taken_over"
                diagnostics.emit(
                    "task_work_unit", outcome=outcome,
                    status=blocked if committed else None,
                )
                if not committed:
                    # 新一代已接管：本 worker 不 claimed 结果，停在对账状态。
                    stage = "stale_callback"
                    adapter.on_stale_generation()
                    blocked = "needs_reconciliation"
                finished = blocked if committed else "taken_over"
                diagnostics.emit(
                    "task_driver_finished", outcome=finished,
                    status=blocked if committed else None,
                    source_run_id=source_run_id,
                )
                diagnostics.report_drops()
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
            finished = "finished"
            while True:
                source_run_id = None
                if self.cancel_event is not None and self.cancel_event.is_set():
                    stage = "cancel_checkpoint"
                    decision = self._with_checkpoint(
                        TurnDecision(True, "cancelled", "cancelled", final_ref), None, None)
                    final_ref = decision.checkpoint_ref
                    stage = "cancel_commit"
                    decision = self._before_task_commit(
                        adapter, task_id, generation, decision
                    )
                    committed = self._commit_task_turn(
                        adapter, task_id, generation, "cancelled", final_ref)
                    finished = "cancelled" if committed else "taken_over"
                    diagnostics.emit(
                        "task_work_unit", outcome=finished,
                        status="cancelled" if committed else None,
                    )
                    stage = "cancel_callback"
                    adapter.on_cancelled()
                    final_status = "cancelled"
                    reason = "cancelled"
                    break

                stage = "build_runtime"
                runtime = self._build_runtime(adapter, resume_plan)
                runtime_run_id = self._diagnostic_runtime_run_id(
                    runtime, session_id, task_id) if runtime is not None else None
                result = None
                if runtime is None:
                    # A domain-only turn advances state without running a runtime.
                    stage = "handle_skip"
                    decision = adapter.handle_skip()
                else:
                    stage = "before_runtime_start"
                    self._before_runtime_start(adapter, task_id, generation)
                    stage = "runtime_run"
                    if type(runtime_run_id) is str:
                        source_run_id = runtime_run_id
                    try:
                        result = runtime.run()
                    finally:
                        runtime_run_id = self._diagnostic_runtime_run_id(
                            runtime, session_id, task_id)
                        source_run_id = runtime_run_id
                    stage = "handle_result"
                    decision = adapter.handle_result(result)
                if not isinstance(decision, TurnDecision):
                    stage = "decision_validation"
                    handler = "handle_skip" if runtime is None else "handle_result"
                    raise ProtocolError(f"adapter.{handler}() must return TurnDecision")
                stage = "checkpoint_save"
                decision = self._with_checkpoint(decision, runtime, result)

                stage = "task_commit"
                decision = self._before_task_commit(
                    adapter, task_id, generation, decision
                )
                committed = self._commit_task_turn(
                    adapter, task_id, generation, decision.task_status,
                    decision.checkpoint_ref)
                if not committed:
                    # A newer generation owns the task; this stale worker must not
                    # overwrite it and stops without claiming a result.
                    diagnostics.emit(
                        "task_work_unit", outcome="taken_over",
                        run_id=runtime_run_id if runtime is not None else None,
                    )
                    stage = "stale_callback"
                    adapter.on_stale_generation()
                    final_status = "needs_reconciliation"
                    reason = "stale_generation"
                    finished = "taken_over"
                    break

                final_status = decision.task_status
                final_ref = decision.checkpoint_ref
                reason = decision.reason
                if decision.task_status in {"waiting_approval", "needs_reconciliation"}:
                    finished = decision.task_status
                else:
                    finished = "committed"
                diagnostics.emit(
                    "task_work_unit", outcome=finished,
                    status=decision.task_status,
                    run_id=runtime_run_id if runtime is not None else None,
                )
                if decision.stop:
                    finished = (decision.task_status
                                if decision.task_status in {
                                    "waiting_approval", "needs_reconciliation"}
                                else "finished")
                    break

            diagnostics.emit(
                "task_driver_finished", outcome=finished,
                status=final_status if finished != "taken_over" else None,
                source_run_id=source_run_id,
            )
            diagnostics.report_drops()
            return {
                "task_id": task_id,
                "generation": generation,
                "status": final_status,
                "checkpoint_ref": final_ref,
                "reason": reason,
                "resume_plan": resume_plan,
            }
        except Exception:
            if diagnostics is not None:
                diagnostics.emit(
                    "task_driver_error", stage=stage,
                    source_run_id=source_run_id,
                )
                diagnostics.report_drops()
            raise

    def _new_diagnostics(self, session_id: str, task_id: str,
                         generation: int) -> _TaskDiagnosticEmitter:
        return _TaskDiagnosticEmitter(
            self.store, session_id, task_id, generation,
            enabled=self._diagnostics_enabled)

    @staticmethod
    def _before_task_commit(adapter: Any, task_id: str,
                            expected_generation: int,
                            decision: TurnDecision) -> TurnDecision:
        hook = getattr(adapter, "before_task_commit", None)
        if callable(hook):
            replacement = hook(task_id, expected_generation, decision)
            if isinstance(replacement, TurnDecision):
                return replacement
        return decision

    def _commit_task_turn(self, adapter: Any, task_id: str,
                          generation: int, status: str,
                          checkpoint_ref: str) -> bool:
        hook = getattr(adapter, "commit_task_turn", None)
        if callable(hook):
            result = hook(task_id, generation, status, checkpoint_ref)
            if isinstance(result, bool):
                return result
        return self.store.commit_task_turn(
            task_id, generation, status, checkpoint_ref)

    @staticmethod
    def _before_runtime_start(adapter: Any, task_id: str,
                              expected_generation: int) -> None:
        hook = getattr(adapter, "before_runtime_start", None)
        if callable(hook):
            hook(task_id, expected_generation)

    @staticmethod
    def _plan_count(value: Any) -> int:
        try:
            return len(value) if isinstance(value, (list, tuple)) else 0
        except Exception:
            return 0

    @staticmethod
    def _diagnostic_runtime_run_id(runtime: Any, session_id: str,
                                   task_id: str) -> str | None:
        """Read runtime identity without invoking properties or affecting execution."""
        try:
            attributes = vars(runtime)
            run_id = attributes.get("run_id")
            runtime_session = attributes.get("session_id")
            runtime_task = attributes.get("task_id")
            if (type(run_id) is not str or not run_id
                    or (runtime_session is not None
                        and (type(runtime_session) is not str
                             or runtime_session not in {"", session_id}))
                    or (runtime_task is not None
                        and (type(runtime_task) is not str
                             or runtime_task not in {"", task_id}))):
                return None
            if not safe_diagnostic_identifier(run_id):
                return None
        except Exception:
            return None
        return run_id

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

    def _load_resume_plan(self, session_id: str,
                          task_id: str | None = None) -> dict[str, Any] | None:
        """调用 store 的 E2 计划构造方法；store 不提供该方法时返回 None 走旧通路。"""
        builder = getattr(self.store, "build_resume_plan", None)
        if not callable(builder):
            return None
        if task_id is None:
            return builder(session_id)
        try:
            return builder(session_id, task_id=task_id)
        except TypeError as exc:
            # 兼容尚未支持task过滤的旧存储实现。真实SQLite存储已实现该参数，
            # 这里仅为外部适配器保留原有session级调用契约。
            if "task_id" not in str(exc):
                raise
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
        适配器实现了 build_runtime。易误解点：只有声明 resume_plan 形参的适配器才接收
        两个关键字参数，其他适配器只接收 cancel_event；计划只在 resume 且可续跑时非空。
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
    raw_status = getattr(result, "status", None) if result is not None else None
    status_value = getattr(raw_status, "value", raw_status)
    run_status = str(status_value or "")
    raw_error_kind = getattr(result, "error_kind", None) if result is not None else None
    error_kind = str(getattr(raw_error_kind, "value", raw_error_kind) or "")[:128]
    raw_error = getattr(result, "error", None) if result is not None else None
    error = str(raw_error or "")[:1000]
    return {
        "schema_version": 1,
        # A3：message_position 不由驱动按内存长度自填，交给 store 在保存事务内
        # 按落盘条数盖章（并防御性夹取）；这里只传语义事实。
        "unfinished_calls": unfinished,
        "pending_approvals": pending,
        "budget": budget,
        "subtask_refs": list(subtask_refs),
        "run_status": run_status,
        "error_kind": error_kind,
        "error": error,
    }
