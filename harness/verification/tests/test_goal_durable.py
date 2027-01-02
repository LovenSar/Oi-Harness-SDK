"""Durable GoalController 与 TaskDriver 的最小契约回归。"""
from __future__ import annotations

import json
import hashlib
import multiprocessing
import os
from dataclasses import replace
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
    HandoffConfirmation,
    SQLiteRuntimeStore,
)
from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.engineer_envelope import (
    BinaryGrade,
    BinaryRubric,
    BinaryScore,
    EngineerTaskEnvelope,
)
from oi_core.goal_durable import _GoalTaskBridge
from oi_core.intent_contract import IntentSlice
from oi_core.policy import CapabilityPolicy, PolicyRequest
from oi_core.task_driver import TurnDecision
from adapters.ctf.tools import CTF_TOOL_SPECS


def _probe_goal_lease(db_path: str, lease_key: str, output_queue) -> None:
    """Probe the same run lease from a genuinely separate process."""
    store = SQLiteRuntimeStore(db_path)
    try:
        output_queue.put(store.try_acquire_run_lease(lease_key))
    finally:
        store.close()


def _commit_goal_snapshot_process(db_path: str, revision: int, status: str,
                                  checkpoint_ref: str, output_queue) -> None:
    """Commit one Goal snapshot from an independent SQLite process."""
    store = SQLiteRuntimeStore(db_path)
    try:
        state = {
            "revision": revision,
            "status": status,
            "checkpoint_ref": checkpoint_ref,
        }
        output_queue.put({
            "revision": revision,
            "ok": store.commit_task_turn_with_goal_snapshot(
                "task-1", 1, status, checkpoint_ref, state),
        })
    finally:
        store.close()


def _hard_exit_before_goal_snapshot(db_path: str) -> None:
    """Exit before opening a commit, leaving the shared ledger untouched."""
    store = SQLiteRuntimeStore(db_path)
    os._exit(0)


def _resume_unconfirmed_handoff_process(root: str, db_path: str,
                                        output_queue) -> None:
    """Resume a persisted, unconfirmed ContextHandoff in a new process."""
    store = SQLiteRuntimeStore(db_path)
    adapter = _ConfirmingDurableAdapter(missing=True)
    try:
        controller = GoalController(
            Path(root) / "goal.json",
            GoalSpec(
                goal_id="goal-1", objective="完成目标", acceptance="有证据",
                max_beats=3, contract_bundle=_handoff_bundle(),
            ),
            adapter,
        )
        result = _runner(controller, store).run(resume=True)
        state = controller.load_state()
        output_queue.put({
            "result": result,
            "status": state.status,
            "phase": state.phase,
            "handoff_confirmed": state.handoff_confirmed,
            "reason": state.reason,
            "build_count": adapter.build_count,
            "result_count": adapter.result_count,
            "confirmation_flags": list(adapter.confirmation_flags),
        })
    finally:
        store.close()


def _hard_exit_after_task_update(db_path: str, revision: int = 2,
                                 status: str = "running",
                                 checkpoint_ref: str = "crashed") -> None:
    """Exit after the task UPDATE but before the Goal snapshot INSERT."""
    store = SQLiteRuntimeStore(db_path)

    class _CrashConnection:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, sql, parameters=()):
            cursor = self._connection.execute(sql, parameters)
            if sql.lstrip().upper().startswith("UPDATE TASKS SET"):
                os._exit(23)
            return cursor

        def __getattr__(self, name):
            return getattr(self._connection, name)

    store._db = _CrashConnection(store._db)
    store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, status, checkpoint_ref, {
            "revision": revision, "status": status,
            "checkpoint_ref": checkpoint_ref,
        })


def _hold_goal_lease(db_path: str, lease_key: str,
                     ready_queue, release_queue) -> None:
    """Keep the Goal lease while another process attempts a full resume."""
    store = SQLiteRuntimeStore(db_path)
    try:
        ready_queue.put(store.try_acquire_run_lease(lease_key))
        release_queue.get(timeout=20)
    finally:
        store.release_run_lease(lease_key)
        store.close()


def _resume_goal_while_lease_is_held(root: str, db_path: str, output_queue) -> None:
    """Run the real DurableGoalRunner entry while another process owns the lease."""
    store = SQLiteRuntimeStore(db_path)
    adapter = _Adapter([])
    try:
        controller = _controller(Path(root), adapter)
        result = _runner(controller, store).run(resume=True)
        output_queue.put({
            "status": result["status"],
            "reason": result.get("reason"),
            "build_count": adapter.build_count,
        })
    finally:
        store.close()


def _crash_after_task_commit(root: str, db_path: str) -> None:
    """Hard-exit after intent plus SQLite commit and before final Goal JSON."""
    store = SQLiteRuntimeStore(db_path)
    try:
        store.create_session("session-1", {})
        adapter = _Adapter([
            GoalDecision(True, "completed", verified=True),
        ], runtime_value="MODEL_SECRET_TEST_ONLY")
        controller = _controller(Path(root), adapter)
        controller.load_state()
        controller._write_state()

        original_write = controller._write_state
        write_count = 0

        def interrupt_write():
            nonlocal write_count
            write_count += 1
            if write_count <= 2:
                return original_write()
            raise KeyboardInterrupt

        controller._write_state = interrupt_write
        _runner(controller, store).run(resume=False)
    except KeyboardInterrupt:
        # Deliberately skip finally to model an abrupt process termination.
        os._exit(17)
    finally:
        store.close()


def _crash_before_task_commit(root: str, db_path: str) -> None:
    """Hard-exit after intent but before SQLite task commit."""
    store = SQLiteRuntimeStore(db_path)
    try:
        store.create_session("session-1", {})
        adapter = _Adapter([
            GoalDecision(True, "completed", verified=True),
        ], runtime_value="MODEL_SECRET_TEST_ONLY")
        controller = _controller(Path(root), adapter)
        controller.load_state()
        controller._write_state()

        def hard_exit_before_commit(*_args, **_kwargs):
            os._exit(18)

        store.commit_task_turn = hard_exit_before_commit
        _runner(controller, store).run(resume=False)
    finally:
        store.close()


def _crash_before_first_running_commit(root: str, db_path: str) -> None:
    """Hard-exit before the first running TaskDriver commit on max_beats."""
    store = SQLiteRuntimeStore(db_path)
    try:
        store.create_session("session-1", {})
        adapter = _Adapter([
            GoalDecision(False, "running", progress=True),
        ], runtime_value="MODEL_SECRET_TEST_ONLY")
        controller = _controller(Path(root), adapter, max_beats=1)
        controller.load_state()
        controller._write_state()

        def hard_exit_before_first_commit(*_args, **_kwargs):
            os._exit(21)

        store.commit_task_turn = hard_exit_before_first_commit
        _runner(controller, store).run(resume=False)
    finally:
        store.close()


def _crash_before_max_beats_failed_commit(root: str, db_path: str) -> None:
    """Hard-exit after the running commit and before max_beats failure commit."""
    store = SQLiteRuntimeStore(db_path)
    try:
        store.create_session("session-1", {})
        adapter = _Adapter([
            GoalDecision(False, "running", progress=True),
        ], runtime_value="MODEL_SECRET_TEST_ONLY")
        controller = _controller(Path(root), adapter, max_beats=1)
        controller.load_state()
        controller._write_state()
        calls = 0
        original_commit = store.commit_task_turn

        def hard_exit_on_failed_commit(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                os._exit(19)
            return original_commit(*args, **kwargs)

        store.commit_task_turn = hard_exit_on_failed_commit
        _runner(controller, store).run(resume=False)
    finally:
        store.close()


def _crash_after_max_beats_failed_commit(root: str, db_path: str) -> None:
    """Hard-exit after max_beats failure commit and before final Goal JSON."""
    store = SQLiteRuntimeStore(db_path)
    try:
        store.create_session("session-1", {})
        adapter = _Adapter([
            GoalDecision(False, "running", progress=True),
        ], runtime_value="MODEL_SECRET_TEST_ONLY")
        controller = _controller(Path(root), adapter, max_beats=1)
        controller.load_state()
        controller._write_state()
        original_write = controller._write_state
        writes = 0

        def hard_exit_before_final_goal_write():
            nonlocal writes
            writes += 1
            if writes == 4:
                os._exit(20)
            return original_write()

        controller._write_state = hard_exit_before_final_goal_write
        _runner(controller, store).run(resume=False)
    finally:
        store.close()


def _resume_after_subprocess_crash(root: str, db_path: str, output_queue) -> None:
    """Open the same stores twice and prove idempotent pending recovery."""
    store = SQLiteRuntimeStore(db_path)
    try:
        first_adapter = _Adapter([])
        controller = _controller(Path(root), first_adapter)
        first = _runner(controller, store).run(resume=True)
        first_state = controller.load_state()
        task = store.get_task("task-1")
        second_adapter = _Adapter([])
        second_controller = _controller(Path(root), second_adapter)
        second = _runner(second_controller, store).run(resume=True)
        second_state = second_controller.load_state()
        output_queue.put({
            "status": first["status"],
            "reason": first.get("reason"),
            "goal_status": first_state.status,
            "task_status": task["status"] if task else None,
            "second_status": second["status"],
            "second_goal_status": second_state.status,
            "second_task_status": (
                store.get_task("task-1")["status"]
                if store.get_task("task-1") else None
            ),
            "first_build_count": first_adapter.build_count,
            "second_build_count": second_adapter.build_count,
        })
    finally:
        store.close()


def _resume_after_precommit_crash(root: str, db_path: str, output_queue) -> None:
    """Safely retry the same-generation task commit once, without a model run."""
    store = SQLiteRuntimeStore(db_path)
    calls = 0
    original_commit = store.commit_task_turn

    def counted_commit(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_commit(*args, **kwargs)

    store.commit_task_turn = counted_commit
    try:
        adapter = _Adapter([])
        controller = _controller(Path(root), adapter)
        result = _runner(controller, store).run(resume=True)
        state = controller.load_state()
        task = store.get_task("task-1")
        output_queue.put({
            "status": result["status"],
            "reason": result.get("reason"),
            "goal_status": state.status,
            "task_status": task["status"] if task else None,
            "retry_commit_count": calls,
            "build_count": adapter.build_count,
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


class _IntentObservingRuntime(_Runtime):
    def __init__(self, state_path: Path) -> None:
        super().__init__()
        self.state_path = state_path
        self.pending_task_start_at_run = None

    def run(self) -> str:
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.pending_task_start_at_run = payload.get("pending_task_start")
        return super().run()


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


class _DoubleCompactingRuntime(_CompactingRuntime):
    def __init__(self, first_payload, second_payload) -> None:
        super().__init__(first_payload)
        self.second_payload = second_payload

    def run(self) -> str:
        super().run()
        digest_text = str(self.second_payload.get("context_digest_text") or "")
        self.messages.append({"role": "user", "content": digest_text})
        second_event = SimpleNamespace(
            kind="context_compacted", payload=self.second_payload)
        for listener in tuple(self.listeners):
            listener(second_event)
        return "double-compacted"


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
                 fail_build: bool = False,
                 runtime_value: str = "result") -> None:
        self.decisions = list(decisions)
        self.fail_build = fail_build
        self.runtime_value = runtime_value
        self.build_count = 0
        self.resume_plans = []
        self.runtime = None

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        if self.fail_build:
            raise RuntimeError("synthetic adapter failure")
        self.runtime = _Runtime(self.runtime_value)
        return self.runtime

    def handle_result(self, result):
        return self.decisions.pop(0)

    def handle_skip(self):
        return self.decisions.pop(0)


class _IntentObservingAdapter(_Adapter):
    def __init__(self, state_path: Path, decisions: list[GoalDecision]) -> None:
        super().__init__(decisions)
        self.state_path = state_path

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        self.runtime = _IntentObservingRuntime(self.state_path)
        return self.runtime


class _CrashBeforeRunRuntime(_Runtime):
    def run(self) -> str:
        raise KeyboardInterrupt


class _CrashBeforeRunAdapter(_Adapter):
    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        self.runtime = _CrashBeforeRunRuntime()
        return self.runtime


class _CompactingDurableAdapter:
    def __init__(self, payload) -> None:
        self.payload = payload
        self.runtime = None
        self.engineer_context = None
        self.handle_result_calls = 0
        self.build_count = 0

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None, resume_plan=None,
                      request_budget=None,
                      handoff_confirmation_required=False):
        self.build_count += 1
        self.engineer_context = engineer_context
        self.runtime = _CompactingRuntime(self.payload)
        return self.runtime

    def handle_result(self, result):
        self.handle_result_calls += 1
        return GoalDecision(True, "completed", verified=True)

    def handle_skip(self):
        return GoalDecision(True, "paused", reason="skipped")


class _ConfirmingDurableAdapter(_CompactingDurableAdapter):
    def __init__(self, confirmation=None, *, missing=False,
                 missing_decision=None) -> None:
        super().__init__({})
        self.confirmation = confirmation
        self.missing = missing
        self.missing_decision = missing_decision
        self.confirmation_flags = []
        self.result_count = 0

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None, resume_plan=None,
                      request_budget=None,
                      handoff_confirmation_required=False):
        self.engineer_context = engineer_context
        self.confirmation_flags.append(handoff_confirmation_required)
        self.runtime = _Runtime()
        return self.runtime

    def handle_result(self, result):
        self.result_count += 1
        if self.confirmation_flags and self.confirmation_flags[0]:
            if self.missing:
                if self.missing_decision is not None:
                    return self.missing_decision
                return GoalDecision(True, "running")
            self.confirmation_flags[0] = False
            return GoalDecision(
                False,
                "running",
                phase="takeover_confirmed",
                next_action="continue",
                reason="handoff_confirmed",
                handoff_confirmation=self.confirmation,
            )
        return GoalDecision(
            True, "paused", phase="awaiting_next_step",
            next_action="continue", reason="confirmation verified",
        )


class _ConfirmThenCompactDurableAdapter(_CompactingDurableAdapter):
    """确认拍后紧邻执行拍的 runtime 会在内部触发一次压缩事件。"""

    def __init__(self, confirmation, payload) -> None:
        super().__init__(payload)
        self.confirmation = confirmation
        self.confirmation_flags = []
        self.handle_result_calls = 0
        self.confirmed = False
        self.post_compaction_decisions = [
            GoalDecision(
                True,
                "paused",
                phase="awaiting_next_step",
                next_action="continue",
                reason="execution paused after compaction",
            ),
        ]

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None, resume_plan=None,
                      request_budget=None,
                      handoff_confirmation_required=False):
        self.build_count += 1
        self.engineer_context = engineer_context
        self.confirmation_flags.append(handoff_confirmation_required)
        self.runtime = (
            _Runtime() if handoff_confirmation_required
            else _CompactingRuntime(self.payload)
        )
        return self.runtime

    def handle_result(self, result):
        self.handle_result_calls += 1
        if not self.confirmed:
            self.confirmed = True
            return GoalDecision(
                False,
                "running",
                phase="takeover_confirmed",
                next_action="continue",
                reason="handoff_confirmed",
                handoff_confirmation=self.confirmation,
            )
        return self.post_compaction_decisions.pop(0)


class _ConfirmThenDoubleCompactDurableAdapter(
        _ConfirmThenCompactDurableAdapter):
    def __init__(self, confirmation, first_payload, second_payload) -> None:
        super().__init__(confirmation, first_payload)
        self.second_payload = second_payload

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      engineer_context=None, resume_plan=None,
                      request_budget=None,
                      handoff_confirmation_required=False):
        self.build_count += 1
        self.engineer_context = engineer_context
        self.confirmation_flags.append(handoff_confirmation_required)
        self.runtime = (
            _Runtime() if handoff_confirmation_required
            else _DoubleCompactingRuntime(self.payload, self.second_payload)
        )
        return self.runtime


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


class _RequestAttemptsRuntime:
    def __init__(self, request_budget, result_status=None) -> None:
        self.request_budget = request_budget
        self.result_status = result_status

    def run(self):
        assert self.request_budget.reserve_attempt()
        if self.result_status is None:
            return "completed"
        return SimpleNamespace(status=self.result_status)


class _RequestAttemptsAdapter(_Adapter):
    def __init__(self, decisions, *, result_status=None) -> None:
        super().__init__(decisions)
        self.result_status = result_status
        self.request_budget = None

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None, request_budget=None):
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        self.request_budget = request_budget
        return _RequestAttemptsRuntime(request_budget, self.result_status)


class _BudgetRuntime:
    def __init__(self, request_budget) -> None:
        self.request_budget = request_budget

    def run(self) -> str:
        self.request_budget.begin_request()
        assert self.request_budget.reserve_attempt()
        self.request_budget.settle_request(1, 1)
        return "budget was settled"


class _CompletedUsageRuntime:
    def __init__(self, request_budget, tokens: int) -> None:
        self.request_budget = request_budget
        self.tokens = tokens

    def run(self):
        self.request_budget.begin_request()
        assert self.request_budget.reserve_attempt()
        self.request_budget.settle_request(1, self.tokens - 1)
        return SimpleNamespace(status="completed")


class _CompletedUsageAdapter(_Adapter):
    def __init__(self, tokens: int) -> None:
        super().__init__([GoalDecision(True, "completed", verified=True)])
        self.tokens = tokens
        self.request_budget = None

    def build_runtime(self, *, cancel_event=None, goal_context=None,
                      resume_plan=None, request_budget=None):
        self.request_budget = request_budget
        return _CompletedUsageRuntime(request_budget, self.tokens)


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


def test_fresh_generation_loads_persisted_goal_snapshot_before_running(
    tmp_path: Path, runtime_store: SQLiteRuntimeStore,
):
    """resume=False skips recovery gates but keeps the persisted Goal state."""
    first = _controller(tmp_path, _Adapter([]))
    first.load_state()
    first._write_state()
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )

    second_adapter = _Adapter([
        GoalDecision(True, "completed", verified=True),
    ])
    second = _controller(tmp_path, second_adapter)
    result = _runner(second, runtime_store).run(resume=False)

    assert result["status"] == "completed"
    assert result["task_status"] == "completed"
    assert second_adapter.build_count == 1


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


def test_max_beats_preview_keeps_original_task_status_until_apply(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    committed_statuses = []
    original_commit = runtime_store.commit_task_turn

    def record_commit(task_id, generation, status, checkpoint_ref):
        committed_statuses.append(status)
        return original_commit(task_id, generation, status, checkpoint_ref)

    monkeypatch.setattr(runtime_store, "commit_task_turn", record_commit)
    controller = _controller(
        tmp_path,
        _Adapter([GoalDecision(False, "running", progress=True)]),
        max_beats=1,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    state = controller.load_state()
    task = runtime_store.get_task("task-1")
    assert result["status"] == "budget_exhausted"
    assert result["reason"] == "max_beats"
    assert state.status == "budget_exhausted"
    assert state.reason == "max_beats"
    assert task["status"] == "failed"
    assert committed_statuses[0] == "running"
    assert committed_statuses[-1] == "failed"


def test_pending_verified_completion_recovery_preserves_completed_task(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    bundle = _handoff_bundle()
    verified_intent = replace(
        bundle.intent_slice,
        status="verified",
        evidence_refs=("tool_success",),
        unresolved=(),
        intent_hash="",
    )
    verified_envelope = replace(
        bundle.engineer_envelope,
        intent_slice=verified_intent,
        envelope_hash="",
    )
    bundle = GoalContractBundle(verified_intent, verified_envelope)

    class _ContractAdapter(_Adapter):
        def build_runtime(self, *, cancel_event=None, goal_context=None,
                          engineer_context=None, resume_plan=None,
                          request_budget=None):
            return super().build_runtime(
                cancel_event=cancel_event,
                goal_context=goal_context,
                resume_plan=resume_plan,
            )

    adapter = _ContractAdapter([GoalDecision(True, "completed", verified=True)])
    spec = GoalSpec(
        goal_id="goal-1", objective="完成目标", acceptance="有证据",
        max_beats=5, contract_bundle=bundle,
    )
    controller = GoalController(tmp_path / "goal.json", spec, adapter)
    controller.load_state()
    controller._write_state()
    original_write = controller._write_state
    write_count = 0

    def interrupt_after_intent():
        nonlocal write_count
        write_count += 1
        if write_count <= 2:
            return original_write()
        raise KeyboardInterrupt

    monkeypatch.setattr(controller, "_write_state", interrupt_after_intent)
    with pytest.raises(KeyboardInterrupt):
        _runner(controller, runtime_store).run(resume=False)

    crashed = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert crashed["pending_task_commit"]["task_status"] == "completed"
    assert runtime_store.get_task("task-1")["status"] == "completed"

    resumed_adapter = _ContractAdapter([])
    resumed_controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        resumed_adapter,
    )
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    state = resumed_controller.load_state()
    task = runtime_store.get_task("task-1")
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "binary_grade_required"
    assert result["task_status"] == "completed"
    assert state.status == "needs_reconciliation"
    assert state.reason == "binary_grade_required"
    assert task["status"] == "completed"
    assert resumed_adapter.build_count == 0
    assert "pending_task_commit" not in json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )


def test_pending_accepted_grade_recovery_verifies_pending_intent(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    bundle = _handoff_bundle()
    pending_intent = replace(
        bundle.intent_slice,
        status="pending",
        evidence_refs=(),
        unresolved=(),
        intent_hash="",
    )
    pending_envelope = replace(
        bundle.engineer_envelope,
        intent_slice=pending_intent,
        envelope_hash="",
    )
    bundle = GoalContractBundle(pending_intent, pending_envelope)
    grade = BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore(
            "exists", 1, (
                "tool_success", "tool_success:read_file",
                "tool_success:read_file:call-3",
            ),
        ),),
        "advisor",
    )

    adapter = _Adapter([])
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        adapter,
    )
    controller.load_state()
    controller._write_state()
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status="completed", checkpoint_ref="checkpoint-3",
    )
    _runner(controller, runtime_store)._prepare_pending_task_commit(
        "task-1",
        1,
        TurnDecision(True, "completed", checkpoint_ref="checkpoint-3"),
        GoalDecision(
            True, "completed", verified=True, binary_grade=grade,
        ),
        5,
    )

    resumed_adapter = _Adapter([])
    resumed_controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        resumed_adapter,
    )
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    state = resumed_controller.load_state()
    task = runtime_store.get_task("task-1")
    assert result["status"] == "completed"
    assert state.status == "completed"
    assert state.pending_task_commit is None
    assert state.last_grade is not None
    assert state.last_grade.status == "accepted"
    assert state.last_grade.evidence_refs == (
        "tool_success", "tool_success:read_file",
        "tool_success:read_file:call-3",
    )
    assert state.evidence_refs == (
        "tool_success", "tool_success:read_file",
        "tool_success:read_file:call-3",
    )
    assert task["status"] == "completed"
    assert resumed_adapter.build_count == 0
    assert "pending_task_commit" not in json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )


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
            max_beats=3, stagnation_limit=1, contract_bundle=bundle,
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


def test_unconfirmed_context_handoff_survives_cross_process_resume(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """A restarted process must still await handoff confirmation."""
    digest_text = "[COMPACTED CONTEXT]\n已完成授权读取，下一步检查证据。"
    adapter = _CompactingDurableAdapter({
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(
            digest_text.encode("utf-8")).hexdigest(),
        "context_digest_text": digest_text,
    })
    bundle = _handoff_bundle()
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, stagnation_limit=1, contract_bundle=bundle,
        ),
        adapter,
    )
    first = _runner(controller, runtime_store).run(resume=False)
    assert first["phase"] == "context_handoff"
    assert controller.load_state().handoff_confirmed is False

    context = multiprocessing.get_context("spawn")
    output_queue = context.Queue()
    worker = context.Process(
        target=_resume_unconfirmed_handoff_process,
        args=(str(tmp_path), str(tmp_path / "runtime.sqlite3"), output_queue),
    )
    worker.start()
    try:
        worker.join(20)
        assert worker.exitcode == 0
    finally:
        if worker.is_alive():
            worker.terminate()
            worker.join(2)
    resumed = output_queue.get(timeout=5)

    assert resumed["phase"] == "context_handoff"
    assert resumed["handoff_confirmed"] is False
    assert resumed["status"] in {"paused", "needs_reconciliation", "running"}
    assert resumed["result_count"] == 1
    assert resumed["confirmation_flags"] == [True]
    assert resumed["result"]["phase"] == "context_handoff"


def test_durable_repeated_context_digest_preserves_block_reason(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    repeated_digest = "c" * 64
    repeated_payload = {
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": repeated_digest,
    }
    adapter = _CompactingDurableAdapter(repeated_payload)
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=4, contract_bundle=_handoff_bundle(),
        ),
        adapter,
    )

    first = _runner(controller, runtime_store).run(resume=False)
    assert first["status"] == "paused"
    assert first["reason"] == "context handoff requires takeover"
    handoff = controller.spec.contract_bundle.context_handoff
    controller.confirm_handoff(confirmation=HandoffConfirmation.for_contract(
        handoff, controller.spec.contract_bundle.intent_slice,
        controller.spec.contract_bundle.engineer_envelope,
    ))

    repeated = _runner(controller, runtime_store).run(resume=True)
    state = controller.load_state()
    assert repeated["status"] == "paused"
    assert repeated["phase"] == "context_handoff"
    assert repeated["reason"] == "context_handoff_repeated_digest"
    assert state.reason == "context_handoff_repeated_digest"
    assert adapter.build_count == 2
    assert adapter.handle_result_calls == 0

    fresh_digest = "d" * 64
    adapter.payload = {
        **repeated_payload,
        "summary_sha256": fresh_digest,
    }
    fresh = _runner(controller, runtime_store).run(resume=True)
    assert fresh["status"] == "paused"
    assert fresh["reason"] == "context handoff requires takeover"
    assert (
        controller.spec.contract_bundle.context_handoff.context_digest_sha256
        == fresh_digest
    )
    assert adapter.build_count == 3


def test_durable_response_confirmation_is_committed_with_receipt_digest(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    bundle = _handoff_bundle()
    confirmation = HandoffConfirmation.for_contract(
        bundle.context_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    )
    adapter = _ConfirmingDurableAdapter(confirmation)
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
    assert result["status"] == "paused"
    assert result["beat_count"] == 2
    assert adapter.confirmation_flags[0] is False
    assert adapter.result_count == 2
    assert state.handoff_confirmed is True
    assert state.handoff_confirmation_sha256 == confirmation.confirmation_sha256
    assert state.phase == "awaiting_next_step"
    assert state.stagnation_count == 0
    assert state.beat_count == 2
    assert state.pending_task_commit is None


def test_durable_confirmed_runtime_compaction_does_not_spawn_new_handoff(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    digest_text = "[COMPACTED CONTEXT]\n已完成授权读取，下一步检查证据。"
    payload = {
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(
            digest_text.encode("utf-8")).hexdigest(),
        "context_digest_text": digest_text,
    }
    bundle = _handoff_bundle()
    confirmation = HandoffConfirmation.for_contract(
        bundle.context_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    )
    adapter = _ConfirmThenCompactDurableAdapter(confirmation, payload)
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=4, stagnation_limit=1, contract_bundle=bundle,
        ),
        adapter,
    )
    initial_handoff_id = bundle.context_handoff.handoff_id

    result = _runner(controller, runtime_store).run(resume=False)

    state = controller.load_state()
    assert adapter.confirmation_flags == [True, False]
    assert adapter.handle_result_calls == 2
    assert result["status"] == "paused"
    assert result["phase"] == "awaiting_next_step"
    assert state.handoff_confirmed is True
    assert state.handoff_id == initial_handoff_id
    assert controller.spec.contract_bundle.context_handoff.handoff_id == (
        initial_handoff_id)
    assert state.phase == "awaiting_next_step"
    assert state.reason == "execution paused after compaction"

    # 后续独立恢复中的真实压缩仍必须能够创建新的 Handoff。
    fresh_digest = "[COMPACTED CONTEXT]\n下一阶段出现新的压缩证据。"
    adapter.payload = {
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(
            fresh_digest.encode("utf-8")).hexdigest(),
        "context_digest_text": fresh_digest,
    }
    later = _runner(controller, runtime_store).run(resume=True)
    later_state = controller.load_state()
    assert later["status"] == "paused"
    assert later["phase"] == "context_handoff"
    assert later_state.handoff_id != initial_handoff_id
    assert later_state.context_handoff is not None
    assert later_state.context_handoff.context_digest_text == fresh_digest


def test_durable_confirmed_runtime_second_compaction_spawns_new_handoff(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_digest = "[COMPACTED CONTEXT]\n确认拍内的压缩。"
    second_digest = "[COMPACTED CONTEXT]\n同一runtime中的新压缩。"
    first_payload = {
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(
            first_digest.encode("utf-8")).hexdigest(),
        "context_digest_text": first_digest,
    }
    second_payload = {
        **first_payload,
        "summary_sha256": hashlib.sha256(
            second_digest.encode("utf-8")).hexdigest(),
        "context_digest_text": second_digest,
    }
    bundle = _handoff_bundle()
    confirmation = HandoffConfirmation.for_contract(
        bundle.context_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    )
    adapter = _ConfirmThenDoubleCompactDurableAdapter(
        confirmation, first_payload, second_payload)
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=4, stagnation_limit=1, contract_bundle=bundle,
        ),
        adapter,
    )

    first = _runner(controller, runtime_store).run(resume=False)
    assert first["status"] == "paused"
    assert first["phase"] == "context_handoff"
    assert adapter.build_count == 2
    initial_handoff_id = bundle.context_handoff.handoff_id
    state = controller.load_state()
    assert state.handoff_id != initial_handoff_id
    assert state.context_handoff is not None
    assert state.context_handoff.context_digest_text == second_digest


def test_durable_running_result_without_response_confirmation_fails_closed(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _ConfirmingDurableAdapter(missing=True)
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, contract_bundle=_handoff_bundle(),
        ),
        adapter,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    state = controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert state.reason == "handoff_confirmation_response_missing"
    assert adapter.result_count == 1
    assert state.handoff_confirmed is False


def test_durable_failure_without_confirmation_stops_and_keeps_classification(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _ConfirmingDurableAdapter(
        missing=True,
        missing_decision=GoalDecision(
            False,
            "running",
            reason="provider refusal",
            failure_classification="MODEL_REFUSAL",
        ),
    )
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, contract_bundle=_handoff_bundle(),
        ),
        adapter,
    )

    result = _runner(controller, runtime_store).run(resume=False)

    state = controller.load_state()
    assert result["status"] == "running"
    assert result["failure_classification"] == "MODEL_REFUSAL"
    assert state.status == "running"
    assert state.failure_classification == "MODEL_REFUSAL"
    assert state.handoff_confirmed is False
    assert adapter.result_count == 1
    assert len(adapter.confirmation_flags) == 1


def test_durable_handoff_confirmation_recovers_from_atomic_commit_failure(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    bundle = _handoff_bundle()
    confirmation = HandoffConfirmation.for_contract(
        bundle.context_handoff,
        bundle.intent_slice,
        bundle.engineer_envelope,
    )
    adapter = _ConfirmingDurableAdapter(confirmation)
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=3, contract_bundle=bundle,
        ),
        adapter,
    )
    original = runtime_store.commit_task_turn_with_goal_snapshot
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        return original(*args, **kwargs)

    monkeypatch.setattr(
        runtime_store, "commit_task_turn_with_goal_snapshot", fail_once)
    runner = _runner(controller, runtime_store)

    first = runner.run(resume=False)
    pending_state = controller.load_state()

    assert first["status"] == "needs_reconciliation"
    assert pending_state.handoff_confirmed is False
    assert pending_state.pending_task_commit is not None
    pending_desired = pending_state.pending_task_commit["desired_state"]
    assert pending_desired["handoff_confirmed"] is True
    assert pending_desired["handoff_confirmation_sha256"] == (
        confirmation.confirmation_sha256)

    recovered = _runner(controller, runtime_store).run(resume=True)
    state = controller.load_state()

    assert recovered["status"] == "paused"
    assert state.handoff_confirmed is True
    assert state.handoff_confirmation_sha256 == (
        confirmation.confirmation_sha256)
    assert state.pending_task_commit is None
    assert calls >= 2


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
    assert result["failure_classification"] == "BUDGET_EXCEEDED"
    assert state.failure_classification == "BUDGET_EXCEEDED"


@pytest.mark.parametrize(
    ("decision", "expected_task_status"),
    [
        (GoalDecision(True, "paused", reason="manual_pause"), "running"),
        (GoalDecision(True, "completed", verified=True), "completed"),
    ],
    ids=["paused", "completed"],
)
def test_request_attempts_exhaustion_preserves_explicit_runtime_completion(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        decision: GoalDecision, expected_task_status: str):
    adapter = _RequestAttemptsAdapter([decision], result_status="completed")
    controller = _controller(tmp_path, adapter)

    result = _runner(
        controller, runtime_store, task_budget={"max_attempts": 1}
    ).run(resume=False)

    assert result["status"] == decision.status
    assert result["reason"] == decision.reason
    assert runtime_store.get_task("task-1")["status"] == expected_task_status


def test_request_attempts_exhaustion_without_runtime_status_stays_budget_exhausted(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _RequestAttemptsAdapter([
        GoalDecision(True, "completed", verified=True),
    ])
    controller = _controller(tmp_path, adapter)

    result = _runner(
        controller, runtime_store, task_budget={"max_attempts": 1}
    ).run(resume=False)

    assert result["status"] == "budget_exhausted"
    assert result["reason"] == "request_attempts"
    assert runtime_store.get_task("task-1")["status"] == "failed"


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


@pytest.mark.parametrize(
    ("tokens", "expected_status", "expected_task_status"),
    [(10, "completed", "completed"),
     (11, "budget_exhausted", "failed")],
    ids=["exact_limit", "strict_overrun"],
)
def test_completed_runtime_cannot_hide_strict_token_overrun(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore,
        tokens: int, expected_status: str, expected_task_status: str):
    adapter = _CompletedUsageAdapter(tokens)
    controller = _controller(tmp_path, adapter, max_tokens=10)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == expected_status
    assert runtime_store.get_task("task-1")["status"] == expected_task_status
    assert adapter.request_budget.tokens_used == tokens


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


def test_resume_plan_forwards_checkpoint_outcome_and_legacy_defaults(
        runtime_store: SQLiteRuntimeStore):
    runtime_store.begin_run(
        "session-1", "outcome-run", [{"role": "user", "content": "hi"}],
    )
    runtime_store.save_checkpoint("session-1", "outcome-run", {
        "budget": {}, "unfinished_calls": [], "pending_approvals": [],
        "subtask_refs": [], "run_status": "budget_exceeded",
        "error_kind": "budget", "error": "sample",
    })
    plan = runtime_store.build_resume_plan("session-1")
    assert plan is not None
    assert plan["run_status"] == "budget_exceeded"
    assert plan["error_kind"] == "budget"
    assert plan["error"] == "sample"

    runtime_store.save_checkpoint("session-1", "outcome-run", {
        "budget": {}, "unfinished_calls": [], "pending_approvals": [],
        "subtask_refs": [],
    })
    legacy_plan = runtime_store.build_resume_plan("session-1")
    assert legacy_plan is not None
    assert legacy_plan["run_status"] == ""
    assert legacy_plan["error_kind"] == ""
    assert legacy_plan["error"] == ""


def test_resume_preserves_checkpoint_failure_classification_without_retry(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _BudgetAdapter()
    controller = _controller(tmp_path, adapter, max_tokens=10)
    runner = _runner(controller, runtime_store)

    classification = runner._preserve_checkpoint_failure_classification({
        "run_status": "model_error",
        "error_kind": "provider_content_filter",
        "error": "provider blocked the request",
    })

    state = controller.load_state()
    assert classification == "PROVIDER_CONTENT_FILTER"
    assert state.failure_classification == "PROVIDER_CONTENT_FILTER"
    assert adapter.build_count == 0

    runner._preserve_checkpoint_failure_classification({
        "run_status": "model_error",
        "error_kind": "model_refusal",
    })
    assert controller.load_state().failure_classification == (
        "PROVIDER_CONTENT_FILTER")


def test_resume_plan_isolated_by_task_within_shared_session(
        runtime_store: SQLiteRuntimeStore):
    runtime_store.create_task(
        "session-1", "task-a", "request-a", {"max_tokens": 10})
    runtime_store.create_task(
        "session-1", "task-b", "request-b", {"max_tokens": 20})

    def save_run(run_id: str, task_id: str, turn: int, tokens: int) -> None:
        runtime_store.begin_run(
            "session-1", run_id, [{"role": "user", "content": task_id}],
            task_id=task_id,
        )
        runtime_store.save_checkpoint("session-1", run_id, {
            "turn": turn,
            "budget": {"max_tokens": 20, "tokens_used": tokens},
            "unfinished_calls": [],
            "pending_approvals": [],
            "subtask_refs": [],
        })
        runtime_store.finish_run("session-1", run_id, "completed", {})

    save_run("run-a", "task-a", 1, 2)
    save_run("run-b", "task-b", 9, 7)

    task_a_plan = runtime_store.build_resume_plan("session-1", task_id="task-a")
    task_b_plan = runtime_store.build_resume_plan("session-1", task_id="task-b")

    assert task_a_plan is not None and task_b_plan is not None
    assert task_a_plan["run_id"] == "run-a"
    assert task_a_plan["turn"] == 1
    assert task_a_plan["budget"].tokens_used == 2
    assert task_b_plan["run_id"] == "run-b"
    assert task_b_plan["turn"] == 9
    assert task_b_plan["budget"].tokens_used == 7


def test_missing_resume_plan_reconciles_without_resetting_finite_budget(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)
    assert first["status"] == "running"
    task_before = runtime_store.get_task("task-1")
    assert task_before is not None
    runtime_store._db.execute("DELETE FROM checkpoints WHERE session_id=?",
                              ("session-1",))
    runtime_store._db.commit()

    resumed_adapter = _BudgetAdapter()
    resumed_controller = _controller(tmp_path, resumed_adapter, max_tokens=10)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    task_after = runtime_store.get_task("task-1")
    state = resumed_controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "budget_snapshot_missing"
    assert task_after["generation"] == task_before["generation"]
    assert task_after["status"] == task_before["status"]
    assert state.reason == "budget_snapshot_missing"
    assert resumed_adapter.build_count == 0


def test_budget_snapshot_missing_limit_and_usage_reconciles(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)
    assert first["status"] == "running"
    task_before = runtime_store.get_task("task-1")
    checkpoint = runtime_store.load_latest_checkpoint("session-1")
    assert task_before is not None and checkpoint is not None
    payload = json.loads(
        runtime_store._db.execute(
            "SELECT state_json FROM checkpoints WHERE session_id=? "
            "ORDER BY version DESC LIMIT 1", ("session-1",)
        ).fetchone()["state_json"]
    )
    payload["budget"].pop("max_tokens", None)
    payload["budget"].pop("tokens_used", None)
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
    assert task_after["generation"] == task_before["generation"]
    assert task_after["status"] == "needs_reconciliation"
    assert resumed_adapter.build_count == 0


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


def test_budget_snapshot_read_failure_reconciles_without_generation_progress(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "running"
    task_before = runtime_store.get_task("task-1")
    assert task_before is not None

    def fail_resume_plan(_session_id):
        raise RuntimeError("synthetic checkpoint corruption")

    monkeypatch.setattr(runtime_store, "build_resume_plan", fail_resume_plan)
    resumed_adapter = _BudgetAdapter()
    resumed_controller = _controller(tmp_path, resumed_adapter, max_tokens=10)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    task_after = runtime_store.get_task("task-1")
    state = resumed_controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "budget_snapshot_read_failed"
    assert result["generation"] == task_before["generation"]
    assert state.reason == "budget_snapshot_read_failed"
    assert task_after["generation"] == task_before["generation"]
    assert task_after["status"] == task_before["status"]
    assert resumed_adapter.build_count == 0


@pytest.mark.parametrize("failure", ["false", "raises"])
def test_incomplete_budget_snapshot_commit_failure_reconciles_without_progress(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch,
        failure: str):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "completed", verified=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "completed"
    task_before = runtime_store.get_task("task-1")
    assert task_before is not None
    checkpoint = runtime_store.load_latest_checkpoint("session-1")
    assert checkpoint is not None
    checkpoint_ref = task_before["checkpoint_ref"]
    pending_runner = _runner(first_controller, runtime_store)
    pending_runner._prepare_pending_task_commit(
        "task-1",
        task_before["generation"],
        TurnDecision(True, "completed", checkpoint_ref=checkpoint_ref),
        GoalDecision(
            True, "completed", verified=True, checkpoint_ref=checkpoint_ref,
        ),
        5,
    )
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

    if failure == "false":
        monkeypatch.setattr(
            runtime_store, "commit_task_turn",
            lambda *_args, **_kwargs: False,
        )
    else:
        def fail_commit(*_args, **_kwargs):
            raise RuntimeError("synthetic budget snapshot commit failure")

        monkeypatch.setattr(runtime_store, "commit_task_turn", fail_commit)

    resumed_adapter = _BudgetAdapter()
    resumed_controller = _controller(tmp_path, resumed_adapter, max_tokens=10)
    runner = _runner(resumed_controller, runtime_store)
    monkeypatch.setattr(
        runner, "_sync_task_binding",
        lambda *_args, **_kwargs: pytest.fail(
            "budget snapshot failure must not sync binding"
        ),
    )
    result = runner.run(resume=True)

    task_after = runtime_store.get_task("task-1")
    resumed_state = resumed_controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "budget_snapshot_commit_failed"
    assert result["task_status"] == task_before["status"]
    assert result["generation"] == task_before["generation"]
    assert result["reconciliation_evidence"] == {
        "goal_id": "goal-1",
        "task_id": "task-1",
        "generation": {"goal": 1, "task": 1},
        "status": {"goal": "completed", "task": "completed"},
        "checkpoint_ref": checkpoint_ref,
        "reason": "budget_snapshot_commit_failed",
    }
    assert resumed_state.status == "needs_reconciliation"
    assert resumed_state.reason == "budget_snapshot_commit_failed"
    assert task_after["status"] == task_before["status"]
    assert task_after["generation"] == task_before["generation"]
    assert task_after["checkpoint_ref"] == checkpoint_ref
    assert resumed_adapter.build_count == 0


def test_incomplete_budget_snapshot_blocks_pending_task_commit_resume(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "completed", verified=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "completed"
    task_before = runtime_store.get_task("task-1")
    assert task_before is not None
    assert task_before["status"] == "completed"
    checkpoint = runtime_store.load_latest_checkpoint("session-1")
    assert checkpoint is not None
    checkpoint_ref = task_before["checkpoint_ref"]

    pending_runner = _runner(first_controller, runtime_store)
    pending_runner._prepare_pending_task_commit(
        "task-1",
        task_before["generation"],
        TurnDecision(True, "completed", checkpoint_ref=checkpoint_ref),
        GoalDecision(
            True, "completed", verified=True, checkpoint_ref=checkpoint_ref,
        ),
        5,
    )
    pending_before = json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )["pending_task_commit"]
    assert pending_before["task_status"] == "completed"
    assert pending_before["desired_state"]["status"] == "completed"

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
    resumed_state = resumed_controller.load_state()
    pending_after = json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )["pending_task_commit"]
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "budget_snapshot_incomplete"
    assert task_after["status"] == "needs_reconciliation"
    assert task_after["generation"] == task_before["generation"]
    assert resumed_adapter.build_count == 0
    assert resumed_state.pending_task_commit is not None
    assert pending_after == pending_before


def test_resume_gate_precedes_incomplete_budget_snapshot_without_pending(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_adapter = _BudgetAdapter([
        GoalDecision(True, "running", progress=True),
    ])
    first_controller = _controller(tmp_path, first_adapter, max_tokens=10)
    first = _runner(first_controller, runtime_store).run(resume=False)

    assert first["status"] == "running"
    task_before = runtime_store.get_task("task-1")
    assert task_before is not None
    assert task_before["status"] == "running"
    state = first_controller.load_state()
    state.status = "waiting_approval"
    state.reason = "approval_required"
    assert state.pending_task_commit is None
    first_controller._write_state()
    checkpoint = runtime_store.load_latest_checkpoint("session-1")
    assert checkpoint is not None

    payload = json.loads(
        runtime_store._db.execute(
            "SELECT state_json FROM checkpoints WHERE session_id=? "
            "ORDER BY version DESC LIMIT 1", ("session-1",)
        ).fetchone()["state_json"]
    )
    payload["budget"].pop("tokens_used")
    assert "tokens_used" not in payload["budget"]
    runtime_store._db.execute(
        "UPDATE checkpoints SET state_json=? WHERE session_id=? AND version=?",
        (json.dumps(payload), "session-1", checkpoint["version"]),
    )
    runtime_store._db.commit()

    resumed_adapter = _BudgetAdapter()
    resumed_controller = _controller(tmp_path, resumed_adapter, max_tokens=10)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    task_after = runtime_store.get_task("task-1")
    resumed_state = resumed_controller.load_state()
    assert result["status"] == "waiting_approval"
    assert task_after["status"] == "waiting_approval"
    assert task_after["generation"] == task_before["generation"]
    assert resumed_state.status == "waiting_approval"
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


def test_pending_goal_resume_in_second_process_is_closed_by_held_lease(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """A concurrent recovery attempt cannot consume pending intent or run a model."""
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status="running", checkpoint_ref="checkpoint-1",
    )
    controller = _controller(tmp_path, _Adapter([]))
    controller.load_state()
    controller._write_state()
    runner = _runner(controller, runtime_store)
    runner._prepare_pending_task_commit(
        "task-1", 1,
        TurnDecision(True, "completed", checkpoint_ref="checkpoint-1"),
        GoalDecision(True, "completed", verified=True,
                     checkpoint_ref="checkpoint-1"),
        5,
    )
    before_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    before_task = runtime_store.get_task("task-1")

    context = multiprocessing.get_context("spawn")
    ready_queue = context.Queue()
    release_queue = context.Queue()
    result_queue = context.Queue()
    resumer = None
    lease_key = "goal:session-1:goal-1"
    holder = context.Process(
        target=_hold_goal_lease,
        args=(str(runtime_store.path), lease_key, ready_queue, release_queue),
    )
    holder.start()
    try:
        assert ready_queue.get(timeout=10) is True
        resumer = context.Process(
            target=_resume_goal_while_lease_is_held,
            args=(str(tmp_path), str(runtime_store.path), result_queue),
        )
        resumer.start()
        resumer.join(30)
        assert not resumer.is_alive()
        assert resumer.exitcode == 0
        assert result_queue.get(timeout=5) == {
            "status": "paused",
            "reason": "goal_lease_busy",
            "build_count": 0,
        }
    finally:
        if resumer is not None and resumer.is_alive():
            resumer.kill()
            resumer.join(10)
        release_queue.put(True)
        holder.join(30)
        if holder.is_alive():
            holder.kill()
            holder.join(10)
        ready_queue.close()
        release_queue.close()
        result_queue.close()
        ready_queue.join_thread()
        release_queue.join_thread()
        result_queue.join_thread()

    assert holder.exitcode == 0
    assert (tmp_path / "goal.json").read_text(encoding="utf-8") == before_goal
    assert runtime_store.get_task("task-1") == before_task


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


def test_consumed_approval_resume_clears_waiting_gate(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    controller = _controller(tmp_path, _Adapter([]))
    state = controller.load_state()
    state.status = "waiting_approval"
    state.reason = "approval_required"
    state.task_id = "task-1"
    state.task_generation = 1
    task = {
        "task_id": "task-1", "generation": 1,
        "status": "waiting_approval", "checkpoint_ref": "checkpoint-1",
    }
    calls = {}
    monkeypatch.setattr(
        runtime_store, "get_goal_snapshot",
        lambda _task_id: {
            "task_id": "task-1", "generation": 1,
            "revision": state.revision, "state_sha256": "a" * 64,
        },
    )
    monkeypatch.setattr(
        runtime_store, "list_approval_requests",
        lambda _run_id: [{"call_id": "approval-call", "status": "consumed"}],
    )
    def commit(*args, **kwargs):
        calls["args"] = args
        calls["kwargs"] = kwargs
        return True
    monkeypatch.setattr(runtime_store, "commit_task_turn_with_goal_snapshot", commit)

    runner = _runner(controller, runtime_store)
    result = runner._clear_consumed_approval_gate(
        state, task, {
            "status": "resumable", "run_id": "source-run",
            "checkpoint": {"state": {"pending_approvals": ["approval-call"]}},
        },
    )

    assert result is None
    assert runner.controller._require_state().status == "running"
    assert calls["args"][0:3] == ("task-1", 1, "running")
    assert calls["kwargs"]["expected_task_status"] == "waiting_approval"


def test_consumed_unrelated_approval_keeps_waiting_gate(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    controller = _controller(tmp_path, _Adapter([]))
    state = controller.load_state()
    state.status = "waiting_approval"
    state.task_id = "task-1"
    state.task_generation = 1
    task = {"task_id": "task-1", "generation": 1,
            "status": "waiting_approval", "checkpoint_ref": "checkpoint-1"}
    monkeypatch.setattr(
        runtime_store, "list_approval_requests",
        lambda _run_id: [{"call_id": "other-call", "status": "consumed"}],
    )
    runner = _runner(controller, runtime_store)

    result = runner._clear_consumed_approval_gate(
        state, task, {
            "status": "resumable", "run_id": "source-run",
            "checkpoint": {"state": {"pending_approvals": ["approval-call"]}},
        },
    )

    assert result is None
    assert runner.controller._require_state().status == "waiting_approval"


@pytest.mark.parametrize("failure", ["false", "raises"])
def test_resume_gate_commit_failure_reconciles_without_sync_or_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch,
        failure: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status="running", checkpoint_ref="checkpoint-1",
    )
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    state = controller.load_state()
    state.status = "waiting_approval"
    state.reason = "approval_required"
    state.checkpoint_ref = "checkpoint-1"
    controller._write_state()

    if failure == "false":
        monkeypatch.setattr(
            runtime_store, "commit_task_turn",
            lambda *_args, **_kwargs: False,
        )
    else:
        def fail_commit(*_args, **_kwargs):
            raise RuntimeError("synthetic resume gate commit failure")

        monkeypatch.setattr(runtime_store, "commit_task_turn", fail_commit)

    runner = _runner(controller, runtime_store)
    monkeypatch.setattr(
        runner, "_sync_task_binding",
        lambda *_args, **_kwargs: pytest.fail("resume gate must not sync binding"),
    )
    result = runner.run(resume=True)

    task = runtime_store.get_task("task-1")
    resumed_state = controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "resume_gate_commit_failed"
    assert result["task_status"] == "running"
    assert result["generation"] == 1
    assert result["reconciliation_evidence"] == {
        "goal_id": "goal-1",
        "task_id": "task-1",
        "generation": {"goal": None, "task": 1},
        "status": {"goal": "waiting_approval", "task": "running"},
        "checkpoint_ref": "checkpoint-1",
        "reason": "resume_gate_commit_failed",
    }
    assert resumed_state.status == "needs_reconciliation"
    assert resumed_state.reason == "resume_gate_commit_failed"
    assert task["status"] == "running"
    assert task["generation"] == 1
    assert task["checkpoint_ref"] == "checkpoint-1"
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


def test_resume_renewal_syncs_goal_generation_before_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_controller = _controller(
        tmp_path, _Adapter([GoalDecision(False, "paused")]))
    first = _runner(first_controller, runtime_store).run(resume=False)
    assert first["status"] == "paused"

    resumed_adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    assert result["status"] == "completed"
    task = runtime_store.get_task("task-1")
    state = resumed_controller.load_state()
    assert task is not None
    assert task["generation"] == 2
    assert state.task_generation == 2
    assert resumed_adapter.build_count == 1


def test_before_runtime_start_binds_goal_to_renewed_generation(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    first_controller = _controller(
        tmp_path, _Adapter([GoalDecision(False, "paused")]))
    first = _runner(first_controller, runtime_store).run(resume=False)
    assert first["status"] == "paused"
    renewed = runtime_store.renew_task_generation("task-1", allow_finished=True)
    assert renewed["generation"] == 2

    resumed_controller = _controller(tmp_path, _Adapter([]))
    resumed_controller.load_state()
    runner = _runner(resumed_controller, runtime_store)
    bridge = _GoalTaskBridge(runner)
    bridge.before_runtime_start("task-1", 2)

    state = resumed_controller.load_state()
    task = runtime_store.get_task("task-1")
    assert task is not None
    assert state.task_id == task["task_id"] == "task-1"
    assert state.task_generation == task["generation"] == 2
    assert state.pending_task_start["generation"] == 2
    assert runtime_store.commit_task_turn(
        "task-1", 1, "running", task["checkpoint_ref"],
    ) is False


def test_resume_gate_advances_only_context_handoff_generation(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _CompactingDurableAdapter({
        "original_estimated_request_tokens": 900,
        "context_window_tokens": 1000,
        "summary_sha256": hashlib.sha256(b"handoff").hexdigest(),
        "context_digest_text": "handoff",
    })
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(goal_id="goal-1", objective="完成目标", acceptance="有证据",
                 max_beats=3, contract_bundle=_handoff_bundle()),
        adapter,
    )
    assert _runner(controller, runtime_store).run(resume=False)["phase"] == (
        "context_handoff"
    )
    runtime_store.renew_task_generation("task-1", allow_finished=True)
    runner = _runner(controller, runtime_store)
    state = controller.load_state()
    task = runtime_store.get_task("task-1")
    assert task is not None
    assert runner._resume_gate(state, task) is None
    assert controller.load_state().task_generation == 2


def test_resume_gate_keeps_regular_paused_generation_mismatch_blocked(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(
        tmp_path, _Adapter([GoalDecision(False, "paused")]))
    assert _runner(controller, runtime_store).run(resume=False)["status"] == (
        "paused"
    )
    runtime_store.renew_task_generation("task-1", allow_finished=True)
    runner = _runner(controller, runtime_store)
    state = controller.load_state()
    task = runtime_store.get_task("task-1")
    assert task is not None
    assert runner._resume_gate(state, task) == "needs_reconciliation"
    assert controller.load_state().task_generation == 1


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
    assert result["failure_classification"] == "UNKNOWN_ERROR"
    payload = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert payload["status"] == "failed"
    assert payload["failure_classification"] == "UNKNOWN_ERROR"
    restored = GoalController(
        tmp_path / "goal.json",
        controller.spec,
        _Adapter([]),
    ).load_state()
    assert restored.status == "failed"
    assert restored.failure_classification == "UNKNOWN_ERROR"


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


def test_final_goal_json_write_failure_keeps_committed_intent_on_disk(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    adapter = _Adapter(
        [GoalDecision(True, "completed", verified=True)],
        runtime_value="MODEL_SECRET_TEST_ONLY",
    )
    controller = _controller(tmp_path, adapter)
    controller.load_state()
    controller._write_state()
    original_write = controller._write_state
    write_count = 0

    def fail_after_intent():
        nonlocal write_count
        write_count += 1
        if write_count <= 2:
            return original_write()
        raise IOError("synthetic final Goal JSON failure")

    monkeypatch.setattr(controller, "_write_state", fail_after_intent)
    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "goal_state_write_failed"
    assert runtime_store.get_task("task-1")["status"] == "completed"
    payload = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert payload["pending_task_commit"]["task_status"] == "completed"
    assert "MODEL_SECRET_TEST_ONLY" not in json.dumps(payload)


def test_keyboard_interrupt_after_task_commit_recovers_pending_intent(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    controller.load_state()
    controller._write_state()

    original_write = controller._write_state
    write_count = 0

    def interrupt_write():
        nonlocal write_count
        write_count += 1
        if write_count <= 2:
            return original_write()
        raise KeyboardInterrupt

    monkeypatch.setattr(controller, "_write_state", interrupt_write)

    with pytest.raises(KeyboardInterrupt):
        _runner(controller, runtime_store).run(resume=False)

    assert runtime_store.get_task("task-1")["status"] == "completed"
    payload = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert payload["status"] == "running"
    assert payload["pending_task_commit"]["task_status"] == "completed"

    resume_adapter = _Adapter([])
    resume_controller = _controller(tmp_path, resume_adapter)
    result = _runner(resume_controller, runtime_store).run(resume=True)

    assert result["status"] == "completed"
    assert resume_adapter.build_count == 0
    assert resume_controller.load_state().status == "completed"
    assert runtime_store.get_task("task-1")["status"] == "completed"
    assert "pending_task_commit" not in json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )


def test_hard_process_exit_after_task_commit_recovers_in_new_process(
        tmp_path: Path):
    """A new OS process applies the durable intent without rerunning a model."""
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

    crashed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    crashed_payload = json.loads(crashed_goal)
    pending = crashed_payload["pending_task_commit"]
    assert set(pending) == {
        "task_id", "generation", "task_status", "checkpoint_ref", "desired_state",
    }
    assert "pending_task_commit" not in pending["desired_state"]
    assert "MODEL_SECRET_TEST_ONLY" not in crashed_goal
    pre_resume_store = SQLiteRuntimeStore(db_path)
    try:
        assert pre_resume_store.get_task("task-1")["status"] == "completed"
        snapshot = pre_resume_store.get_goal_snapshot("task-1")
        assert snapshot is not None
        assert snapshot["state"]["status"] == "completed"
    finally:
        pre_resume_store.close()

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
        "status": "completed",
        "reason": "",
        "goal_status": "completed",
        "task_status": "completed",
        "second_status": "completed",
        "second_goal_status": "completed",
        "second_task_status": "completed",
        "first_build_count": 0,
        "second_build_count": 0,
    }


def test_goal_snapshot_repairs_corrupt_json_after_task_commit_crash(
        tmp_path: Path):
    """The SQLite pair remains recoverable when the JSON projection is corrupt."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_after_task_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)
    assert crash.exitcode == 17

    (tmp_path / "goal.json").write_text("{corrupt", encoding="utf-8")
    output_queue = context.Queue()
    resumed = context.Process(
        target=_resume_after_subprocess_crash,
        args=(str(tmp_path), str(db_path), output_queue),
    )
    resumed.start()
    resumed.join(30)
    assert resumed.exitcode == 0
    evidence = output_queue.get(timeout=5)
    assert evidence["status"] == "completed"
    assert evidence["goal_status"] == "completed"
    assert evidence["task_status"] == "completed"
    repaired = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert repaired["status"] == "completed"


def test_goal_snapshot_repairs_old_json_projection_after_task_commit_crash(
        tmp_path: Path):
    """A committed SQLite snapshot wins over a stale pre-commit projection."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_after_task_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)
    assert crash.exitcode == 17

    stale = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    stale.pop("pending_task_commit", None)
    stale.update({
        "status": "running",
        "phase": "run",
        "next_action": "model_run",
        "reason": "",
        "can_resume": True,
    })
    (tmp_path / "goal.json").write_text(
        json.dumps(stale, ensure_ascii=False), encoding="utf-8")

    output_queue = context.Queue()
    resumed = context.Process(
        target=_resume_after_subprocess_crash,
        args=(str(tmp_path), str(db_path), output_queue),
    )
    resumed.start()
    resumed.join(30)
    assert resumed.exitcode == 0
    evidence = output_queue.get(timeout=5)
    assert evidence["status"] == "completed"
    assert evidence["goal_status"] == "completed"
    assert evidence["task_status"] == "completed"
    assert evidence["first_build_count"] == 0
    assert evidence["second_build_count"] == 0
    repaired = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert repaired["status"] == "completed"


def test_goal_snapshot_repairs_same_revision_divergent_json_without_rerun(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """A same-revision sidecar conflict uses the SQLite snapshot authority."""
    adapter = _Adapter([GoalDecision(True, "completed", verified=True)])
    controller = _controller(tmp_path, adapter)
    controller.load_state()
    controller._write_state()
    result = _runner(controller, runtime_store).run(resume=False)
    assert result["status"] == "completed"

    goal_path = tmp_path / "goal.json"
    projection = json.loads(goal_path.read_text(encoding="utf-8"))
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "completed", projection["checkpoint_ref"], projection
    )
    projection["status"] = "paused"
    goal_path.write_text(json.dumps(projection), encoding="utf-8")

    resumed_adapter = _Adapter([])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    resumed = _runner(resumed_controller, runtime_store).run(resume=True)

    assert resumed["status"] == "completed"
    assert resumed_adapter.build_count == 0
    repaired = json.loads(goal_path.read_text(encoding="utf-8"))
    assert repaired["status"] == "completed"


def test_newer_goal_snapshot_rejects_contract_mismatch_before_projection(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """A higher SQLite revision cannot replace the controller's Goal contract."""
    controller = _controller(tmp_path, _Adapter([]))
    controller.load_state()
    controller._write_state()
    goal_path = tmp_path / "goal.json"
    disk_before = goal_path.read_bytes()
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )
    mismatched = controller.load_state().to_dict()
    mismatched.update({
        "revision": 2,
        "status": "waiting_approval",
        "objective": "另一个未授权目标",
    })
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "waiting_approval", "", mismatched,
    )

    resumed_adapter = _Adapter([])
    resumed = _controller(tmp_path, resumed_adapter)
    with pytest.raises(ValueError, match="goal snapshot does not match controller spec"):
        _runner(resumed, runtime_store).run(resume=True)

    assert goal_path.read_bytes() == disk_before
    assert resumed_adapter.build_count == 0


def test_newer_goal_snapshot_rejects_unverified_contract_completion(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """SQLite authority cannot bypass the accepted-grade completion gate."""
    bundle = _handoff_bundle()
    first = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        _Adapter([]),
    )
    first.load_state()
    first._write_state()
    goal_path = tmp_path / "goal.json"
    disk_before = goal_path.read_bytes()
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )
    unverified = first.load_state().to_dict()
    unverified.update({
        "revision": 2,
        "status": "completed",
        "phase": "",
        "next_action": "",
    })
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "completed", "", unverified,
    )

    resumed_adapter = _Adapter([])
    resumed = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        resumed_adapter,
    )
    with pytest.raises(
            ValueError, match="goal snapshot: completed requires an accepted binary grade"):
        _runner(resumed, runtime_store).run(resume=True)

    assert goal_path.read_bytes() == disk_before
    assert resumed_adapter.build_count == 0


def test_sqlite_legacy_confirmed_handoff_without_digest_is_downgraded(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    bundle = _handoff_bundle()
    spec = GoalSpec(
        goal_id="goal-1", objective="完成目标", acceptance="有证据",
        max_beats=5, contract_bundle=bundle,
    )
    state_path = tmp_path / "goal.json"
    seed = GoalController(state_path, spec, _Adapter([]))
    legacy = seed.load_state().to_dict()
    legacy.update({
        "revision": 1,
        "status": "running",
        "phase": "takeover_confirmed",
        "next_action": "continue",
        "handoff_confirmed": True,
    })
    legacy.pop("handoff_confirmation_sha256")
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "handoff-durable", legacy,
    )

    resumed = GoalController(state_path, spec, _Adapter([]))
    _runner(resumed, runtime_store)._load_state_with_snapshot()
    state = resumed._require_state()

    assert state.revision == 1
    assert state.handoff_confirmed is False
    assert state.handoff_confirmation_sha256 == ""
    assert state.phase == "context_handoff"
    assert state.next_action == "recover"

    confirmed = resumed.confirm_handoff(
        confirmation=HandoffConfirmation.for_contract(
            bundle.context_handoff,
            bundle.intent_slice,
            bundle.engineer_envelope,
        ),
    )
    assert confirmed.handoff_confirmed is True


def test_sqlite_forged_handoff_confirmation_digest_is_rejected(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    bundle = _handoff_bundle()
    spec = GoalSpec(
        goal_id="goal-1", objective="完成目标", acceptance="有证据",
        max_beats=5, contract_bundle=bundle,
    )
    state_path = tmp_path / "goal.json"
    seed = GoalController(state_path, spec, _Adapter([]))
    forged = seed.load_state().to_dict()
    forged.update({
        "revision": 1,
        "status": "running",
        "phase": "takeover_confirmed",
        "next_action": "continue",
        "handoff_confirmed": True,
        "handoff_confirmation_sha256": "0" * 64,
    })
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "handoff-durable", forged,
    )

    resumed = GoalController(state_path, spec, _Adapter([]))
    with pytest.raises(
            ValueError,
            match="goal snapshot: handoff confirmation does not match contract"):
        _runner(resumed, runtime_store)._load_state_with_snapshot()

    assert not state_path.exists()


def test_older_snapshot_without_handoff_does_not_block_newer_disk_handoff(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """A valid older SQLite checkpoint is ignored after the sidecar advances."""
    bundle = _handoff_bundle()
    old_bundle = GoalContractBundle(
        bundle.intent_slice, bundle.engineer_envelope,
    )
    old_state = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=old_bundle,
        ),
        _Adapter([]),
    )._new_state()
    old_state.revision = 4
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "", old_state.to_dict(),
    )

    current = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        _Adapter([]),
    )
    disk_state = current._new_state()
    disk_state.revision = 4
    current._state = disk_state
    current._write_state()

    resumed_adapter = _Adapter([])
    resumed = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        resumed_adapter,
    )
    _runner(resumed, runtime_store)._load_state_with_snapshot()

    assert resumed._state is not None
    assert resumed._state.revision == 5
    assert resumed._state.handoff_id == "handoff-durable"
    assert resumed.spec.handoff_id == "handoff-durable"


def test_ignored_older_snapshot_does_not_rebind_current_handoff(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    """An ignored SQLite checkpoint cannot mutate the active contract bundle."""
    bundle = _handoff_bundle()
    old_handoff = replace(
        bundle.context_handoff, handoff_id="handoff-sqlite-old",
    )
    old_bundle = GoalContractBundle(
        bundle.intent_slice, bundle.engineer_envelope, old_handoff,
    )
    old_state = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=old_bundle,
        ),
        _Adapter([]),
    )._new_state()
    old_state.revision = 4
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued",
    )
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "", old_state.to_dict(),
    )

    current = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        _Adapter([]),
    )
    disk_state = current._new_state()
    disk_state.revision = 4
    current._state = disk_state
    current._write_state()

    resumed_adapter = _Adapter([])
    resumed = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        resumed_adapter,
    )
    _runner(resumed, runtime_store)._load_state_with_snapshot()

    assert resumed._state is not None
    assert resumed._state.handoff_id == "handoff-durable"
    assert resumed.spec.handoff_id == "handoff-durable"
    assert resumed.contract_bundle is not None
    assert resumed.contract_bundle.handoff_id == "handoff-durable"


def test_goal_snapshot_rejects_lower_revision_without_advancing_task(
        runtime_store: SQLiteRuntimeStore):
    """A stale same-generation snapshot cannot overwrite a newer commit."""
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued")
    high = {"revision": 2, "status": "running", "checkpoint_ref": "high"}
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "high", high)

    low = {"revision": 1, "status": "completed", "checkpoint_ref": "low"}
    assert not runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "completed", "low", low)

    task = runtime_store.get_task("task-1")
    assert task is not None
    assert task["status"] == "running"
    assert task["checkpoint_ref"] == "high"
    snapshot = runtime_store.get_goal_snapshot("task-1")
    assert snapshot is not None
    assert snapshot["revision"] == 2
    assert snapshot["state"] == high


def test_goal_snapshot_cas_advances_context_handoff_generation(
        runtime_store: SQLiteRuntimeStore):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued")
    first = {"revision": 1, "status": "paused"}
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "before-handoff", first)
    before = runtime_store.get_goal_snapshot("task-1")
    renewed = runtime_store.renew_task_generation("task-1")
    assert renewed["generation"] == 2
    second = {"revision": 2, "status": "running"}

    assert not runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 2, "running", "after-handoff", second,
        expected_snapshot_revision=before["revision"],
        expected_snapshot_sha256=before["state_sha256"],
        expected_task_status="running",
    )
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 2, "running", "after-handoff", second,
        expected_snapshot_revision=before["revision"],
        expected_snapshot_sha256=before["state_sha256"],
        expected_task_status="running",
        allow_context_handoff_generation_advance=True,
    )

    snapshot = runtime_store.get_goal_snapshot("task-1")
    assert snapshot is not None
    assert snapshot["generation"] == 2
    assert snapshot["revision"] == 2
    assert snapshot["state"] == second


@pytest.mark.parametrize(
    "terminal_status", ["completed", "failed", "cancelled"])
def test_goal_snapshot_cas_rejects_handoff_advance_for_terminal_task(
        runtime_store: SQLiteRuntimeStore, terminal_status: str):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {}, status="queued")
    first = {"revision": 1, "status": "paused"}
    assert runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "before-handoff", first)
    before = runtime_store.get_goal_snapshot("task-1")
    runtime_store.renew_task_generation("task-1")
    assert runtime_store.commit_task_turn(
        "task-1", 2, terminal_status, "before-handoff")
    second = {"revision": 2, "status": "running"}

    assert not runtime_store.commit_task_turn_with_goal_snapshot(
        "task-1", 2, terminal_status, "after-handoff", second,
        expected_snapshot_revision=before["revision"],
        expected_snapshot_sha256=before["state_sha256"],
        expected_task_status=terminal_status,
        allow_context_handoff_generation_advance=True,
    )

    snapshot = runtime_store.get_goal_snapshot("task-1")
    assert snapshot == before
    task = runtime_store.get_task("task-1")
    assert task is not None
    assert task["status"] == terminal_status
    assert task["checkpoint_ref"] == "before-handoff"


def test_goal_snapshot_revision_guard_holds_across_spawned_processes(
        tmp_path: Path):
    """Independent SQLite connections preserve the higher same-generation revision."""
    db_path = tmp_path / "runtime.sqlite3"
    owner = SQLiteRuntimeStore(db_path)
    owner.create_session("session-1", {})
    owner.create_task("session-1", "task-1", "request-1", {}, status="queued")
    owner.close()

    context = multiprocessing.get_context("spawn")
    output_queue = context.Queue()
    high = context.Process(
        target=_commit_goal_snapshot_process,
        args=(str(db_path), 2, "running", "high", output_queue),
    )
    high.start()
    high.join(20)
    assert high.exitcode == 0
    assert output_queue.get(timeout=5) == {"revision": 2, "ok": True}

    low = context.Process(
        target=_commit_goal_snapshot_process,
        args=(str(db_path), 1, "completed", "low", output_queue),
    )
    low.start()
    low.join(20)
    assert low.exitcode == 0
    assert output_queue.get(timeout=5) == {"revision": 1, "ok": False}

    restored = SQLiteRuntimeStore(db_path)
    try:
        task = restored.get_task("task-1")
        snapshot = restored.get_goal_snapshot("task-1")
    finally:
        restored.close()
    assert task is not None
    assert task["status"] == "running"
    assert task["checkpoint_ref"] == "high"
    assert snapshot is not None
    assert snapshot["revision"] == 2
    assert snapshot["state"]["checkpoint_ref"] == "high"


def test_goal_snapshot_revision_guard_survives_parallel_stale_writers_and_crash(
        tmp_path: Path):
    """Parallel stale writers and a pre-commit crash cannot roll back a Goal."""
    db_path = tmp_path / "runtime.sqlite3"
    owner = SQLiteRuntimeStore(db_path)
    owner.create_session("session-1", {})
    owner.create_task("session-1", "task-1", "request-1", {}, status="queued")
    assert owner.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "high", {
            "revision": 4, "status": "running", "checkpoint_ref": "high",
        })
    owner.close()

    context = multiprocessing.get_context("spawn")
    output_queue = context.Queue()
    stale = [
        context.Process(
            target=_commit_goal_snapshot_process,
            args=(str(db_path), revision, "completed", f"stale-{revision}",
                  output_queue),
        )
        for revision in (1, 2, 3)
    ]
    for process in stale:
        process.start()
    for process in stale:
        process.join(20)
        assert process.exitcode == 0
    results = [output_queue.get(timeout=5) for _ in stale]
    assert sorted(results, key=lambda item: item["revision"]) == [
        {"revision": 1, "ok": False},
        {"revision": 2, "ok": False},
        {"revision": 3, "ok": False},
    ]

    crash = context.Process(
        target=_hard_exit_before_goal_snapshot,
        args=(str(db_path),),
    )
    crash.start()
    crash.join(20)
    assert crash.exitcode == 0

    recovered = context.Process(
        target=_commit_goal_snapshot_process,
        args=(str(db_path), 5, "completed", "recovered", output_queue),
    )
    recovered.start()
    recovered.join(20)
    assert recovered.exitcode == 0
    assert output_queue.get(timeout=5) == {"revision": 5, "ok": True}

    restored = SQLiteRuntimeStore(db_path)
    try:
        task = restored.get_task("task-1")
        snapshot = restored.get_goal_snapshot("task-1")
    finally:
        restored.close()
    assert task is not None
    assert task["status"] == "completed"
    assert task["checkpoint_ref"] == "recovered"
    assert snapshot is not None
    assert snapshot["revision"] == 5
    assert snapshot["state"]["checkpoint_ref"] == "recovered"


def test_goal_snapshot_transaction_crash_rolls_back_task_update(
        tmp_path: Path):
    """A hard exit between task and snapshot writes leaves no half-commit."""
    db_path = tmp_path / "runtime.sqlite3"
    owner = SQLiteRuntimeStore(db_path)
    owner.create_session("session-1", {})
    owner.create_task("session-1", "task-1", "request-1", {}, status="queued")
    owner.close()

    context = multiprocessing.get_context("spawn")
    crash = context.Process(target=_hard_exit_after_task_update,
                            args=(str(db_path),))
    crash.start()
    crash.join(20)
    assert crash.exitcode == 23

    restored = SQLiteRuntimeStore(db_path)
    try:
        task = restored.get_task("task-1")
        snapshot = restored.get_goal_snapshot("task-1")
        assert task is not None
        assert task["status"] == "queued"
        assert task["checkpoint_ref"] == ""
        assert snapshot is None
        assert restored.commit_task_turn_with_goal_snapshot(
            "task-1", 1, "completed", "recovered", {
                "revision": 2, "status": "completed",
                "checkpoint_ref": "recovered",
            })
        final_task = restored.get_task("task-1")
        final_snapshot = restored.get_goal_snapshot("task-1")
    finally:
        restored.close()
    assert final_task is not None
    assert final_task["status"] == "completed"
    assert final_task["checkpoint_ref"] == "recovered"
    assert final_snapshot is not None
    assert final_snapshot["revision"] == 2
    assert final_snapshot["state"]["checkpoint_ref"] == "recovered"


def test_goal_snapshot_crash_interleaves_with_stale_writers_and_recovery(
        tmp_path: Path):
    """A crashed high revision does not block stale writers or recovery."""
    db_path = tmp_path / "runtime.sqlite3"
    owner = SQLiteRuntimeStore(db_path)
    owner.create_session("session-1", {})
    owner.create_task("session-1", "task-1", "request-1", {}, status="queued")
    assert owner.commit_task_turn_with_goal_snapshot(
        "task-1", 1, "running", "cp-4", {
            "revision": 4, "status": "running", "checkpoint_ref": "cp-4",
        })
    owner.close()

    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_hard_exit_after_task_update,
        args=(str(db_path), 5, "running", "crashed"),
    )
    crash.start()
    crash.join(20)
    assert crash.exitcode == 23

    after_crash = SQLiteRuntimeStore(db_path)
    try:
        task = after_crash.get_task("task-1")
        snapshot = after_crash.get_goal_snapshot("task-1")
    finally:
        after_crash.close()
    assert task is not None
    assert task["status"] == "running"
    assert task["checkpoint_ref"] == "cp-4"
    assert snapshot is not None
    assert snapshot["revision"] == 4

    output_queue = context.Queue()
    stale = [
        context.Process(
            target=_commit_goal_snapshot_process,
            args=(str(db_path), revision, "completed", f"stale-{revision}",
                  output_queue),
        )
        for revision in (1, 2, 3)
    ]
    for process in stale:
        process.start()
    for process in stale:
        process.join(20)
        assert process.exitcode == 0
    assert sorted(
        [output_queue.get(timeout=5) for _ in stale],
        key=lambda item: item["revision"],
    ) == [
        {"revision": 1, "ok": False},
        {"revision": 2, "ok": False},
        {"revision": 3, "ok": False},
    ]

    recovery = context.Process(
        target=_commit_goal_snapshot_process,
        args=(str(db_path), 6, "completed", "cp-6", output_queue),
    )
    recovery.start()
    recovery.join(20)
    assert recovery.exitcode == 0
    assert output_queue.get(timeout=5) == {"revision": 6, "ok": True}

    restored = SQLiteRuntimeStore(db_path)
    try:
        final_task = restored.get_task("task-1")
        final_snapshot = restored.get_goal_snapshot("task-1")
    finally:
        restored.close()
    assert final_task is not None
    assert final_task["status"] == "completed"
    assert final_task["checkpoint_ref"] == "cp-6"
    assert final_snapshot is not None
    assert final_snapshot["revision"] == 6
    assert final_snapshot["state"]["checkpoint_ref"] == "cp-6"


def test_hard_process_exit_before_task_commit_uses_one_safe_retry(
        tmp_path: Path):
    """An intent without a committed task is retried conditionally once."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_before_task_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)

    assert not crash.is_alive()
    assert crash.exitcode == 18
    crashed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    assert "MODEL_SECRET_TEST_ONLY" not in crashed_goal
    assert json.loads(crashed_goal)["pending_task_commit"]["task_status"] == "completed"
    pre_resume_store = SQLiteRuntimeStore(db_path)
    try:
        assert pre_resume_store.get_task("task-1")["status"] == "queued"
    finally:
        pre_resume_store.close()

    output_queue = context.Queue()
    resumed = context.Process(
        target=_resume_after_precommit_crash,
        args=(str(tmp_path), str(db_path), output_queue),
    )
    resumed.start()
    resumed.join(30)

    assert not resumed.is_alive()
    assert resumed.exitcode == 0
    assert output_queue.get(timeout=5) == {
        "status": "completed",
        "reason": "",
        "goal_status": "completed",
        "task_status": "completed",
        "retry_commit_count": 1,
        "build_count": 0,
    }


def test_hard_process_exit_before_first_running_commit_recovers_failed_task(
        tmp_path: Path):
    """A max_beats terminal intent must never recover as Goal terminal + Task running."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_before_first_running_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)

    assert not crash.is_alive()
    assert crash.exitcode == 21
    crashed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    crashed_payload = json.loads(crashed_goal)
    pending = crashed_payload["pending_task_commit"]
    assert pending["task_status"] == "running"
    assert pending["desired_state"]["status"] == "budget_exhausted"
    assert "MODEL_SECRET_TEST_ONLY" not in crashed_goal
    pre_resume_store = SQLiteRuntimeStore(db_path)
    try:
        assert pre_resume_store.get_task("task-1")["status"] == "queued"
    finally:
        pre_resume_store.close()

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
    assert evidence["status"] == "budget_exhausted"
    assert evidence["goal_status"] == "budget_exhausted"
    assert evidence["task_status"] == "failed"
    assert evidence["second_status"] == "budget_exhausted"
    assert evidence["second_goal_status"] == "budget_exhausted"
    assert evidence["second_task_status"] == "failed"
    assert evidence["first_build_count"] == 0
    assert evidence["second_build_count"] == 0
    resumed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    assert "pending_task_commit" not in json.loads(resumed_goal)
    assert "MODEL_SECRET_TEST_ONLY" not in resumed_goal


def test_pending_terminal_running_match_closes_task_before_goal_apply(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status="running", checkpoint_ref="checkpoint-1",
    )
    controller = _controller(tmp_path, _Adapter([]))
    controller.load_state()
    controller._write_state()
    runner = _runner(controller, runtime_store)
    runner._prepare_pending_task_commit(
        "task-1",
        1,
        TurnDecision(True, "running", checkpoint_ref="checkpoint-1"),
        GoalDecision(
            True, "budget_exhausted", reason="max_beats",
            checkpoint_ref="checkpoint-1",
        ),
        5,
    )

    resumed_adapter = _Adapter([])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = resumed_controller.load_state()
    assert result["status"] == "budget_exhausted"
    assert result["task_status"] == "failed"
    assert state.status == "budget_exhausted"
    assert task["status"] == "failed"
    assert state.pending_task_commit is None
    assert resumed_adapter.build_count == 0


def test_max_beats_hard_exit_before_failed_commit_recovers_budget_exhausted(
        tmp_path: Path):
    """The rewritten failure intent survives before the second task commit."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_before_max_beats_failed_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)

    assert not crash.is_alive()
    assert crash.exitcode == 19
    crashed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    crashed_payload = json.loads(crashed_goal)
    pending = crashed_payload["pending_task_commit"]
    assert crashed_payload["status"] == "budget_exhausted"
    assert pending["task_status"] == "failed"
    assert pending["desired_state"]["status"] == "budget_exhausted"
    assert "MODEL_SECRET_TEST_ONLY" not in crashed_goal
    pre_resume_store = SQLiteRuntimeStore(db_path)
    try:
        assert pre_resume_store.get_task("task-1")["status"] == "running"
    finally:
        pre_resume_store.close()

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
    assert evidence["status"] == "budget_exhausted"
    assert evidence["goal_status"] == "budget_exhausted"
    assert evidence["task_status"] == "failed"
    assert evidence["second_status"] == "budget_exhausted"
    assert evidence["second_goal_status"] == "budget_exhausted"
    assert evidence["second_task_status"] == "failed"
    assert evidence["first_build_count"] == 0
    assert evidence["second_build_count"] == 0
    resumed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    assert "pending_task_commit" not in json.loads(resumed_goal)
    assert "MODEL_SECRET_TEST_ONLY" not in resumed_goal


def test_max_beats_hard_exit_after_failed_commit_recovers_budget_exhausted(
        tmp_path: Path):
    """The failed intent also bridges the final Goal JSON write window."""
    db_path = tmp_path / "runtime.sqlite3"
    context = multiprocessing.get_context("spawn")
    crash = context.Process(
        target=_crash_after_max_beats_failed_commit,
        args=(str(tmp_path), str(db_path)),
    )
    crash.start()
    crash.join(30)

    assert not crash.is_alive()
    assert crash.exitcode == 20
    crashed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    crashed_payload = json.loads(crashed_goal)
    pending = crashed_payload["pending_task_commit"]
    assert crashed_payload["status"] == "budget_exhausted"
    assert pending["task_status"] == "failed"
    assert pending["desired_state"]["status"] == "budget_exhausted"
    assert "MODEL_SECRET_TEST_ONLY" not in crashed_goal
    pre_resume_store = SQLiteRuntimeStore(db_path)
    try:
        assert pre_resume_store.get_task("task-1")["status"] == "failed"
    finally:
        pre_resume_store.close()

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
    assert evidence["status"] == "budget_exhausted"
    assert evidence["goal_status"] == "budget_exhausted"
    assert evidence["task_status"] == "failed"
    assert evidence["second_status"] == "budget_exhausted"
    assert evidence["second_goal_status"] == "budget_exhausted"
    assert evidence["second_task_status"] == "failed"
    assert evidence["first_build_count"] == 0
    assert evidence["second_build_count"] == 0
    resumed_goal = (tmp_path / "goal.json").read_text(encoding="utf-8")
    assert "pending_task_commit" not in json.loads(resumed_goal)
    assert "MODEL_SECRET_TEST_ONLY" not in resumed_goal


def test_pending_task_commit_shape_is_strict_and_legacy_goal_remains_readable(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(tmp_path, _Adapter([]))
    controller.load_state()
    controller._write_state()
    runner = _runner(controller, runtime_store)
    runner._prepare_pending_task_commit(
        "task-1",
        1,
        TurnDecision(True, "completed", checkpoint_ref="checkpoint-1"),
        GoalDecision(True, "completed", verified=True,
                     checkpoint_ref="checkpoint-1"),
        5,
    )

    state_path = tmp_path / "goal.json"
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    pending = payload["pending_task_commit"]
    assert set(pending) == {
        "task_id", "generation", "task_status", "checkpoint_ref", "desired_state",
    }
    assert set(pending["desired_state"]) == {
        "status", "goal_id", "objective", "acceptance", "phase", "next_action",
        "beat_count", "progress_revision", "stagnation_count", "failure_count",
        "evidence_refs", "checkpoint_ref", "last_verified_at", "reason",
        "failure_classification", "revision", "intent_hash", "envelope_hash",
        "handoff_id", "context_handoff",
            "handoff_confirmed", "handoff_confirmation_sha256",
            "task_id", "task_generation", "last_grade",
    }

    legacy_pending = dict(payload)
    legacy_desired = dict(payload["pending_task_commit"]["desired_state"])
    legacy_desired.pop("failure_classification")
    legacy_pending["pending_task_commit"] = {
        **payload["pending_task_commit"],
        "desired_state": legacy_desired,
    }
    state_path.write_text(json.dumps(legacy_pending), encoding="utf-8")
    restored_pending = _controller(tmp_path, _Adapter([])).load_state().pending_task_commit
    assert restored_pending is not None
    assert restored_pending["desired_state"]["failure_classification"] == ""

    legacy = dict(payload)
    legacy.pop("pending_task_commit")
    state_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert _controller(tmp_path, _Adapter([])).load_state().pending_task_commit is None

    payload["pending_task_commit"]["runtime"] = "MODEL_SECRET_TEST_ONLY"
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="pending_task_commit fields"):
        _controller(tmp_path, _Adapter([])).load_state()


def test_pending_task_start_is_written_before_runtime_and_cleared_after_success(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    adapter = _IntentObservingAdapter(
        tmp_path / "goal.json",
        [GoalDecision(True, "completed", verified=True)],
    )
    controller = _controller(tmp_path, adapter)

    result = _runner(controller, runtime_store).run(resume=False)

    assert result["status"] == "completed"
    assert adapter.runtime.pending_task_start_at_run == {
        "task_id": "task-1",
        "generation": 1,
        "checkpoint_ref": "",
        "reason": "runtime_start_intent",
    }
    payload = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert "pending_task_start" not in payload


def test_pending_task_start_resume_fails_closed_without_building_runtime(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(tmp_path, _CrashBeforeRunAdapter([]))
    with pytest.raises(KeyboardInterrupt):
        _runner(controller, runtime_store).run(resume=False)

    resumed_adapter = _Adapter([])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "pending_task_start_requires_reconciliation"
    assert resumed_adapter.build_count == 0
    assert runtime_store.get_task("task-1")["status"] == "needs_reconciliation"
    payload = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))
    assert payload["pending_task_start"] == {
        "task_id": "task-1",
        "generation": 1,
        "checkpoint_ref": "",
        "reason": "runtime_start_intent",
    }
    assert result["reconciliation_evidence"]["pending_task_start"] == (
        payload["pending_task_start"]
    )


def test_pending_task_start_shape_is_strict_and_legacy_goal_remains_readable(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    controller = _controller(tmp_path, _Adapter([]))
    controller.load_state()
    controller._write_state()
    runner = _runner(controller, runtime_store)
    runner._prepare_pending_task_start(
        "task-1", 1, "checkpoint-1", "runtime_start_intent",
    )

    state_path = tmp_path / "goal.json"
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert set(payload["pending_task_start"]) == {
        "task_id", "generation", "checkpoint_ref", "reason",
    }

    legacy = dict(payload)
    legacy.pop("pending_task_start")
    state_path.write_text(json.dumps(legacy), encoding="utf-8")
    assert _controller(tmp_path, _Adapter([])).load_state().pending_task_start is None

    payload["pending_task_start"] = {
        "task_id": "task-1",
        "generation": 1,
        "checkpoint_ref": "checkpoint-1",
        "reason": "runtime_start_intent",
        "runtime": "MODEL_SECRET_TEST_ONLY",
    }
    state_path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="pending_task_start fields"):
        _controller(tmp_path, _Adapter([])).load_state()


@pytest.mark.parametrize("task_status", ("running", "failed"))
def test_rejected_binary_grade_pending_recovery_preserves_full_desired_state(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, task_status: str):
    bundle = _handoff_bundle()
    grade = BinaryGrade.from_envelope(
        bundle.engineer_envelope,
        (BinaryScore("exists", 0, ("tool_success",)),),
        "automated_check",
    )

    class _ContractAdapter(_Adapter):
        def build_runtime(self, *, cancel_event=None, goal_context=None,
                          engineer_context=None, resume_plan=None,
                          request_budget=None):
            return super().build_runtime(
                cancel_event=cancel_event,
                goal_context=goal_context,
                resume_plan=resume_plan,
            )

    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status=task_status, checkpoint_ref="checkpoint-1",
    )
    controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        _ContractAdapter([]),
    )
    controller.load_state()
    controller._write_state()
    runner = _runner(controller, runtime_store)
    controller._require_state().failure_classification = "TRANSPORT_ERROR"
    runner._prepare_pending_task_commit(
        "task-1",
        1,
        TurnDecision(False, task_status, checkpoint_ref="checkpoint-1"),
        GoalDecision(False, task_status, binary_grade=grade),
        5,
    )

    pending = json.loads((tmp_path / "goal.json").read_text(encoding="utf-8"))[
        "pending_task_commit"
    ]
    assert pending["task_status"] == task_status
    assert pending["desired_state"]["status"] == "needs_reconciliation"
    assert pending["desired_state"]["reason"] == "binary_grade_rejected"
    assert pending["desired_state"]["failure_classification"] == ""
    assert pending["desired_state"]["last_grade"]["status"] == "rejected"
    assert pending["desired_state"]["evidence_refs"] == ["tool_success"]

    resumed_adapter = _ContractAdapter([])
    resumed_controller = GoalController(
        tmp_path / "goal.json",
        GoalSpec(
            goal_id="goal-1", objective="完成目标", acceptance="有证据",
            max_beats=5, contract_bundle=bundle,
        ),
        resumed_adapter,
    )
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    state = resumed_controller.load_state()
    task = runtime_store.get_task("task-1")
    assert result["status"] == "needs_reconciliation"
    assert result["reason"] == "binary_grade_rejected"
    assert result["task_status"] == task_status
    assert state.status == "needs_reconciliation"
    assert state.reason == "binary_grade_rejected"
    assert state.last_grade is not None
    assert state.last_grade.status == "rejected"
    assert state.last_grade.evidence_refs == ("tool_success",)
    assert state.evidence_refs == ("tool_success",)
    assert task["status"] == task_status
    assert state.pending_task_commit is None
    assert resumed_adapter.build_count == 0
    assert "pending_task_commit" not in json.loads(
        (tmp_path / "goal.json").read_text(encoding="utf-8")
    )


def test_pending_task_commit_rejects_unsupported_status_pair(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore):
    runtime_store.create_task(
        "session-1", "task-1", "request-1", {"max_beats": 5},
        status="queued",
    )
    controller = _controller(tmp_path, _Adapter([]))
    controller.load_state()
    controller._write_state()
    runner = _runner(controller, runtime_store)
    runner._prepare_pending_task_commit(
        "task-1",
        1,
        TurnDecision(True, "running", checkpoint_ref="checkpoint-1"),
        GoalDecision(
            True, "completed", verified=True, checkpoint_ref="checkpoint-1",
        ),
        5,
    )

    resumed_adapter = _Adapter([])
    resumed_controller = _controller(tmp_path, resumed_adapter)
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    task = runtime_store.get_task("task-1")
    state = resumed_controller.load_state()
    assert result["status"] == "needs_reconciliation"
    assert result["task_status"] == "needs_reconciliation"
    assert state.status == "needs_reconciliation"
    assert state.reason == "pending_task_commit_status_pair_unsupported"
    assert task["status"] == "queued"
    assert resumed_adapter.build_count == 0
    assert result["reconciliation_evidence"]["reason"] == (
        "pending_task_commit_status_pair_unsupported"
    )


def test_pending_reconciliation_evidence_excludes_runtime_text(
        tmp_path: Path, runtime_store: SQLiteRuntimeStore, monkeypatch):
    adapter = _Adapter(
        [GoalDecision(True, "completed", verified=True)],
        runtime_value="MODEL_SECRET_TEST_ONLY",
    )
    controller = _controller(tmp_path, adapter)
    monkeypatch.setattr(
        runtime_store,
        "commit_task_turn",
        lambda *_args, **_kwargs: False,
    )

    first = _runner(controller, runtime_store).run(resume=False)
    assert first["status"] == "needs_reconciliation"
    resumed_controller = _controller(tmp_path, _Adapter([]))
    result = _runner(resumed_controller, runtime_store).run(resume=True)

    assert result["status"] == "needs_reconciliation"
    assert "MODEL_SECRET_TEST_ONLY" not in json.dumps(
        result["reconciliation_evidence"], ensure_ascii=False
    )
    goal_json = (tmp_path / "goal.json").read_text(encoding="utf-8")
    assert "MODEL_SECRET_TEST_ONLY" not in goal_json
