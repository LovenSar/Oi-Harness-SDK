from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call

from agent_runtime.contracts import ModelResponse, RunStatus, RunResult, ToolCall, ToolResult
from agent_runtime.policy import CapabilityPolicy, PolicyRequest
from agent_runtime.storage import SQLiteRuntimeStore
from agent_runtime.task_driver import TaskAdapter, TaskDriver, TurnDecision
from adapters.ctf.tools import CTF_TOOL_SPECS
from oi_core.contracts import ProtocolError


class FakeRuntime:
    def __init__(self, result):
        self.result = result
        self.ran = False

    def run(self):
        self.ran = True
        return self.result


def _result(status=RunStatus.COMPLETED):
    return RunResult(status=status, messages=[], turns=1, tool_calls=(),
                     tool_results=())


class FakeAdapter(TaskAdapter):
    def __init__(self, decisions, *, session_id="s1", task_id="task-1",
                 request_id="request-1"):
        self.session_id = session_id
        self.task_id = task_id
        self.request_id = request_id
        self.decisions = list(decisions)
        self.runtimes = []
        self.cancelled = False
        self.stale = False

    def task_budget(self):
        return {"max_turns": 3}

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None):
        runtime = FakeRuntime(_result())
        self.runtimes.append(runtime)
        return runtime

    def handle_result(self, result):
        return self.decisions.pop(0)

    def on_cancelled(self):
        self.cancelled = True

    def on_stale_generation(self):
        self.stale = True


class ConcurrentRecoveryAdapter(FakeAdapter):
    """A peer re-dispatches the task while this worker is finishing its unit."""

    def __init__(self, store, decisions, **kwargs):
        super().__init__(decisions, **kwargs)
        self.store = store

    def handle_result(self, result):
        self.store.renew_task_generation(self.task_id)
        return super().handle_result(result)


class SkipAdapter(FakeAdapter):
    """Domain-only turns return no runtime before the real work unit runs."""

    def __init__(self, skip_decisions, final_decision, **kwargs):
        super().__init__([final_decision], **kwargs)
        self.skip_decisions = list(skip_decisions)
        self.skip_count = 0

    def build_runtime(self, *, cancel_event=None):
        if self.skip_decisions:
            self.skip_count += 1
            return None
        return super().build_runtime(cancel_event=cancel_event)

    def handle_skip(self):
        return self.skip_decisions.pop(0)


class ResumePlanAdapter(FakeAdapter):
    """声明 resume_plan 形参的适配器，记录 driver 传入的结构化续跑计划。"""

    def __init__(self, decisions, **kwargs):
        super().__init__(decisions, **kwargs)
        self.received_plans = []

    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        self.received_plans.append(resume_plan)
        runtime = FakeRuntime(_result())
        self.runtimes.append(runtime)
        return runtime


class TaskDriverContractTests(unittest.TestCase):
    def test_missing_lookup_identifier_is_rejected_before_store_access(self):
        for name in ("session_id", "request_id"):
            with self.subTest(name=name):
                store = Mock(spec=SQLiteRuntimeStore)
                store.task_by_request.return_value = None
                adapter = FakeAdapter([])
                delattr(adapter, name)

                with self.assertRaisesRegex(ProtocolError, name):
                    TaskDriver(store, adapter).run()

                self.assertEqual(store.mock_calls, [])
                self.assertEqual(adapter.runtimes, [])

    def test_missing_new_task_id_is_rejected_before_creation(self):
        store = Mock(spec=SQLiteRuntimeStore)
        store.task_by_request.return_value = None
        adapter = FakeAdapter([])
        del adapter.task_id

        with self.assertRaisesRegex(ProtocolError, "task_id"):
            TaskDriver(store, adapter).run()

        self.assertEqual(store.mock_calls, [call.task_by_request("s1", "request-1")])
        self.assertEqual(adapter.runtimes, [])

    def test_invalid_decisions_are_rejected_before_turn_writes(self):
        adapters = {
            "handle_result": FakeAdapter([None]),
            "handle_skip": SkipAdapter([None], TurnDecision(True, "completed")),
        }
        for handler, adapter in adapters.items():
            with self.subTest(handler=handler):
                store = Mock(spec=SQLiteRuntimeStore)
                store.task_by_request.return_value = {
                    "task_id": "task-1", "generation": 1, "status": "running",
                    "checkpoint_ref": "",
                }

                with self.assertRaisesRegex(ProtocolError, f"{handler}.*TurnDecision"):
                    TaskDriver(store, adapter).run()

                store.save_checkpoint.assert_not_called()
                store.commit_task_turn.assert_not_called()


class TaskDriverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self.temp.name) / "runtime.sqlite3"
        self.store = SQLiteRuntimeStore(self.path)
        self.store.create_session("s1", {})

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_single_work_unit_creates_task_and_stops(self):
        adapter = FakeAdapter([TurnDecision(True, "completed", "done")])
        outcome = TaskDriver(self.store, adapter).run()

        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["reason"], "done")
        self.assertEqual(len(adapter.runtimes), 1)
        self.assertTrue(adapter.runtimes[0].ran)
        saved = self.store.task_by_request("s1", "request-1")
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["generation"], 1)
        self.assertEqual(saved["checkpoint_ref"], "1")
        snapshot = self.store.load_latest_checkpoint("s1")
        self.assertEqual(snapshot["state"]["schema_version"], 1)
        self.assertIn("message_position", snapshot["state"])
        self.assertIn("pending_approvals", snapshot["state"])

    def test_loop_continues_until_adapter_requests_stop(self):
        decisions = [
            TurnDecision(False, "running"),
            TurnDecision(False, "running"),
            TurnDecision(True, "completed", "done"),
        ]
        adapter = FakeAdapter(decisions)
        outcome = TaskDriver(self.store, adapter).run()

        self.assertEqual(len(adapter.runtimes), 3)
        self.assertEqual(outcome["status"], "completed")

    def test_skip_turn_runs_no_runtime_and_continues(self):
        adapter = SkipAdapter(
            [TurnDecision(False, "running")],
            TurnDecision(True, "completed", "done"))
        outcome = TaskDriver(self.store, adapter).run()

        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(adapter.skip_count, 1)
        self.assertEqual(len(adapter.runtimes), 1)
        self.assertTrue(adapter.runtimes[0].ran)
        self.assertEqual(
            self.store.task_by_request("s1", "request-1")["status"], "completed")

    def test_skip_turn_can_stop_without_running_any_runtime(self):
        adapter = SkipAdapter(
            [TurnDecision(True, "waiting_approval", "waiting_approval")],
            TurnDecision(True, "completed", "done"))
        outcome = TaskDriver(self.store, adapter).run()

        self.assertEqual(outcome["status"], "waiting_approval")
        self.assertEqual(adapter.runtimes, [])
        self.assertEqual(
            self.store.task_by_request("s1", "request-1")["status"],
            "waiting_approval")

    def test_external_cancel_commits_cancelled_without_running(self):
        import threading

        cancel = threading.Event()
        cancel.set()
        adapter = FakeAdapter([TurnDecision(True, "completed")])
        outcome = TaskDriver(self.store, adapter, cancel_event=cancel).run()

        self.assertEqual(outcome["status"], "cancelled")
        self.assertEqual(adapter.runtimes, [])
        self.assertTrue(adapter.cancelled)
        self.assertEqual(self.store.get_task("task-1")["status"], "cancelled")

    def test_resume_advances_the_generation(self):
        first = FakeAdapter([TurnDecision(True, "waiting_approval")])
        TaskDriver(self.store, first).run()
        self.assertEqual(self.store.get_task("task-1")["generation"], 1)

        resumed = FakeAdapter([TurnDecision(True, "completed", "done")])
        outcome = TaskDriver(self.store, resumed).run(resume=True)

        self.assertEqual(outcome["generation"], 2)
        self.assertEqual(self.store.get_task("task-1")["generation"], 2)

    def test_resume_uses_saved_task_id_without_an_adapter_creation_id(self):
        self.store.create_task("s1", "stored-task", "request-1", {}, status="running")
        adapter = FakeAdapter([TurnDecision(True, "completed")])
        del adapter.task_id

        outcome = TaskDriver(self.store, adapter).run(resume=True)

        self.assertEqual(outcome["task_id"], "stored-task")
        self.assertEqual(outcome["generation"], 2)
        self.assertEqual(self.store.get_task("stored-task")["status"], "completed")

    def test_stale_generation_worker_stops_and_does_not_claim_result(self):
        # The durable task already exists at generation 1.
        self.store.create_task("s1", "task-1", "request-1", {"max_turns": 3},
                               status="running")

        # The driver reads generation 1, then a peer advances it to 2 during
        # the work unit, so the worker's generation-1 commit is rejected.
        adapter = ConcurrentRecoveryAdapter(
            self.store, [TurnDecision(True, "completed", "done")])
        outcome = TaskDriver(self.store, adapter).run()

        self.assertEqual(outcome["status"], "needs_reconciliation")
        self.assertEqual(outcome["reason"], "stale_generation")
        self.assertTrue(adapter.stale)
        # The durable state was not overwritten and is now on generation 2.
        saved = self.store.get_task("task-1")
        self.assertEqual(saved["status"], "running")
        self.assertEqual(saved["generation"], 2)

    def test_save_checkpoint_legacy_state_positional_with_run_id(self):
        """M1：旧三参 ``save(sid, state, run_id=rid)`` 兼容识别，不再报参数冲突。"""
        self.store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
        state = {"schema_version": 1, "unfinished_calls": [], "pending_approvals": [],
                 "subtask_refs": [], "budget": {}}
        version = self.store.save_checkpoint("s1", state, run_id="r1")
        self.assertEqual(version, 1)
        latest = self.store.load_latest_checkpoint("s1")
        self.assertEqual(latest["run_id"], "r1")

    def test_waiting_approval_is_persisted_as_a_queryable_task_state(self):
        adapter = FakeAdapter(
            [TurnDecision(True, "waiting_approval", "waiting_approval")])
        TaskDriver(self.store, adapter).run()
        self.assertEqual(
            self.store.task_by_request("s1", "request-1")["status"],
            "waiting_approval")

    def test_resume_carries_checkpoint_turn_budget_position_into_runtime(self):
        """E2：跑到 N 轮后崩溃重开，续跑从 checkpoint 带出 turn/预算/position，不是回到对账态。"""
        first = FakeAdapter([
            TurnDecision(False, "running"),
            TurnDecision(False, "running"),
            TurnDecision(True, "running", "interrupted"),
        ])
        TaskDriver(self.store, first).run()
        # 模拟崩溃前最后一次快照：带轮次与预算计数。
        self.store.save_checkpoint("s1", None, {
            "turn": 3,
            "budget": {"max_attempts": 10, "attempts_used": 2,
                       "max_tokens": 500, "tokens_used": 40},
            "unfinished_calls": [], "pending_approvals": [], "subtask_refs": [],
        })
        # 重开进程：换一个 store 连接证明快照在库里，不靠内存残留。
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)

        resumed = ResumePlanAdapter([TurnDecision(True, "completed", "done")])
        outcome = TaskDriver(self.store, resumed).run(resume=True)

        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(len(resumed.runtimes), 1)
        plan = resumed.received_plans[0]
        self.assertIsNotNone(plan)
        self.assertEqual(plan["status"], "resumable")
        self.assertEqual(plan["turn"], 3)
        self.assertLessEqual(plan["position"], plan["message_count"])
        self.assertEqual(plan["budget"].attempts_used, 2)
        self.assertEqual(plan["budget"].tokens_used, 40)
        self.assertEqual(plan["budget"].tokens_reserved, 0)

    def test_resume_with_unknown_call_stops_reconciliation_without_runtime(self):
        """E2：调用账存在未决调用 → 停 needs_reconciliation，不装配 runtime 续跑。"""
        self.store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
        call = ToolCall("c2", "read_file", {"path": "x"})
        self.store.commit_model_response(
            "s1", "r1", "t1",
            ModelResponse(text="go", tool_calls=(call,), history_items=()))
        self.store.start_tool_calls("r1", [call])
        self.store.save_checkpoint("s1", "r1", {
            "turn": 2, "budget": {}, "unfinished_calls": [],
            "pending_approvals": [], "subtask_refs": [],
        })
        self.store.create_task("s1", "task-1", "request-1", {"max_turns": 3},
                               status="running")

        adapter = ResumePlanAdapter([TurnDecision(True, "completed", "done")])
        outcome = TaskDriver(self.store, adapter).run(resume=True)

        self.assertEqual(outcome["status"], "needs_reconciliation")
        self.assertEqual(adapter.runtimes, [])
        self.assertEqual(outcome["resume_plan"]["status"], "needs_reconciliation")

    def test_resume_with_pending_approval_stops_waiting_approval(self):
        """E2：审批账存在 pending 请求 → 停 waiting_approval，不装配 runtime。"""
        self.store.begin_run("s1", "r1", [{"role": "user", "content": "hi"}])
        call = ToolCall("c1", "submit_flag", {"flag": "FLAG{candidate}"})
        self.store.commit_model_response(
            "s1", "r1", "t1",
            ModelResponse(tool_calls=(call,),
                          history_items=({"role": "assistant",
                                           "tool_call_id": "c1"},)))
        self.store.start_tool_calls("r1", [call])
        policy = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                  workspace="C:/work", version="policy-7")
        decision = policy.authorize(PolicyRequest(
            "s1", "r1", "C:/work", call, CTF_TOOL_SPECS[call.name]))
        self.store.record_approval_request("s1", "r1", call, decision)
        approval_result = ToolResult(
            "c1", "submit_flag", "Approval required; tool was not executed",
            "approval_required", "explicit approval required")
        self.store.finish_tool_call("r1", approval_result)
        self.store.commit_tool_results(
            "s1", "r1", [approval_result],
            [{"role": "tool", "tool_call_id": "c1",
              "content": approval_result.output}])
        self.store.finish_run("s1", "r1", "waiting_approval", {"turns": 1})
        self.store.save_checkpoint("s1", "r1", {
            "turn": 1, "budget": {}, "unfinished_calls": [],
            "pending_approvals": ["c1"], "subtask_refs": [],
        })
        self.store.create_task("s1", "task-1", "request-1", {"max_turns": 3},
                               status="running")

        adapter = ResumePlanAdapter([TurnDecision(True, "completed", "done")])
        outcome = TaskDriver(self.store, adapter).run(resume=True)

        self.assertEqual(outcome["status"], "waiting_approval")
        self.assertEqual(adapter.runtimes, [])
        self.assertEqual(outcome["resume_plan"]["status"], "waiting_approval")


class ProtocolConvergenceTests(unittest.TestCase):
    """V-02：DomainAdapter 并入 TaskAdapter，公开面只保留一套协议。"""

    def test_public_face_exports_task_adapter(self):
        import oi_core
        from oi_core import TaskAdapter, TaskDriver, TurnDecision
        self.assertIs(oi_core.TaskAdapter, TaskAdapter)
        self.assertTrue(issubclass(FakeAdapter, TaskAdapter))
        self.assertIsNotNone(TaskDriver)
        self.assertIsNotNone(TurnDecision)

    def test_domain_adapter_protocol_is_gone(self):
        import oi_core
        import oi_core.contracts as contracts
        self.assertFalse(hasattr(oi_core, "DomainAdapter"))
        self.assertFalse(hasattr(contracts, "DomainAdapter"))

    def test_task_adapter_declares_driver_members(self):
        members = ("task_budget", "task_deadline", "build_runtime",
                   "handle_result", "handle_skip", "on_cancelled",
                   "on_stale_generation", "subtask_refs")
        for member in members:
            self.assertTrue(hasattr(TaskAdapter, member), member)


class DeadlineSemanticsTests(unittest.TestCase):
    """R-02：契约层声明 deadline 为协作式取消，不改变实现语义。"""

    def test_contract_declares_cooperative_deadline(self):
        from oi_core import contracts
        self.assertIs(contracts.deadline_is_cooperative, True)
        self.assertIs(contracts.deadline_hard, False)

    def test_adapter_reads_same_declaration(self):
        self.assertIs(TaskAdapter.deadline_is_cooperative, True)
        self.assertIs(TaskAdapter.deadline_hard, False)

    def test_subclass_inherits_declaration(self):
        self.assertIs(FakeAdapter.deadline_is_cooperative, True)
        self.assertIs(FakeAdapter.deadline_hard, False)


if __name__ == "__main__":
    unittest.main()
