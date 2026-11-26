"""Shared task driver.

The driver owns task state, the work-unit loop, cancellation and recovery.
Domains supply the concrete model, tools, messages, result handling and stop
decision through a small adapter. Adapters may implement the interface without
subclassing :class:`TaskAdapter`; the base class only documents the contract.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class TurnDecision:
    """The driver's next move after one runtime work unit."""

    stop: bool
    task_status: str
    reason: str = ""
    checkpoint_ref: str = ""


class TaskAdapter:
    """Domain contract. Methods raise ``NotImplementedError`` if not overridden."""

    session_id: str
    task_id: str
    request_id: str

    def task_budget(self) -> Mapping[str, Any]:
        """Durable budget snapshot written onto the task record."""
        raise NotImplementedError

    def task_deadline(self) -> float | None:
        """Epoch deadline, or ``None`` when no hard deadline applies."""
        raise NotImplementedError

    def build_runtime(self, *, cancel_event: Any = None) -> Any:
        """Return a configured, not-yet-run AgentRuntime for one work unit."""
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


class TaskDriver:
    """Drive durable task records while leaving one-run logic to AgentRuntime."""

    def __init__(self, store: Any, adapter: TaskAdapter, *,
                 cancel_event: Any = None):
        self.store = store
        self.adapter = adapter
        self.cancel_event = cancel_event

    def run(self, *, resume: bool = False) -> dict[str, Any]:
        adapter = self.adapter
        task = self.store.task_by_request(adapter.session_id, adapter.request_id)
        if task is None:
            task = self.store.create_task(
                adapter.session_id, adapter.task_id, adapter.request_id,
                adapter.task_budget(), deadline=adapter.task_deadline())
        elif resume:
            task = self.store.renew_task_generation(task["task_id"])
        task_id = task["task_id"]
        generation = task["generation"]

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

            runtime = adapter.build_runtime(cancel_event=self.cancel_event)
            result = None
            if runtime is None:
                # A domain-only turn advances state without running a runtime.
                decision = adapter.handle_skip()
            else:
                result = runtime.run()
                decision = adapter.handle_result(result)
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
        }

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
    messages = getattr(runtime, "messages", None) if runtime is not None else None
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
        "message_position": len(messages) if isinstance(messages, list) else 0,
        "unfinished_calls": unfinished,
        "pending_approvals": pending,
        "budget": budget,
        "subtask_refs": list(subtask_refs),
    }
