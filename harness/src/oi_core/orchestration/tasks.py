"""Domain-neutral task orchestration: plan, order, dispatch, collect receipts.

This is the thin layer an SDK user calls when one parent task fans out into
several subtasks.  It does not run models or tools; it validates a plan,
resolves dependency order, and hands each node to a runner that returns a
``SubtaskReceipt``.  Scheduling policy (parallelism, retries, leases, worker
placement) stays with the caller.

The contract is intentionally small so a domain can supply its own scheduler
without inheriting kernel decisions:

* ``TaskNode`` describes one unit: adapter name, input, limits, dependencies.
* ``TaskPlan`` validates ids and dependencies and produces a deterministic
  topological order.
* ``TaskOrchestrator`` is the protocol: given a plan, return one receipt per
  executed node.
* ``SequentialOrchestrator`` is the reference implementation: depth-first in
  plan order, optional fail-fast.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import time
from typing import Any, Callable, Mapping, Protocol, Sequence

from ..tasks.protocol import (
    SUBTASK_CONTRACT_VERSION,
    SubtaskGrant,
    SubtaskLimits,
    SubtaskReceipt,
)

SUCCESS_OUTCOMES = frozenset({"completed"})


@dataclass(frozen=True)
class TaskNode:
    """One subtask in a plan."""

    task_id: str
    adapter: str
    input_text: str = ""
    limits: SubtaskLimits = SubtaskLimits()
    depends_on: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("task_id", "adapter"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if not isinstance(self.input_text, str):
            raise ValueError("input_text must be a string")
        if not isinstance(self.limits, SubtaskLimits):
            raise ValueError("limits must be a SubtaskLimits instance")
        deps = tuple(self.depends_on)
        if any(not isinstance(item, str) or not item.strip() for item in deps):
            raise ValueError("depends_on entries must be non-empty strings")
        if len(set(deps)) != len(deps):
            raise ValueError("depends_on must not repeat a task")
        if self.task_id in deps:
            raise ValueError("a task cannot depend on itself")
        object.__setattr__(self, "depends_on", deps)


@dataclass(frozen=True)
class TaskPlan:
    """A validated set of nodes with a deterministic execution order."""

    plan_id: str
    nodes: tuple[TaskNode, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or not self.plan_id.strip():
            raise ValueError("plan_id must be a non-empty string")
        nodes = tuple(self.nodes)
        if not nodes:
            raise ValueError("plan must contain at least one node")
        if any(not isinstance(node, TaskNode) for node in nodes):
            raise ValueError("nodes must be TaskNode instances")
        ids = [node.task_id for node in nodes]
        if len(set(ids)) != len(ids):
            raise ValueError("plan contains duplicate task ids")
        known = set(ids)
        for node in nodes:
            missing = [dep for dep in node.depends_on if dep not in known]
            if missing:
                raise ValueError(
                    f"task {node.task_id!r} depends on unknown task {missing[0]!r}")
        object.__setattr__(self, "nodes", nodes)

    def order(self) -> list[TaskNode]:
        """Kahn topological order, stable with respect to plan order.

        Raises ``ValueError`` when the dependency graph has a cycle.
        """
        remaining = list(self.nodes)
        done: set[str] = set()
        ordered: list[TaskNode] = []
        while remaining:
            ready = [node for node in remaining
                     if all(dep in done for dep in node.depends_on)]
            if not ready:
                raise ValueError("plan dependency graph contains a cycle")
            for node in ready:
                ordered.append(node)
                done.add(node.task_id)
                remaining.remove(node)
        return ordered


class TaskOrchestrator(Protocol):
    """The contract a scheduler implements."""

    def run(self, plan: TaskPlan) -> list[SubtaskReceipt]:
        """Execute the plan and return one receipt per executed node."""


TaskRunner = Callable[[TaskNode, SubtaskGrant], SubtaskReceipt]


class SequentialOrchestrator:
    """Reference orchestrator: one node at a time, in dependency order."""

    def __init__(self, runner: TaskRunner, *, parent_id: str = "orchestrator",
                 depth: int = 1, fail_fast: bool = True,
                 emit: Callable[[str, Mapping[str, Any]], None] | None = None) -> None:
        if not callable(runner):
            raise TypeError("runner must be callable")
        if not isinstance(parent_id, str) or not parent_id.strip():
            raise ValueError("parent_id must be a non-empty string")
        if type(depth) is not int or depth < 0:
            raise ValueError("depth must be a non-negative integer")
        if emit is not None and not callable(emit):
            raise TypeError("emit must be callable or None")
        self._runner = runner
        self._parent_id = parent_id
        self._depth = depth
        self._fail_fast = bool(fail_fast)
        self._emit_fn = emit

    def _emit(self, kind: str, **payload: Any) -> None:
        """Tracing is an observer: its failures never stop a plan."""
        if self._emit_fn is None:
            return
        try:
            self._emit_fn(kind, dict(payload))
        except Exception:
            pass

    def grant_for(self, plan: TaskPlan, node: TaskNode) -> SubtaskGrant:
        """Build the grant a node receives. Stable for the same plan+node."""
        return SubtaskGrant(
            contract_version=SUBTASK_CONTRACT_VERSION,
            child_id=f"{plan.plan_id}:{node.task_id}",
            parent_id=self._parent_id,
            depth=self._depth,
            limits=node.limits,
        )

    def run(self, plan: TaskPlan) -> list[SubtaskReceipt]:
        if not isinstance(plan, TaskPlan):
            raise TypeError("plan must be a TaskPlan")
        receipts: list[SubtaskReceipt] = []
        for node in plan.order():
            started = time.monotonic()
            self._emit("task_node_started", plan_id=plan.plan_id,
                       task_id=node.task_id, adapter=node.adapter)
            receipt = self._runner(node, self.grant_for(plan, node))
            if not isinstance(receipt, SubtaskReceipt):
                raise TypeError("task runner must return a SubtaskReceipt")
            self._emit("task_node_finished", plan_id=plan.plan_id,
                       task_id=node.task_id, outcome=receipt.outcome,
                       child_id=receipt.child_id,
                       duration_seconds=round(time.monotonic() - started, 3))
            receipts.append(receipt)
            if self._fail_fast and receipt.outcome not in SUCCESS_OUTCOMES:
                break
        return receipts


class ParallelOrchestrator(SequentialOrchestrator):
    """Run dependency-ready nodes in bounded parallel waves."""

    def __init__(self, runner: TaskRunner, *, parent_id: str = "orchestrator",
                 depth: int = 1, max_workers: int = 4, fail_fast: bool = False,
                 emit: Callable[[str, Mapping[str, Any]], None] | None = None) -> None:
        super().__init__(runner, parent_id=parent_id, depth=depth,
                         fail_fast=fail_fast, emit=emit)
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers must be a positive integer")
        self._max_workers = max_workers

    def _blocked_receipt(self, plan: TaskPlan, node: TaskNode,
                         dependency: str) -> SubtaskReceipt:
        grant = self.grant_for(plan, node)
        return SubtaskReceipt(
            contract_version=SUBTASK_CONTRACT_VERSION,
            child_id=grant.child_id, parent_id=self._parent_id,
            run_id=f"blocked:{grant.child_id}", outcome="blocked",
            reason=f"dependency {dependency} did not complete"[:500],
            summary="blocked by dependency", limits=grant.limits,
        )

    def _run_one(self, plan: TaskPlan, node: TaskNode) -> SubtaskReceipt:
        grant = self.grant_for(plan, node)
        started = time.monotonic()
        self._emit("task_node_started", plan_id=plan.plan_id,
                   task_id=node.task_id, adapter=node.adapter)
        try:
            receipt = self._runner(node, grant)
            if not isinstance(receipt, SubtaskReceipt):
                raise TypeError("task runner must return a SubtaskReceipt")
        except Exception as exc:
            receipt = SubtaskReceipt(
                contract_version=SUBTASK_CONTRACT_VERSION,
                child_id=grant.child_id, parent_id=self._parent_id,
                run_id=f"failed:{grant.child_id}", outcome="failed",
                reason=f"{type(exc).__name__}: {exc}"[:500],
                limits=grant.limits,
            )
        self._emit("task_node_finished", plan_id=plan.plan_id,
                   task_id=node.task_id, adapter=node.adapter,
                   outcome=receipt.outcome, child_id=grant.child_id,
                   duration_seconds=round(max(0.0, time.monotonic() - started), 3))
        return receipt

    def run(self, plan: TaskPlan) -> list[SubtaskReceipt]:
        if not isinstance(plan, TaskPlan):
            raise TypeError("plan must be a TaskPlan")
        plan.order()
        pending = list(plan.nodes)
        receipts: dict[str, SubtaskReceipt] = {}
        while pending:
            ready = [node for node in pending
                     if all(dep in receipts for dep in node.depends_on)]
            if not ready:
                raise ValueError("plan dependency graph contains a cycle")
            runnable: list[TaskNode] = []
            for node in ready:
                failed = next((dep for dep in node.depends_on
                               if receipts[dep].outcome not in SUCCESS_OUTCOMES), None)
                if failed is None:
                    runnable.append(node)
                else:
                    receipts[node.task_id] = self._blocked_receipt(plan, node, failed)
                    self._emit("task_node_blocked", plan_id=plan.plan_id,
                               task_id=node.task_id,
                               reason=receipts[node.task_id].reason)
            if runnable:
                with ThreadPoolExecutor(
                        max_workers=min(self._max_workers, len(runnable))) as pool:
                    futures = {pool.submit(self._run_one, plan, node): node
                               for node in runnable}
                    for future in as_completed(futures):
                        node = futures[future]
                        receipts[node.task_id] = future.result()
            pending = [node for node in pending
                       if node.task_id not in receipts]
            if self._fail_fast and any(
                    receipts[node.task_id].outcome not in SUCCESS_OUTCOMES
                    for node in ready):
                break
        return [receipts[node.task_id] for node in plan.nodes
                if node.task_id in receipts]


__all__ = [
    "SUCCESS_OUTCOMES",
    "ParallelOrchestrator",
    "SequentialOrchestrator",
    "TaskNode",
    "TaskOrchestrator",
    "TaskPlan",
    "TaskRunner",
]
