from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.contracts import RunStatus, RunResult
from agent_runtime.storage import SQLiteRuntimeStore
from agent_runtime.task_driver import TaskAdapter, TaskDriver, TurnDecision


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


if __name__ == "__main__":
    unittest.main()
