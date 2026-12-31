"""Same-process sub-agent dispatch and parent budget charge-back."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
sys.path.insert(0, str(Path(__file__).parent))
import local_chat
from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunResult, RunStatus
from oi_core.errors import ModelResponseErrorKind
from oi_core.storage import SQLiteRuntimeStore
from oi_core.tasks.kernel import partition_completions
from oi_core.tasks import (ChildRuntime, SubagentDispatcher,
                                 SubagentRequest, SubtaskKernel)
from local_chat_fakes import FakeAgent


CHILD_TASK = "look at the readme and report"


class SubagentAgent(FakeAgent):
    """A parent that dispatches one child, and a child that answers."""

    def process_worker_descriptor(self):
        return {
            "factory": "subagent_process_fixture:build_local_agent",
            "config": {"response": "child found the readme"},
            "private_config": None,
        }

    def llm(self, messages):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        child = any(message.get("role") == "user"
                    and message.get("content") == CHILD_TASK
                    for message in messages)
        if child:
            self.last_reasoning = "child reasoning"
            return "child found the readme", None
        if any("Tool results:" in str(message.get("content", ""))
               for message in messages):
            self.last_reasoning = "parent reasoning"
            return "the child reported the readme", None
        self.last_reasoning = "parent reasoning"
        return json.dumps({"tool": "subagent", "task": CHILD_TASK}), None

    def parse_tool_calls(self, reply):
        if str(reply).startswith("{"):
            try:
                call = json.loads(reply)
            except json.JSONDecodeError:
                call = {}
            return [call] if call.get("tool") else []
        return []


class ParentBudgetChargeBackTests(unittest.TestCase):
    def test_child_usage_charges_back_to_the_parent_budget(self):
        parent = RequestAttemptBudget(10, 180)
        kernel = SubtaskKernel(parent, parent_id="parent")
        child = kernel.derive_budget(requested_tokens=180)
        kernel.create_child("child", child, depth=1)
        self.assertEqual(parent.tokens_used, 0)

        child.begin_request()
        child.reserve_attempt(60)
        child.settle_request(60, 0)

        self.assertEqual(child.tokens_used, 60)
        self.assertEqual(parent.tokens_used, 60)
        # The child still owns the unused 120-token ceiling until its receipt
        # closes the reservation, so the parent cannot spend it concurrently.
        self.assertEqual(parent.tokens_remaining, 0)
        kernel.record_success("child", usage={"attempts": 1, "tokens": 60})
        self.assertEqual(parent.tokens_remaining, 120)

    def test_parent_and_children_share_attempt_and_token_admission(self):
        parent = RequestAttemptBudget(3, 100)
        kernel = SubtaskKernel(parent, parent_id="parent")
        child = kernel.reserve_child(
            "child", requested_attempts=2, requested_tokens=70)
        self.assertEqual(parent.attempts_remaining, 1)
        self.assertEqual(parent.tokens_remaining, 30)

        parent.begin_request()
        self.assertTrue(parent.reserve_attempt(30))
        child.budget.begin_request()
        self.assertTrue(child.budget.reserve_attempt(70))
        self.assertFalse(parent.reserve_attempt(0))
        child.budget.settle_request(70, 0)
        parent.settle_request(30, 0)

        self.assertEqual(parent.attempts_used, 2)
        self.assertEqual(parent.tokens_used, 100)
        self.assertEqual(parent.attempts_remaining, 0)
        self.assertEqual(parent.tokens_remaining, 0)

        kernel.record_success("child", usage={"attempts": 1, "tokens": 70})
        self.assertEqual(parent.attempts_remaining, 1)
        self.assertEqual(parent.tokens_remaining, 0)
        parent.begin_request()
        self.assertFalse(parent.reserve_attempt(0))
        self.assertEqual(parent.attempts_used, 2)

    def test_unknown_child_usage_consumes_the_remaining_reservation(self):
        parent = RequestAttemptBudget(4, 100)
        kernel = SubtaskKernel(parent, parent_id="parent")
        child = kernel.reserve_child(
            "child", requested_attempts=3, requested_tokens=60)
        child.budget.begin_request()
        self.assertTrue(child.budget.reserve_attempt(20))
        child.budget.settle_request(20, 0)

        kernel.record_killed("child", "worker died before a receipt")

        self.assertEqual(parent.attempts_used, 3)
        self.assertEqual(parent.tokens_used, 60)
        self.assertEqual(parent.attempts_remaining, 1)
        self.assertEqual(parent.tokens_remaining, 40)

    def test_nested_quota_is_persisted_before_child_provider_calls(self):
        admissions = []
        parent = RequestAttemptBudget(
            4, 100,
            on_reserve=lambda attempts, used, reserved:
            admissions.append((attempts, used, reserved)) or True)
        kernel = SubtaskKernel(parent, parent_id="parent")
        child = kernel.reserve_child(
            "child", requested_attempts=2, requested_tokens=70)

        self.assertEqual(admissions, [(0, 0, 70)])
        child.budget.begin_request()
        self.assertTrue(child.budget.reserve_attempt(25))
        self.assertEqual(admissions[-1], (1, 0, 70))
        child.budget.settle_request(20, 0)
        self.assertEqual(admissions[-1], (1, 20, 50))

        kernel.record_success("child", usage={"attempts": 1, "tokens": 20})
        self.assertEqual(admissions[-1], (1, 20, 0))

    def test_nested_reservation_persistence_veto_rolls_back_quota(self):
        parent = RequestAttemptBudget(4, 100, on_reserve=lambda *_: False)
        kernel = SubtaskKernel(parent, parent_id="parent")

        with self.assertRaisesRegex(RuntimeError, "could not be persisted"):
            kernel.reserve_child(
                "child", requested_attempts=2, requested_tokens=70)

        self.assertEqual(parent.attempts_remaining, 4)
        self.assertEqual(parent.tokens_reserved, 0)

    def test_child_attempt_persistence_veto_rolls_back_admission(self):
        calls = 0

        def persist(*_args):
            nonlocal calls
            calls += 1
            return calls == 1

        parent = RequestAttemptBudget(4, 100, on_reserve=persist)
        kernel = SubtaskKernel(parent, parent_id="parent")
        child = kernel.reserve_child(
            "child", requested_attempts=2, requested_tokens=70)
        child.budget.begin_request()

        self.assertFalse(child.budget.reserve_attempt(10))
        self.assertEqual(child.budget.attempts_used, 0)
        self.assertEqual(parent.attempts_used, 0)
        self.assertEqual(parent.attempts_remaining, 2)
        self.assertEqual(parent.tokens_reserved, 70)
        kernel.record_failure("child", "provider was not started",
                              usage={"attempts": 0, "tokens": 0})
        self.assertEqual(parent.attempts_remaining, 4)
        self.assertEqual(parent.tokens_reserved, 0)

    def test_settlement_persistence_failure_revokes_parent_admission(self):
        calls = 0

        def persist(*_args):
            nonlocal calls
            calls += 1
            return calls < 3

        parent = RequestAttemptBudget(4, 100, on_reserve=persist)
        kernel = SubtaskKernel(parent, parent_id="parent")
        child = kernel.reserve_child(
            "child", requested_attempts=2, requested_tokens=70)
        child.budget.begin_request()
        self.assertTrue(child.budget.reserve_attempt(25))
        child.budget.settle_request(20, 0)

        self.assertEqual(parent.revoked_reason, "persistence")
        parent.begin_request()
        self.assertFalse(parent.reserve_attempt(0))

    def test_actual_token_overrun_blocks_sibling_child_admission(self):
        parent = RequestAttemptBudget(4, 100)
        kernel = SubtaskKernel(parent, parent_id="parent")
        first = kernel.reserve_child(
            "first", requested_attempts=2, requested_tokens=50)
        second = kernel.reserve_child(
            "second", requested_attempts=2, requested_tokens=50)
        first.budget.begin_request()
        self.assertTrue(first.budget.reserve_attempt(50))
        first.budget.settle_request(75, 0)

        record = kernel.record_success(
            "first", summary="model returned", usage={"attempts": 1, "tokens": 75})

        self.assertEqual(record.status, "failed")
        self.assertEqual(parent.tokens_used, 75)
        second.budget.begin_request()
        self.assertFalse(second.budget.reserve_attempt(1))

    def test_actual_attempt_overrun_blocks_sibling_child_admission(self):
        parent = RequestAttemptBudget(2, 100)
        kernel = SubtaskKernel(parent, parent_id="parent")
        first = kernel.reserve_child(
            "first", requested_attempts=1, requested_tokens=50)
        second = kernel.reserve_child(
            "second", requested_attempts=1, requested_tokens=50)
        first.budget.begin_request()
        self.assertTrue(first.budget.reserve_attempt(1))
        first.budget.settle_request(1, 0)

        record = kernel.record_success(
            "first", summary="model returned", usage={"attempts": 2, "tokens": 1})

        self.assertEqual(record.status, "failed")
        self.assertEqual(parent.attempts_used, 2)
        second.budget.begin_request()
        self.assertFalse(second.budget.reserve_attempt(1))

    def test_a_running_child_keeps_its_ceiling_from_the_parent(self):
        parent = RequestAttemptBudget(10, 180)
        kernel = SubtaskKernel(parent, parent_id="parent")
        first = kernel.derive_budget(requested_tokens=180)
        kernel.create_child("first", first, depth=1)

        first.begin_request()
        first.reserve_attempt(100)
        second = kernel.derive_budget(requested_tokens=180)

        # The running child may still spend the whole ceiling it was given,
        # so the parent cannot hand the same remainder to a second child.
        self.assertEqual(second.max_tokens, 0)


class SubagentDispatcherTests(unittest.TestCase):
    def test_the_dispatcher_returns_a_receipt_and_citable_refs(self):
        parent = RequestAttemptBudget(10, 180)

        class FakeChild:
            def run(self):
                return RunResult(RunStatus.COMPLETED,
                                 [{"role": "assistant", "content": "found it"}],
                                 1, (), (), run_id="child-run")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=FakeChild(), session_id="child-session")

        dispatcher = SubagentDispatcher(parent, build_child=build_child,
                                       parent_session_id="parent-session")
        receipt = dispatcher.dispatch(
            SubagentRequest(task="look around", label="scout"))

        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.summary, "found it")
        self.assertEqual(receipt.session_id, "child-session")
        self.assertEqual(receipt.run_id, "child-run")
        self.assertEqual(dispatcher.refs, ("subtask:scout:completed",))

    def test_a_failed_child_is_recorded_as_a_failure(self):
        parent = RequestAttemptBudget(10, 180)

        class FailedChild:
            def run(self):
                return RunResult(RunStatus.MODEL_ERROR, [], 0, (), (),
                                 run_id="child-run")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=FailedChild(), session_id="child-session")

        dispatcher = SubagentDispatcher(parent, build_child=build_child)
        receipt = dispatcher.dispatch(SubagentRequest(task="look around"))

        self.assertEqual(receipt.status, "model_error")
        self.assertEqual(dispatcher.refs[0].split(":")[-1], "failed")

    def test_blocked_and_reconciliation_outcomes_are_not_retryable_failures(self):
        for status, expected in (
                (RunStatus.WAITING_APPROVAL, "blocked"),
                (RunStatus.NEEDS_RECONCILIATION, "needs_reconciliation")):
            with self.subTest(status=status.value):
                parent = RequestAttemptBudget(5, 100)

                class TerminalChild:
                    def run(self):
                        return RunResult(status, [], 1, (), (), run_id="child-run")

                dispatcher = SubagentDispatcher(
                    parent,
                    build_child=lambda _budget, _child_id, _request:
                    ChildRuntime(TerminalChild(), "child-session"))
                receipt = dispatcher.dispatch(SubagentRequest(task="inspect"))
                completed, retry = partition_completions([receipt.record])

                self.assertEqual(receipt.status, status.value)
                self.assertEqual(receipt.payload["status"], expected)
                self.assertEqual(receipt.record.status, expected)
                self.assertEqual(dispatcher.refs[0].split(":")[-1], expected)
                self.assertEqual(completed, [])
                self.assertEqual(retry, [])

    def test_blocked_receipt_preserves_model_response_classification(self):
        for kind in (
                ModelResponseErrorKind.MODEL_REFUSAL,
                ModelResponseErrorKind.PROVIDER_CONTENT_FILTER):
            with self.subTest(kind=kind.value):
                parent = RequestAttemptBudget(5, 100)

                class BlockedChild:
                    def run(self):
                        return RunResult(
                            RunStatus.BLOCKED, [], 1, (), (),
                            error_kind=kind,
                            run_id="blocked-run",
                        )

                dispatcher = SubagentDispatcher(
                    parent,
                    build_child=lambda _budget, _child_id, _request:
                    ChildRuntime(BlockedChild(), "child-session"))
                receipt = dispatcher.dispatch(SubagentRequest(task="inspect"))

                self.assertEqual(receipt.status, RunStatus.BLOCKED.value)
                self.assertEqual(receipt.error_kind, kind.value)

    def test_unreaped_process_worker_is_marked_for_reconciliation(self):
        started = threading.Event()
        release = threading.Event()

        class UnreapedWorker:
            process_supervised = True
            reaped = False
            side_effect_unknown = False

            def run(self):
                started.set()
                release.wait(5)
                return RunResult(RunStatus.COMPLETED, [], 0, (), (),
                                 run_id="late-worker-result")

        dispatcher = SubagentDispatcher(
            RequestAttemptBudget(4, 100),
            build_child=lambda _budget, child_id, _request:
            ChildRuntime(UnreapedWorker(), f"session-{child_id}"))
        future = dispatcher.dispatch_async(
            SubagentRequest(task="work", label="unreaped"))
        self.assertTrue(started.wait(2))

        dispatcher.close_children([future], cooperative_grace=0, forced_grace=0)

        record = next(item for item in dispatcher._kernel.records
                      if item.child_id == future.child_id)
        self.assertEqual(record.status, "needs_reconciliation")
        self.assertIn("not confirmed reaped", record.detail)
        release.set()
        self.assertTrue(future._done.wait(2))

    def test_unknown_reconciliation_record_does_not_wait_for_parent_budget_lock(self):
        parent = RequestAttemptBudget(10, 100)
        kernel = SubtaskKernel(parent, parent_id="parent-unknown")
        kernel.reserve_child("unknown-child", requested_attempts=5,
                             requested_tokens=50)
        records = []
        writer = threading.Thread(target=lambda: records.append(
            kernel.record_needs_reconciliation(
                "unknown-child", "pending settlement",
                settle_budget=False, capture_usage=False)))
        parent._lock.acquire()
        try:
            writer.start()
            writer.join(1)
            self.assertFalse(writer.is_alive())
            self.assertEqual(records[0].status, "needs_reconciliation")
        finally:
            parent._lock.release()
        writer.join(1)
        self.assertFalse(writer.is_alive())
        self.assertEqual(parent.nested_tokens_reserved, 50)

    def test_emit_receives_dispatch_grant_and_receipt(self):
        parent = RequestAttemptBudget(10, 180)
        events = []

        class FakeChild:
            def run(self):
                return RunResult(RunStatus.COMPLETED,
                                 [{"role": "assistant", "content": "ok"}],
                                 1, (), (), run_id="child-run")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=FakeChild(), session_id="child-session")

        dispatcher = SubagentDispatcher(
            parent, build_child=build_child,
            emit=lambda kind, payload: events.append((kind, dict(payload))))
        dispatcher.dispatch(SubagentRequest(task="look around", label="scout"))

        self.assertEqual([kind for kind, _ in events],
                         ["subagent_dispatched", "subagent_granted", "subagent_receipt"])
        self.assertEqual(events[2][1]["child_id"], "scout")
        self.assertEqual(events[2][1]["status"], "completed")
        self.assertGreaterEqual(events[2][1]["duration_seconds"], 0)


class LocalChatSubagentTests(unittest.TestCase):
    def test_the_chat_dispatches_a_child_and_the_checkpoint_cites_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(SubagentAgent(), work, None, store=store,
                                   domain="programming")
            try:
                events = chat.run_turn("please dispatch a child")
                kinds = {event.get("kind") for event in events}
                self.assertIn("tool", kinds)
                tools = [event for event in events if event.get("kind") == "tool"]
                self.assertEqual(tools[0]["name"], "subagent")
                self.assertIn("child found the readme", tools[0]["output"])
                page = store.ui_events_after(chat.session_id, 0, limit=500)
                notes = [str(event.get("text", ""))
                         for event in page["events"]
                         if event.get("kind") == "note"]
                self.assertTrue(any("subagent" in text for text in notes))
                checkpoint = store.load_latest_checkpoint(chat.session_id)
                refs = checkpoint["state"]["subtask_refs"]
                self.assertEqual(len(refs), 1)
                self.assertTrue(refs[0].startswith(
                    "subtask:child-"))
            finally:
                chat.shutdown()
                store.close()


if __name__ == "__main__":
    unittest.main()


class SingleChildCancelTests(unittest.TestCase):
    def _slow_dispatcher(self):
        parent = RequestAttemptBudget(10, 180)
        started = threading.Event()

        class SlowChild:
            def __init__(self, event):
                self.event = event

            def run(self):
                started.set()
                while not self.event.is_set():
                    time.sleep(0.005)
                return RunResult(RunStatus.CANCELLED, [], 0, (), (),
                                 run_id="child-run")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=SlowChild(request.cancel_event),
                                session_id=f"session-{child_id}")

        return SubagentDispatcher(parent, build_child=build_child), started

    def test_cancel_stops_one_child_and_returns_a_cancelled_receipt(self):
        dispatcher, started = self._slow_dispatcher()
        results = []
        thread = threading.Thread(
            target=lambda: results.append(
                dispatcher.dispatch(SubagentRequest(task="slow", label="slow"))))
        thread.start()
        self.assertTrue(started.wait(2.0))

        self.assertTrue(dispatcher.cancel("slow"))
        thread.join(2.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].status, "cancelled")
        # The receipt keeps the raw RunStatus; the ledger outcome is canonical.
        self.assertEqual(dispatcher.refs, ("subtask:slow:parent_cancelled",))

    def test_cancel_unknown_child_returns_false(self):
        dispatcher, _ = self._slow_dispatcher()
        self.assertFalse(dispatcher.cancel("ghost"))

    def test_cancel_all_marks_every_child(self):
        dispatcher, started = self._slow_dispatcher()
        results = []
        thread = threading.Thread(
            target=lambda: results.append(
                dispatcher.dispatch(SubagentRequest(task="slow", label="slow"))))
        thread.start()
        self.assertTrue(started.wait(2.0))

        self.assertEqual(dispatcher.cancel_all(), 1)
        thread.join(2.0)

        self.assertEqual(results[0].status, "cancelled")
