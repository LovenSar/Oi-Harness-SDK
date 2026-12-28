"""Durable GoalController 与 TaskDriver 的最小契约回归。"""
from __future__ import annotations

import json
import hashlib
import multiprocessing
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from oi_core import (
    ContextHandoff,
    DurableGoalRunner,
    GoalContractBundle,
    GoalController,
    GoalDecision,
    GoalSpec,
    SQLiteRuntimeStore,
)
from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.engineer_envelope import BinaryRubric, EngineerTaskEnvelope
from oi_core.goal_durable import _GoalTaskBridge
from oi_core.intent_contract import IntentSlice
from oi_core.policy import CapabilityPolicy, PolicyRequest
from adapters.ctf.tools import CTF_TOOL_SPECS


def _probe_goal_lease(db_path: str, lease_key: str, output_queue) -> None:
    """Probe the same run lease from a genuinely separate process."""
    store = SQLiteRuntimeStore(db_path)
    try:
        output_queue.put(store.try_acquire_run_lease(lease_key))
    finally:
        store.close()


def _crash_after_task_commit(root: str, db_path: str) -> None:
    """Hard-exit after SQLite commits and before Goal JSON can be updated."""
    store = SQLiteRuntimeStore(db_path)
    try:
        store.create_session("session-1", {})
        adapter = _Adapter([
            GoalDecision(True, "completed", verified=True),
        ])
        controller = _controller(Path(root), adapter)
        controller.load_state()
        controller._write_state()

        def interrupt_write():
            raise KeyboardInterrupt

        controller._write_state = interrupt_write
        _runner(controller, store).run(resume=False)
    except KeyboardInterrupt:
        # Deliberately skip finally to model an abrupt process termination.
        os._exit(17)
    finally:
        store.close()


def _resume_after_subprocess_crash(root: str, db_path: str, output_queue) -> None:
    """Open the same stores in a new process and report reconciliation state."""
    store = SQLiteRuntimeStore(db_path)
    try:
        controller = _controller(Path(root), _Adapter([]))
        result = _runner(controller, store).run(resume=True)
        state = controller.load_state()
        task = store.get_task("task-1")
        output_queue.put({
            "status": result["status"],
            "reason": result.get("reason"),
            "goal_status": state.status,
            "task_status": task["status"] if task else None,
        })
    finally:
        store.close()


class _Runtime:
    def __init__(self, value: str = "result") -> None:
        self.value = value
        self.run_count = 0

    def run(self) -> str:
        self.run_count += 1
        return self.value


class _CompactingRuntime:
    def __init__(self, payload) -> None:
        self.payload = payload
        self.listeners = []
        self.remove_count = 0
        self.model = None
        digest_text = str(payload.get("context_digest_text") or "")
        self.messages = ([{"role": "user", "content": digest_text}]
                         if digest_text else [])

    def add_event_listener(self, listener) -> None:
        self.listeners.append(listener)

    def remove_event_listener(self, listener) -> bool:
        self.listeners.remove(listener)
        self.remove_count += 1
        return True

    def run(self) -> str:
        event = SimpleNamespace(kind="context_compacted", payload=self.payload)
        for listener in tuple(self.listeners):
            listener(event)
        return "compacted"


class _NoListenerRuntime:
    pass


class _RaisingListenerRuntime:
    def add_event_listener(self, listener) -> None:
        raise RuntimeError("synthetic listener failure")

    def remove_event_listener(self, listener) -> bool:
        return True


class _ExhaustedRuntime:
    request_budget = {
        "exhausted": True,
        "exhausted_reason": "model_tokens",
    }

    def __init__(self, request_budget) -> None:
        self.request_budget = request_budget
        self.exhausted = True
        self.exhausted_reason = "model_tokens"

    def run(self) -> str:
        return "model output that must not decide the budget state"


class _Adapter:
    def __init__(self, decisions: list[GoalDecision], *,
                 fail_build: bool = False) -> None:
        self.decisions = list(decisions)
        self.fail_build = fail_build
        self.build_count = 0
        self.resume_plans = []
        self.runtime = None

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        if self.fail_build:
            raise RuntimeError("synthetic adapter failure")
        self.runtime = _Runtime()
        return self.runtime

    def handle_result(self, result):
        return self.decisions.pop(0)

    def handle_skip(self):
        return self.decisions.pop(0)


class _CompactingDurableAdapter:
    def __init__(self, payload) -> None:
        self.payload = payload
        self.runtime = None
        self.engineer_context = None
        self.handle_result_calls = 0

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None, resume_plan=None,
                      request_budget=None):
        self.engineer_context = engineer_context
        self.runtime = _CompactingRuntime(self.payload)
        return self.runtime

    def handle_result(self, result):
        self.handle_result_calls += 1
        return GoalDecision(True, "completed", verified=True)

    def handle_skip(self):
        return GoalDecision(True, "paused", reason="skipped")


def _handoff_bundle() -> GoalContractBundle:
    intent = IntentSlice(
        intent_id="intent-durable-handoff",
        parent_goal_id="goal-1",
        parent_intent_hash="a" * 64,
        step_id="step-1",
        objective="只读取授权文件",
        authorization_scope=("workspace/a.txt",),
        prohibitions=("read unauthorized paths",),
        acceptance="file exists",
        status="active",
        generation=1,
    )
    envelope = EngineerTaskEnvelope(
        task_id="task-1", goal_id="goal-1", generation=1,
        intent_slice=intent,
        tool_allowlist=("read_file",),
        path_allowlist=("workspace/a.txt",),
        acceptance_rubric=(BinaryRubric(
            "exists", "authorized file is readable", ("tool_success",),
        ),),
        required_evidence=("tool_success",),
        report_schema="oi.engineer.report.v1",
    )
    handoff = ContextHandoff(
        handoff_id="handoff-durable",
        source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214",
        target_provider="svip",
        target_model_id="gpt-6.3-astra",
        source_generation=1,
        sparse_intent_hash=intent.intent_hash,
        context_digest_sha256="b" * 64,
        handoff_mode="sparse_projection",
        context_window_tokens=1000,
        observed_ratio=0.8,
        threshold_ratio=0.8,
        reason="threshold",
    )
    return GoalContractBundle(intent, envelope, handoff)


class _ExhaustedAdapter(_Adapter):
    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None, request_budget=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        return _ExhaustedRuntime(request_budget)


class _BudgetRuntime:
    def __init__(self, request_budget) -> None:
        self.request_budget = request_budget

    def run(self) -> str:
        self.request_budget.begin_request()
        assert self.request_budget.reserve_attempt()
        self.request_budget.settle_request(1, 1)
        return "budget was settled"


class _BudgetAdapter(_Adapter):
    def __init__(self, decisions=None) -> None:
        super().__init__(decisions if decisions is not None else [
            GoalDecision(True, "completed", verified=True),
        ])
        self.request_budget = None
        self.request_budget_tokens_at_build = None

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None, request_budget=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        self.request_budget = request_budget
        self.request_budget_tokens_at_build = request_budget.tokens_used
        return _BudgetRuntime(request_budget)


class _IgnoringBudgetAdapter(_Adapter):
    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None, request_budget=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        self.request_budget = request_budget
        return _Runtime()


class _StaleAdapter(_Adapter):
    def __init__(self, store: SQLiteRuntimeStore, **kwargs) -> None:
        super().__init__([
            GoalDecision(True, "completed", verified=True),
        ], **kwargs)
        self.store = store
        self.task_id = "task-1"

    def handle_result(self, result):
        self.store.renew_task_generation(self.task_id)
        return super().handle_result(result)


@pytest.fixture
def runtime_store(tmp_path: Path):
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    store.create_session("session-1", {})
    try:
        yield store
    finally:
        store.close()


def _controller(tmp_path: Path, adapter: _Adapter, *, max_beats: int = 5,
                max_tokens: int | None = None):
    spec = GoalSpec(
        goal_id="goal-1",
        objective="完成目标",
        acceptance="有证据",
        max_beats=max_beats,
        max_tokens=max_tokens,
    )
    return GoalController(tmp_path / "goal.json", spec, adapter)


def _runner(controller: GoalController, store: SQLiteRuntimeStore, *,
            task_budget=None, task_deadline=None) -> DurableGoalRunner:
    return DurableGoalRunner(
        controller,
        store,
        session_id="session-1",
        task_id="task-1",
        request_id="request-1",
        task_budget=task_budget,
        task_deadline=task_deadline,
        diagnostics=False,
    )


def _seed_resume_gate(store: SQLiteRuntimeStore, status: str) -> None:
    run_id = f"{status}-run"
    if status == "waiting_approval":
        call = ToolCall("approval-call", "submit_flag", {"flag": "FLAG{candidate}"})
    else:
        call = ToolCall("unfinished-call", "read_file", {"path": "x"})
    store.begin_run("session-1", run_id, [{"role": "user", "content": "hi"}])
    store.commit_model_response(
        "session-1", run_id, "turn-1",
        ModelResponse(tool_calls=(call,), history_items=()),
    )
    store.start_tool_calls(run_id, [call])
    if status == "waiting_approval":
        policy = CapabilityPolicy(
            set(), approval_required={"platform.submit"}, workspace="C:/work",
            version="policy-test",
        )
        decision = policy.authorize(PolicyRequest(
            "session-1", run_id, "C:/work", call, CTF_TOOL_SPECS[call.name],
        ))
        store.record_approval_request("session-1", run_id, call, decision)
        approval_result = ToolResult(
            call.id, call.name, "Approval required; tool was not executed",
            "approval_required", "explicit approval required",
        )
        store.finish_tool_call(run_id, approval_result)
        store.commit_tool_results(
            "session-1", run_id, [approval_result],
            [{"role": "tool", "tool_call_id": call.id,
              "content": approval_result.output}],
        )
        store.finish_run("session-1", run_id, "waiting_approval", {"turns": 1})
    store.save_checkpoint("session-1", run_id, {
        "turn": 1, "budget": {}, "unfinished_calls": [],
        "pending_approvals": [], "subtask_refs": [],
    })


def test_two_durable_beats_reuse_task_and_advance_generation(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([
        GoalDecision(False, "running", progress=True),
        GoalDecision(True, "completed", verified=True),
    ])
    controller = _controller(tmp_path, adapter)

    result = _runner(controller, runtime_store).run(max_beats=2, resume=False)

    task = runtime_store.get_task("task-1")
    assert result["status"] == "completed"
    assert result["beat_count"] == 2
    assert task["generation"] == 2
    assert task["status"] == "completed"
    assert adapter.build_count == 2
    assert adapter.resume_plans[0] is None
    assert adapter.resume_plans[1] is not None


def test_durable_runtime_events_create_and_persist_context_handoff(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    digest_text = "[COMPACTED CONTEXT]\n已完成授权读取，下一步检查证据。"
    payload = {
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(
            digest_text.encode("utf-8")).hexdigest(),
        "context_digest_text": digest_text,
    }
    adapter = _CompactingDurableAdapter(payload)
    bundle = _handoff_bundle()
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, contract_bundle=bundle,
        ),
        adapter,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    state = controller.load_state()
    task = runtime_store.get_task("task-1")
    assert result["status"] == "paused"
    assert result["phase"] == "context_handoff"
    assert result["next_action"] == "takeover"
    assert state.handoff_id != bundle.handoff_id
    assert state.phase == "context_handoff"
    assert state.context_handoff is not None
    assert state.context_handoff.handoff_mode == "replay_prefix"
    assert state.context_handoff.context_digest_text == digest_text
    assert state.context_handoff.context_digest_sha256 == hashlib.sha256(
        digest_text.encode("utf-8")).hexdigest()
    assert task["status"] == "running"
    assert adapter.engineer_context is not None
    assert adapter.handle_result_calls == 0


def test_runtime_compaction_digest_is_bounded_before_engineer_projection(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    raw_digest = "[COMPACTED CONTEXT]\n" + ("x" * 5000)
    adapter = _CompactingDurableAdapter({
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(raw_digest.encode("utf-8")).hexdigest(),
        "context_digest_text": raw_digest,
    })
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, contract_bundle=_handoff_bundle(),
        ),
        adapter,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "paused"
    digest = controller.load_state().context_handoff.context_digest_text
    assert len(digest) == 4096
    assert digest.startswith("[COMPACTED CONTEXT]")
    assert controller.load_state().context_handoff.context_digest_sha256 == (
        hashlib.sha256(digest.encode("utf-8")).hexdigest())


def test_runtime_compaction_digest_hash_mismatch_is_not_projected(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    expected = "[COMPACTED CONTEXT]\nexpected summary"
    adapter = _CompactingDurableAdapter({
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(expected.encode("utf-8")).hexdigest(),
        "context_digest_text": "[COMPACTED CONTEXT]\nwrong summary",
    })
    controller = GoalController(
        tmp_path / "goal-mismatch.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, contract_bundle=_handoff_bundle(),
        ),
        adapter,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "paused"
    assert controller.load_state().context_handoff.context_digest_text == ""
    assert adapter.runtime.listeners == []
    assert adapter.runtime.remove_count == 1
    assert controller._active_runtime is None


def test_durable_runtime_listener_clears_active_runtime_when_next_beat_skips(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(tmp_path, _Adapter([
        GoalDecision(True, "completed", verified=True),
    ]))
    bridge = _GoalTaskBridge(_runner(controller, runtime_store))
    runtime = _CompactingRuntime({})

    bridge._bind_runtime_listener(runtime)
    assert controller._active_runtime is runtime
    bridge._bind_runtime_listener(None)

    assert runtime.listeners == []
    assert runtime.remove_count == 1
    assert controller._active_runtime is None


@pytest.mark.parametrize("runtime", [_NoListenerRuntime(), _RaisingListenerRuntime()])
def test_durable_runtime_listener_failure_does_not_leave_active_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, runtime):
    controller = _controller(tmp_path, _Adapter([
        GoalDecision(True, "completed", verified=True),
    ]))
    bridge = _GoalTaskBridge(_runner(controller, runtime_store))

    if isinstance(runtime, _RaisingListenerRuntime):
        with pytest.raises(RuntimeError, match="listener registration failed"):
            bridge._bind_runtime_listener(runtime)
    else:
        bridge._bind_runtime_listener(runtime)
    bridge.cleanup_runtime_listener()

    assert controller._active_runtime is None
    assert bridge._listener_runtime is None
    assert bridge._listener_attached is False


def test_exhausted_runtime_budget_sets_goal_and_task_status(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(
        tmp_path,
        _ExhaustedAdapter([GoalDecision(True, "completed", verified=True)]),
        max_tokens=1,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == "budget_exhausted"
    assert result["reason"] == "model_tokens"
    assert task["status"] == "failed"
    assert task["budget"]["max_tokens"] == 1
    assert state.status == "budget_exhausted"
    assert state.reason == "model_tokens"


def test_shared_request_budget_exhaustion_sets_failed_task(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _BudgetAdapter()
    controller = _controller(tmp_path, adapter, max_tokens=1)
    runner = _runner(controller, runtime_store)

    result = runner.run(resume=False)

    assert adapter.request_budget is runner.request_budget
    assert adapter.request_budget.max_tokens == 1
    assert result["status"] == "budget_exhausted"
    assert result["reason"] == "model_tokens"
    assert runtime_store.get_task("task-1")["status"] == "failed"


def test_positive_token_budget_rejects_legacy_adapter_before_runtime_run(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter, max_tokens=1)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "failed"
    assert result["reason"] == "adapter_error"
    assert adapter.build_count == 0
    assert adapter.runtime is None


def test_budgeted_adapter_that_drops_budget_is_closed_before_runtime_run(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _IgnoringBudgetAdapter([
        GoalDecision(True, "completed", verified=True),
    ])
    controller = _controller(tmp_path, adapter, max_tokens=10)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "failed"
    assert result["reason"] == "adapter_error"
    assert adapter.build_count == 1
    assert adapter.runtime is None
    assert runtime_store.get_task("task-1")["status"] == "failed"


def test_legacy_adapter_without_budget_still_completes(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "completed"
    assert adapter.build_count == 1
    assert adapter.runtime is not None
    assert adapter.runtime.run_count == 1


def test_external_task_budget_token_limit_reaches_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _BudgetAdapter()
    controller = _controller(tmp_path, adapter, max_tokens=None)
    runner = _runner(
        controller,
        runtime_store,
        task_budget={"max_attempts": 2, "max_tokens": 1},
    )

    result = runner.run(resume=False)

    assert adapter.request_budget is runner.request_budget
    assert adapter.request_budget.max_attempts == 2
    assert adapter.request_budget.max_tokens == 1
    assert result["status"] == "budget_exhausted"
    assert result["reason"] == "model_tokens"


@pytest.mark.parametrize(
    ("goal_max_tokens", "external_max_tokens", "expected_max_tokens"),
    [(10, 100, 10), (10, None, 10), (None, 4, 4)],
)
def test_effective_token_budget_is_shared_with_task_ledger(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        goal_max_tokens: int | None, external_max_tokens: int | None,
        expected_max_tokens: int):
    adapter = _BudgetAdapter()
    controller = _controller(tmp_path, adapter, max_tokens=goal_max_tokens)
    runner = _runner(
        controller,
        runtime_store,
        task_budget={"max_tokens": external_max_tokens},
    )

    result = runner.run(resume=False)

    task = runtime_store.get_task("task-1")
    assert result["status"] == "completed"
    assert runner.request_budget.max_tokens == expected_max_tokens
    assert runner.task_budget["max_tokens"] == expected_max_tokens
    assert task["budget"]["max_tokens"] == expected_max_tokens


def test_resume_gate_persists_effective_token_budget(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter, max_tokens=10)
    state = controller.load_state()
    state.status = "waiting_approval"
    controller._write_state()

    result = _runner(
        controller,
        runtime_store,
        task_budget={"max_tokens": 100},
    ).run(resume=True)

    task = runtime_store.get_task("task-1")
    assert result["status"] == "waiting_approval"
    assert task["budget"]["max_tokens"] == 10
    assert adapter.build_count == 0


def test_cross_instance_resume_restores_request_budget_usage(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)

    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "running"
    checkpoint = runtime_store.load_latest_checkpoint("session-1")
    assert checkpoint is not None
    assert checkpoint["state"]["budget"]["tokens_used"] == 2
    resume_plan = runtime_store.build_resume_plan("session-1")
    assert resume_plan["budget"].tokens_used == 2

    second_adapter = _BudgetAdapter()
    second_controller = _controller(tmp_path, second_adapter, max_tokens=10)

    second = _runner(second_controller, runtime_store).run(resume=True)

    assert second["status"] == "completed"
    assert second_adapter.request_budget_tokens_at_build == 2


def test_incomplete_budget_snapshot_blocks_cross_process_resume(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "running"
    task_before = runtime_store.get_task("task-1")
    checkpoint = runtime_store.load_latest_checkpoint("session-1")
    assert checkpoint is not None
    payload = json.loads(
        runtime_store._db.execute(
            "SELECT state_json FROM checkpoints WHERE session_id=? "
            "ORDER BY version DESC LIMIT 1", ("session-1",)
        ).fetchone()["state_json"]
    )
    payload["budget"].pop("tokens_used")
    runtime_store._db.execute(
        "UPDATE checkpoints SET state_json=? WHERE session_id=? AND version=?",
        (json.dumps(payload), "session-1", checkpoint["version"]),
    )
    runtime_store._db.commit()

    resumed_adapter = _BudgetAdapter()
    resumed_controller = _controller(tmp_path, resumed_adapter, max_tokens=10)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    task_after = runtime_store.get_task("task-1")
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "budget_snapshot_incomplete"
    assert task_after["status"] == "needs_reconciliation"
    assert task_after["generation"] == task_before["generation"]
    assert resumed_adapter.build_count == 0


def test_goal_lease_busy_does_not_create_state_or_task(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    lease_key = "goal:session-1:goal-1"
    assert runtime_store.try_acquire_run_lease(lease_key)
    try:
        result = _runner(controller, runtime_store).run(resume=False)
    finally:
        runtime_store.release_run_lease(lease_key)

    assert result["status"] == "paused"
    assert result["reason"] == "goal_lease_busy"
    assert adapter.build_count == 0
    assert runtime_store.get_task("task-1") is None
    assert not (tmp_path / "goal.json").exists()

    retry_adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    retry_controller = _controller(tmp_path, retry_adapter)
    retry = _runner(retry_controller, runtime_store).run(resume=False)
    assert retry["status"] == "completed"
    assert retry_adapter.build_count == 1


def test_goal_lease_releases_after_adapter_failure(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    failed = _Adapter([], fail_build=True)
    failed_result = _runner(
        _controller(tmp_path, failed), runtime_store
    ).run(resume=False)
    assert failed_result["status"] == "failed"
    key = "goal:session-1:goal-1"
    assert runtime_store.try_acquire_run_lease(key)
    runtime_store.release_run_lease(key)


def test_goal_lease_blocks_and_then_allows_a_separate_process(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """A second Web/worker process cannot run the same Goal concurrently."""
    key = "goal:session-1:goal-1"
    assert runtime_store.try_acquire_run_lease(key)
    context = multiprocessing.get_context("spawn")
    first_queue = context.Queue()
    first = context.Process(
        target=_probe_goal_lease,
        args=(str(runtime_store.path), key, first_queue),
    )
    first.start()
    try:
        assert first_queue.get(timeout=10) is False
        first.join(timeout=10)
        assert first.exitcode == 0
    finally:
        if first.is_alive():
            first.terminate()
            first.join(timeout=10)
        runtime_store.release_run_lease(key)
        first_queue.close()
        first_queue.join_thread()

    second_queue = context.Queue()
    second = context.Process(
        target=_probe_goal_lease,
        args=(str(runtime_store.path), key, second_queue),
    )
    second.start()
    try:
        assert second_queue.get(timeout=10) is True
        second.join(timeout=10)
        assert second.exitcode == 0
    finally:
        if second.is_alive():
            second.terminate()
            second.join(timeout=10)
        second_queue.close()
        second_queue.join_thread()


def test_resume_request_budget_is_capped_by_external_task_budget(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)

    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "running"
    resume_plan = runtime_store.build_resume_plan("session-1")
    assert resume_plan["budget"].max_tokens == 10
    assert resume_plan["budget"].tokens_used == 2

    second_adapter = _BudgetAdapter()
    second_controller = _controller(tmp_path, second_adapter, max_tokens=None)

    second = _runner(
        second_controller,
        runtime_store,
        task_budget={"max_tokens": 4},
    ).run(resume=True)

    assert second_adapter.request_budget.max_tokens == 4
    assert second_adapter.request_budget_tokens_at_build == 2
    assert second_adapter.request_budget.tokens_used == 4
    assert second["status"] == "budget_exhausted"
    assert second["reason"] == "model_tokens"


def test_paused_keeps_task_running_and_can_resume(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([
        GoalDecision(False, "paused", reason="manual_pause"),
        GoalDecision(True, "completed", verified=True),
    ])
    controller = _controller(tmp_path, adapter)
    runner = _runner(controller, runtime_store)

    first = runner.run(resume=False)
    assert first["status"] == "paused"
    assert runtime_store.get_task("task-1")["status"] == "running"
    assert runtime_store.get_task("task-1")["generation"] == 1

    second = runner.run(resume=True)
    assert second["status"] == "completed"
    assert runtime_store.get_task("task-1")["generation"] == 2


@pytest.mark.parametrize("status", ["waiting_approval", "needs_reconciliation"])
def test_blocking_goal_status_persists_same_task_status_and_stops(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, status: str):
    adapter = _Adapter([GoalDecision(False, status)])
    controller = _controller(tmp_path, adapter)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == status
    assert runtime_store.get_task("task-1")["status"] == status
    assert adapter.build_count == 1


@pytest.mark.parametrize("status", ["waiting_approval", "needs_reconciliation"])
def test_resume_gate_persists_blocked_goal_without_new_beat(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5}, status="running"
    )
    _seed_resume_gate(runtime_store, status)
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)

    result = _runner(controller, runtime_store).run(resume=True)

    assert result["status"] == status
    assert runtime_store.get_task("task-1")["status"] == status
    assert controller.load_state().status == status
    assert adapter.build_count == 0


@pytest.mark.parametrize("status", ["waiting_approval", "needs_reconciliation"])
def test_new_controller_resume_keeps_first_blocked_state(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, status: str):
    first_adapter = _Adapter([GoalDecision(False, status)])
    first_controller = _controller(tmp_path, first_adapter)

    first = _runner(first_controller, runtime_store).run(resume=False)
    first_task = runtime_store.get_task("task-1")
    first_state = first_controller.load_state()

    resumed_adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    resumed = _runner(resumed_controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = resumed_controller.load_state()
    assert first["status"] == status
    assert resumed["status"] == status
    assert first_task["generation"] == task["generation"]
    assert task["status"] == status
    assert state.status == status
    assert state.beat_count == first_state.beat_count
    assert resumed_adapter.build_count == 0


@pytest.mark.parametrize("status", ["waiting_approval", "needs_reconciliation"])
def test_blocked_task_syncs_running_goal_without_renew_or_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5}, status=status
    )
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    controller.load_state()
    controller._write_state()

    result = _runner(controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == status
    assert task["status"] == status
    assert task["generation"] == 1
    assert state.status == status
    assert state.beat_count == 0
    assert adapter.build_count == 0


@pytest.mark.parametrize("goal_status", ["waiting_approval", "needs_reconciliation"])
@pytest.mark.parametrize("task_status", ["completed", "cancelled", "failed"])
def test_blocked_goal_and_terminal_task_reconcile_without_overwrite(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        goal_status: str, task_status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status=task_status,
    )
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    state = controller.load_state()
    state.status = goal_status
    controller._write_state()

    result = _runner(controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["task_status"] == "needs_reconciliation"
    assert result["generation"] == 1
    assert task["status"] == task_status
    assert task["generation"] == 1
    assert state.status == "needs_reconciliation"
    assert state.beat_count == 0
    assert result["reconciliation_evidence"]["reason"] == "status_pair_mismatch"
    assert result["reconciliation_evidence"]["status"]["task"] == task_status
    assert adapter.build_count == 0


@pytest.mark.parametrize("goal_status", ["running", "paused"])
@pytest.mark.parametrize("task_status", ["completed", "cancelled", "failed"])
def test_nonterminal_goal_and_terminal_task_reconcile_without_overwrite(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        goal_status: str, task_status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status=task_status,
    )
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    state = controller.load_state()
    state.status = goal_status
    controller._write_state()

    result = _runner(controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["task_status"] == "needs_reconciliation"
    assert result["generation"] == 1
    assert task["status"] == task_status
    assert task["generation"] == 1
    assert state.status == "needs_reconciliation"
    assert state.beat_count == 0
    assert adapter.build_count == 0


@pytest.mark.parametrize(
    "goal_status",
    ["completed", "failed", "cancelled", "deadline", "budget_exhausted"],
)
@pytest.mark.parametrize("task_status", ["waiting_approval", "needs_reconciliation"])
def test_terminal_goal_and_blocked_task_reconcile_without_resume(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        goal_status: str, task_status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status=task_status,
    )
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    state = controller.load_state()
    state.status = goal_status
    controller._write_state()

    result = _runner(controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["task_status"] == "needs_reconciliation"
    assert result["generation"] == 1
    assert task["status"] == "needs_reconciliation"
    assert task["generation"] == 1
    assert state.status == "needs_reconciliation"
    assert state.beat_count == 0
    assert adapter.build_count == 0


@pytest.mark.parametrize(
    ("goal_status", "task_status"),
    [
        ("completed", "failed"),
        ("failed", "cancelled"),
        ("cancelled", "completed"),
        ("deadline", "cancelled"),
        ("budget_exhausted", "completed"),
    ],
)
def test_inconsistent_terminal_pair_reconciles_without_overwrite(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        goal_status: str, task_status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status=task_status,
    )
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    state = controller.load_state()
    state.status = goal_status
    controller._write_state()

    result = _runner(controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["task_status"] == "needs_reconciliation"
    assert result["generation"] == 1
    assert task["status"] == task_status
    assert task["generation"] == 1
    assert state.status == "needs_reconciliation"
    assert state.beat_count == 0
    assert adapter.build_count == 0


@pytest.mark.parametrize(
    "task_deadline",
    [0, -1, True, False, "1", float("nan"), float("inf"), float("-inf")],
)
def test_explicit_task_deadline_must_be_positive_finite_number(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, task_deadline):
    controller = _controller(tmp_path, _Adapter([]))

    with pytest.raises(ValueError):
        _runner(controller, runtime_store, task_deadline=task_deadline)


def test_expired_explicit_task_deadline_fails_before_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)

    result = _runner(controller, runtime_store, task_deadline=1).run(resume=False)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert result["status"] == "failed"
    assert result["reason"] == "deadline"
    assert result["task_status"] == "failed"
    assert task["status"] == "failed"
    assert state.status == "failed"
    assert state.reason == "deadline"
    assert adapter.build_count == 0


def test_stale_generation_returns_reconciliation_without_overwriting_goal(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _StaleAdapter(runtime_store)
    controller = _controller(tmp_path, adapter)
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status="running",
    )

    result = _runner(controller, runtime_store).run(resume=False)

    task = runtime_store.get_task("task-1")
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "stale_generation"
    assert task["generation"] == 2
    assert task["status"] == "running"
    restored = controller.load_state()
    assert restored.status == "needs_reconciliation"
    assert restored.beat_count == 0


def test_unverified_completion_cannot_commit_completed_task(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(
        tmp_path,
        _Adapter([GoalDecision(True, "completed", verified=False)]),
    )

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "failed"
    assert result["reason"] == "unverified_completion"
    assert runtime_store.get_task("task-1")["status"] == "failed"


def test_driver_checkpoint_ref_is_written_to_goal_state(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(
        tmp_path,
        _Adapter([GoalDecision(True, "completed", verified=True)]),
    )

    _runner(controller, runtime_store).run(resume=False)

    saved = runtime_store.get_task("task-1")
    restored = controller.load_state()
    assert saved["checkpoint_ref"]
    assert restored.checkpoint_ref == saved["checkpoint_ref"]


def test_goal_snapshot_binds_current_task_generation(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(
        tmp_path,
        _Adapter([GoalDecision(True, "completed", verified=True)]),
    )

    _runner(controller, runtime_store).run(resume=False)

    task = runtime_store.get_task("task-1")
    state = controller.load_state()
    assert task is not None
    assert state.task_id == task["task_id"]
    assert state.task_generation == task["generation"]


def test_task_generation_mismatch_blocks_resume_before_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _Adapter([GoalDecision(False, "paused")])
    first_controller = _controller(tmp_path, first_adapter)
    first = _runner(first_controller, runtime_store).run(resume=False)
    assert first["status"] == "paused"
    runtime_store.renew_task_generation("task-1", allow_finished=True)

    resumed_adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "task_binding_mismatch"
    assert result["reconciliation_evidence"] == {
        "goal_id": "goal-1",
        "task_id": "task-1",
        "generation": {"goal": 1, "task": 2},
        "status": {"goal": "paused", "task": "running"},
        "checkpoint_ref": "1",
        "reason": "task_binding_mismatch",
    }
    assert resumed_adapter.build_count == 0


def test_legacy_goal_snapshot_without_task_binding_loads(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(
        tmp_path,
        _Adapter([GoalDecision(True, "completed", verified=True)]),
    )
    _runner(controller, runtime_store).run(resume=False)
    state_path = tmp_path / "goal.json"
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload.pop("task_id")
    payload.pop("task_generation")
    state_path.write_text(json.dumps(payload), encoding="utf-8")

    restored = GoalController(
        state_path, controller.spec, _Adapter([]),
    ).load_state()

    assert restored.task_id == ""
    assert restored.task_generation is None


def test_adapter_exception_fails_and_json_state_can_reload(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(tmp_path, _Adapter([], fail_build=True))

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "failed"
    assert result["reason"] == "adapter_error"
    payload = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    restored = GoalController(
        tmp_path / "goal.json",
        controller.spec,
        _Adapter([]),
    ).load_state()
    assert restored.status == "failed"


def test_goal_state_write_failure_needs_reconciliation(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    controller = _controller(
        tmp_path, _Adapter([GoalDecision(True, "completed", verified=True)])
    )
    controller.load_state()
    controller._write_state()
    original_snapshot = (tmp_path / "goal.json").read_text(encoding="utf-8")

    def fail_write():
        raise IOError("synthetic goal state write failure")

    monkeypatch.setattr(controller, "_write_state", fail_write)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "goal_state_write_failed"
    assert runtime_store.get_task("task-1")["status"] == "needs_reconciliation"
    assert controller._require_state().status == "needs_reconciliation"
    assert controller._require_state().reason == "goal_state_write_failed"
    assert (tmp_path / "goal.json").read_text(encoding="utf-8") == original_snapshot


def test_goal_state_write_failure_recovers_in_new_process_idempotently(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    controller = _controller(
        tmp_path, _Adapter([GoalDecision(True, "completed", verified=True)])
    )
    controller.load_state()
    controller._write_state()
    original_snapshot = (tmp_path / "goal.json").read_text(encoding="utf-8")

    def fail_write():
        raise IOError("synthetic cross-process write failure")

    monkeypatch.setattr(controller, "_write_state", fail_write)
    first = _runner(controller, runtime_store).run(resume=False)

    assert first["status"] == "needs_reconciliation"
    assert runtime_store.get_task("task-1")["status"] == "needs_reconciliation"
    assert (tmp_path / "goal.json").read_text(encoding="utf-8") == original_snapshot

    resumed_adapter = _Adapter([])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    resumed = _runner(resumed_controller, runtime_store).run(resume=True)

    assert resumed["status"] == "needs_reconciliation"
    assert resumed_adapter.build_count == 0
    task_after_resume = runtime_store.get_task("task-1")
    assert task_after_resume["status"] == "needs_reconciliation"
    generation = task_after_resume["generation"]
    checkpoint = task_after_resume["checkpoint_ref"]
    assert resumed_controller.load_state().status == "needs_reconciliation"

    second_adapter = _Adapter([])
    second_controller = _controller(tmp_path, second_adapter)
    second = _runner(second_controller, runtime_store).run(resume=True)

    assert second["status"] == "needs_reconciliation"
    assert second_adapter.build_count == 0
    task_after_second_resume = runtime_store.get_task("task-1")
    assert task_after_second_resume["generation"] == generation
    assert task_after_second_resume["checkpoint_ref"] == checkpoint


def test_keyboard_interrupt_after_task_commit_reconciles_on_resume(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    controller.load_state()
    controller._write_state()

    def interrupt_write():
        raise KeyboardInterrupt

    monkeypatch.setattr(controller, "_write_state", interrupt_write)

    with pytest.raises(KeyboardInterrupt):
        _runner(controller, runtime_store).run(resume=False)

    assert runtime_store.get_task("task-1")["status"] == "completed"
    assert json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )["status"] == "running"

    resume_adapter = _Adapter([])
    resume_controller = _controller(tmp_path, resume_adapter)
    result = _runner(resume_controller, runtime_store).run(resume=True)

    assert result["status"] == "needs_reconciliation"
    assert resume_adapter.build_count == 0
    assert resume_controller.load_state().status == "needs_reconciliation"
    assert runtime_store.get_task("task-1")["status"] == "completed"
    evidence = result["reconciliation_evidence"]
    assert evidence["goal_id"] == "goal-1"
    assert evidence["task_id"] == "task-1"
    assert evidence["status"] == {"goal": "running", "task": "completed"}
    assert evidence["checkpoint_ref"]


def test_hard_process_exit_after_task_commit_reconciles_in_new_process(
        tmp_path: Path):
    """A new OS process must stop on the JSON/SQLite mismatch after a crash."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_after_task_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)

    assert not crash.is_alive()
    assert crash.exitcode == 17

    output_queue = context.Queue()
    resumed = context.Process(
        target=_resume_after_subprocess_crash,
        args=(str(tmp_path), str(db_path), output_queue),
    )
    resumed.start()
    resumed.join(30)

    assert not resumed.is_alive()
    assert resumed.exitcode == 0
    evidence = output_queue.get(timeout=5)
    assert evidence == {
        "status": "needs_reconciliation",
        "reason": "reconciliation_required",
        "goal_status": "needs_reconciliation",
        "task_status": "completed",
    }
