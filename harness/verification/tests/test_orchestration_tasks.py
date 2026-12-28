"""编排器契约：计划校验、依赖排序、逐节点派发与回执收集。"""
from __future__ import annotations

import threading

import pytest

from oi_core.orchestration import (
    ParallelOrchestrator,
    SequentialOrchestrator,
    TaskNode,
    TaskPlan,
)
from oi_core.tasks.protocol import (
    SUBTASK_CONTRACT_VERSION,
    SubtaskLimits,
    SubtaskReceipt,
)


def _receipt(child_id: str, outcome: str = "completed") -> SubtaskReceipt:
    return SubtaskReceipt(
        contract_version=SUBTASK_CONTRACT_VERSION,
        child_id=child_id, parent_id="orchestrator", run_id=f"run:{child_id}",
        outcome=outcome)


def _plan(*nodes: TaskNode) -> TaskPlan:
    return TaskPlan(plan_id="p1", nodes=tuple(nodes))


def test_nodes_run_in_plan_order_without_dependencies():
    seen: list[str] = []

    def runner(node, grant):
        seen.append(node.task_id)
        return _receipt(grant.child_id)

    receipts = SequentialOrchestrator(runner).run(
        _plan(TaskNode("a", "echo"), TaskNode("b", "echo")))

    assert seen == ["a", "b"]
    assert [r.child_id for r in receipts] == ["p1:a", "p1:b"]


def test_dependencies_override_plan_order():
    seen: list[str] = []

    def runner(node, grant):
        seen.append(node.task_id)
        return _receipt(grant.child_id)

    plan = _plan(
        TaskNode("c", "echo", depends_on=("b",)),
        TaskNode("a", "echo"),
        TaskNode("b", "echo", depends_on=("a",)),
    )

    SequentialOrchestrator(runner).run(plan)

    assert seen == ["a", "b", "c"]


def test_cycle_is_rejected():
    plan = _plan(
        TaskNode("a", "echo", depends_on=("b",)),
        TaskNode("b", "echo", depends_on=("a",)),
    )
    with pytest.raises(ValueError, match="cycle"):
        plan.order()


def test_unknown_dependency_is_rejected_at_plan_construction():
    with pytest.raises(ValueError, match="unknown task"):
        _plan(TaskNode("a", "echo", depends_on=("ghost",)))


def test_duplicate_task_ids_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        _plan(TaskNode("a", "echo"), TaskNode("a", "echo"))


def test_self_dependency_is_rejected_on_the_node():
    with pytest.raises(ValueError, match="itself"):
        TaskNode("a", "echo", depends_on=("a",))


def test_empty_plan_is_rejected():
    with pytest.raises(ValueError, match="at least one node"):
        TaskPlan(plan_id="p1", nodes=())


def test_fail_fast_stops_after_a_non_completed_receipt():
    seen: list[str] = []

    def runner(node, grant):
        seen.append(node.task_id)
        return _receipt(grant.child_id, "failed" if node.task_id == "a" else "completed")

    receipts = SequentialOrchestrator(runner, fail_fast=True).run(
        _plan(TaskNode("a", "echo"), TaskNode("b", "echo")))

    assert seen == ["a"]
    assert [r.outcome for r in receipts] == ["failed"]


def test_continue_mode_runs_every_node():
    seen: list[str] = []

    def runner(node, grant):
        seen.append(node.task_id)
        return _receipt(grant.child_id, "failed" if node.task_id == "a" else "completed")

    receipts = SequentialOrchestrator(runner, fail_fast=False).run(
        _plan(TaskNode("a", "echo"), TaskNode("b", "echo")))

    assert seen == ["a", "b"]
    assert [r.outcome for r in receipts] == ["failed", "completed"]


def test_grant_is_stable_for_the_same_plan_and_node():
    plan = _plan(TaskNode("a", "echo", limits=SubtaskLimits(max_seconds=30)))
    orchestrator = SequentialOrchestrator(lambda node, grant: _receipt(grant.child_id))
    node = plan.nodes[0]

    first = orchestrator.grant_for(plan, node)
    second = orchestrator.grant_for(plan, node)

    assert first == second
    assert first.child_id == "p1:a"
    assert first.parent_id == "orchestrator"
    assert first.depth == 1
    assert first.limits.max_seconds == 30


def test_runner_must_return_a_receipt():
    orchestrator = SequentialOrchestrator(lambda node, grant: {"outcome": "completed"})
    with pytest.raises(TypeError, match="SubtaskReceipt"):
        orchestrator.run(_plan(TaskNode("a", "echo")))


def test_receipts_are_returned_unchanged():
    expected = _receipt("p1:a", "timed_out")
    orchestrator = SequentialOrchestrator(lambda node, grant: expected)

    assert orchestrator.run(_plan(TaskNode("a", "echo"))) == [expected]


def test_emit_receives_node_boundaries():
    events: list[tuple[str, dict]] = []

    def emit(kind, payload):
        events.append((kind, dict(payload)))

    orchestrator = SequentialOrchestrator(
        lambda node, grant: _receipt(grant.child_id), emit=emit)
    orchestrator.run(_plan(TaskNode("a", "echo")))

    assert [kind for kind, _ in events] == ["task_node_started", "task_node_finished"]
    assert events[0][1]["task_id"] == "a"
    assert events[1][1]["outcome"] == "completed"
    assert events[1][1]["duration_seconds"] >= 0


def test_emit_failure_does_not_stop_the_plan():
    def emit(kind, payload):
        raise RuntimeError("observer is down")

    orchestrator = SequentialOrchestrator(
        lambda node, grant: _receipt(grant.child_id), emit=emit)
    receipts = orchestrator.run(_plan(TaskNode("a", "echo")))

    assert [receipt.child_id for receipt in receipts] == ["p1:a"]


def test_parallel_orchestrator_overlaps_independent_nodes():
    barrier = threading.Barrier(2)

    def runner(node, grant):
        barrier.wait(timeout=2)
        return _receipt(grant.child_id)

    receipts = ParallelOrchestrator(runner, max_workers=2).run(
        _plan(TaskNode("a", "echo"), TaskNode("b", "echo")))

    assert [receipt.outcome for receipt in receipts] == ["completed", "completed"]


def test_parallel_orchestrator_waits_for_dependency_wave():
    finished: list[str] = []
    lock = threading.Lock()

    def runner(node, grant):
        with lock:
            if node.task_id == "c":
                assert set(finished) == {"a", "b"}
            finished.append(node.task_id)
        return _receipt(grant.child_id)

    plan = _plan(TaskNode("c", "echo", depends_on=("a", "b")),
                 TaskNode("a", "echo"), TaskNode("b", "echo"))
    receipts = ParallelOrchestrator(runner, max_workers=2).run(plan)

    assert [receipt.child_id for receipt in receipts] == ["p1:c", "p1:a", "p1:b"]
    assert finished[-1] == "c"


def test_parallel_orchestrator_blocks_failed_dependencies_without_faking_success():
    def runner(node, grant):
        return _receipt(grant.child_id, "failed" if node.task_id == "a" else "completed")

    plan = _plan(TaskNode("a", "echo"), TaskNode("b", "echo"),
                 TaskNode("c", "echo", depends_on=("a",)))
    receipts = ParallelOrchestrator(runner, max_workers=2, fail_fast=False).run(plan)

    by_id = {receipt.child_id: receipt for receipt in receipts}
    assert by_id["p1:a"].outcome == "failed"
    assert by_id["p1:b"].outcome == "completed"
    assert by_id["p1:c"].outcome == "blocked"


def test_parallel_orchestrator_keeps_limits_and_converts_runner_errors():
    grants = {}

    def runner(node, grant):
        grants[node.task_id] = grant
        if node.task_id == "bad":
            raise RuntimeError("boom")
        return _receipt(grant.child_id)

    plan = _plan(
        TaskNode("bad", "echo", limits=SubtaskLimits(max_model_tokens=11)),
        TaskNode("good", "echo", limits=SubtaskLimits(max_model_tokens=22)),
    )
    receipts = ParallelOrchestrator(runner, max_workers=2).run(plan)

    assert [receipt.outcome for receipt in receipts] == ["failed", "completed"]
    assert grants["bad"].limits.max_model_tokens == 11
    assert grants["good"].limits.max_model_tokens == 22
