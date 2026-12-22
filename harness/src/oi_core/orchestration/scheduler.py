"""D5/D8：DAG 编排门控、失败重试与重分配。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Sequence

from ..tasks.protocol import (
    SUBTASK_CONTRACT_VERSION,
    SubtaskGrant,
    SubtaskReceipt,
    SubtaskUsage,
)
from .tasks import SUCCESS_OUTCOMES, TaskNode, TaskPlan, TaskRunner


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    reason: str = ""


Gate = Callable[[TaskPlan, TaskNode, Mapping[str, SubtaskReceipt]], GateDecision | bool | str]


def _coerce_gate(value: Any) -> GateDecision:
    if isinstance(value, GateDecision):
        return value
    if isinstance(value, bool):
        return GateDecision(value, "" if value else "gate denied")
    if isinstance(value, str):
        return GateDecision(not value.strip(), value)
    raise TypeError("gate must return GateDecision, bool, or reason text")


@dataclass(frozen=True)
class FailurePolicy:
    """Retry and reassign policy for failed DAG nodes."""

    max_attempts: int = 1
    retryable_outcomes: frozenset[str] = frozenset({"failed", "timed_out"})
    reassign: Mapping[str, tuple[str, ...]] | None = None

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        outcomes = frozenset(self.retryable_outcomes)
        if any(not isinstance(item, str) or not item for item in outcomes):
            raise ValueError("retryable_outcomes must contain non-empty names")
        object.__setattr__(self, "retryable_outcomes", outcomes)
        if self.reassign is not None:
            table: dict[str, tuple[str, ...]] = {}
            for source, targets in self.reassign.items():
                if not isinstance(source, str) or not source.strip():
                    raise ValueError("reassign keys must be non-empty adapter names")
                if isinstance(targets, str) or not isinstance(targets, Sequence):
                    raise ValueError("reassign values must be adapter name sequences")
                cleaned = tuple(str(target) for target in targets)
                if any(not target.strip() for target in cleaned):
                    raise ValueError("reassign adapters must be non-empty")
                table[source] = cleaned
            object.__setattr__(self, "reassign", table)


class DagOrchestrator:
    """Topological DAG runner with pre-node gate, retries and adapter reassignment."""

    def __init__(self, runner: TaskRunner, *,
                 gate: Gate | None = None,
                 failure_policy: FailurePolicy | None = None,
                 parent_id: str = "orchestrator", depth: int = 1,
                 emit: Callable[[str, Mapping[str, Any]], None] | None = None) -> None:
        if not callable(runner):
            raise TypeError("runner must be callable")
        if gate is not None and not callable(gate):
            raise TypeError("gate must be callable or None")
        if failure_policy is not None and not isinstance(failure_policy, FailurePolicy):
            raise TypeError("failure_policy must be a FailurePolicy or None")
        if emit is not None and not callable(emit):
            raise TypeError("emit must be callable or None")
        self._runner = runner
        self._gate = gate
        self._policy = failure_policy or FailurePolicy()
        self._parent_id = parent_id
        self._depth = depth
        self._emit_fn = emit

    def _emit(self, kind: str, **payload: Any) -> None:
        if self._emit_fn is None:
            return
        try:
            self._emit_fn(kind, payload)
        except Exception:
            pass

    def _grant(self, plan: TaskPlan, node: TaskNode) -> SubtaskGrant:
        return SubtaskGrant(
            contract_version=SUBTASK_CONTRACT_VERSION,
            child_id=f"{plan.plan_id}:{node.task_id}",
            parent_id=self._parent_id, depth=self._depth, limits=node.limits)

    def _blocked(self, plan: TaskPlan, node: TaskNode, reason: str) -> SubtaskReceipt:
        grant = self._grant(plan, node)
        return SubtaskReceipt(
            contract_version=SUBTASK_CONTRACT_VERSION,
            child_id=grant.child_id, parent_id=self._parent_id,
            run_id=f"blocked:{plan.plan_id}:{node.task_id}",
            outcome="blocked", reason=reason[:500],
            summary="blocked by orchestration gate"[:500])

    def run(self, plan: TaskPlan) -> list[SubtaskReceipt]:
        if not isinstance(plan, TaskPlan):
            raise TypeError("plan must be a TaskPlan")
        order = plan.order()
        receipts: dict[str, SubtaskReceipt] = {}
        ordered_receipts: list[SubtaskReceipt] = []
        for node in order:
            failed_dependency = next(
                (dep for dep in node.depends_on
                 if dep in receipts and receipts[dep].outcome not in SUCCESS_OUTCOMES),
                None)
            if failed_dependency is not None:
                receipt = self._blocked(
                    plan, node, f"dependency {failed_dependency} did not complete")
                receipts[node.task_id] = receipt
                ordered_receipts.append(receipt)
                self._emit("task_node_blocked", plan_id=plan.plan_id,
                           task_id=node.task_id, reason=receipt.reason)
                continue
            if self._gate is not None:
                decision = _coerce_gate(self._gate(plan, node, receipts))
                if not decision.allow:
                    receipt = self._blocked(plan, node, decision.reason)
                    receipts[node.task_id] = receipt
                    ordered_receipts.append(receipt)
                    self._emit("task_node_blocked", plan_id=plan.plan_id,
                               task_id=node.task_id, reason=receipt.reason)
                    continue
            receipt = self._run_with_policy(plan, node)
            receipts[node.task_id] = receipt
            ordered_receipts.append(receipt)
        return ordered_receipts

    def _run_with_policy(self, plan: TaskPlan, node: TaskNode) -> SubtaskReceipt:
        policy = self._policy
        adapters: list[str] = [node.adapter]
        for alternative in (policy.reassign or {}).get(node.adapter, ()):
            if alternative not in adapters:
                adapters.append(alternative)
        last_receipt: SubtaskReceipt | None = None
        for attempt in range(policy.max_attempts):
            current_node = replace(node, adapter=adapters[min(attempt, len(adapters) - 1)])
            self._emit("task_node_started", plan_id=plan.plan_id,
                       task_id=node.task_id, adapter=current_node.adapter,
                       attempt=attempt + 1)
            receipt = self._runner(current_node, self._grant(plan, current_node))
            if not isinstance(receipt, SubtaskReceipt):
                raise TypeError("task runner must return a SubtaskReceipt")
            last_receipt = receipt
            self._emit("task_node_finished", plan_id=plan.plan_id,
                       task_id=node.task_id, adapter=current_node.adapter,
                       outcome=receipt.outcome, attempt=attempt + 1,
                       reassigned=current_node.adapter != node.adapter)
            if receipt.outcome in SUCCESS_OUTCOMES:
                return receipt
            if receipt.outcome not in policy.retryable_outcomes:
                return receipt
        assert last_receipt is not None
        return last_receipt


__all__ = ["DagOrchestrator", "FailurePolicy", "Gate", "GateDecision"]