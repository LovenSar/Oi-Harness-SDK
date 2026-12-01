"""Background sub-agent dispatch: non-blocking handles and slot release."""
from __future__ import annotations

import threading
import unittest
from unittest import mock

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunResult, RunStatus
from oi_core.tasks import (
    ChildRuntime,
    SubagentDispatcher,
    SubagentFuture,
    SubagentRequest,
    SubtaskLimitError,
)


def _completed(text: str, run_id: str) -> RunResult:
    return RunResult(RunStatus.COMPLETED,
                     [{"role": "assistant", "content": text}],
                     1, (), (), run_id=run_id)


class AsyncDispatchTests(unittest.TestCase):
    def test_dispatch_async_returns_before_the_child_finishes(self):
        started = threading.Event()
        release = threading.Event()

        class Child:
            def run(self):
                started.set()
                release.wait(10)
                return _completed("child done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child)
        future = dispatcher.dispatch_async(SubagentRequest(task="work", label="one"))
        self.assertIsInstance(future, SubagentFuture)
        self.assertTrue(started.wait(2), "the child should start promptly")
        self.assertFalse(future.done())
        release.set()
        receipt = future.result(timeout=10)
        self.assertEqual(receipt.status, "completed")
        self.assertEqual(receipt.summary, "child done")
        self.assertTrue(future.done())

    def test_dispatch_many_preserves_handles_when_a_later_request_is_rejected(self):
        release = threading.Event()

        class Child:
            def run(self):
                release.wait(10)
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child, max_children=1)
        futures = dispatcher.dispatch_many([
            SubagentRequest(task="one", label="one"),
            SubagentRequest(task="two", label="two"),
        ])
        self.assertEqual(len(futures), 2)
        with self.assertRaises(SubtaskLimitError):
            futures[1].result(timeout=1)
        release.set()
        self.assertEqual(futures[0].result(timeout=10).status, "completed")

    def test_thread_start_failure_releases_budget_and_active_label(self):
        class Child:
            def run(self):
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        parent = RequestAttemptBudget(2, 100)
        dispatcher = SubagentDispatcher(parent, build_child=build_child, max_children=1)
        with mock.patch("oi_core.tasks.subagent.threading.Thread.start",
                        side_effect=RuntimeError("thread unavailable")):
            with self.assertRaisesRegex(RuntimeError, "thread unavailable"):
                dispatcher.dispatch_async(
                    SubagentRequest(task="one", label="failed-start"))
        self.assertEqual(parent.attempts_remaining, 2)
        self.assertEqual(parent.tokens_remaining, 100)
        future = dispatcher.dispatch_async(
            SubagentRequest(task="two", label="next"))
        self.assertEqual(future.result(timeout=10).status, "completed")

    def test_child_builder_failure_releases_parent_reservation(self):
        parent = RequestAttemptBudget(2, 100)

        def build_child(_budget, _child_id, _request):
            raise RuntimeError("factory unavailable")

        dispatcher = SubagentDispatcher(parent, build_child=build_child)
        with self.assertRaisesRegex(RuntimeError, "factory unavailable"):
            dispatcher.dispatch_async(SubagentRequest(task="one", label="build-fail"))

        self.assertEqual(parent.attempts_remaining, 2)
        self.assertEqual(parent.tokens_remaining, 100)

    def test_dispatch_many_runs_children_at_the_same_time(self):
        barrier = threading.Barrier(2, timeout=10)

        class Child:
            def __init__(self, name):
                self.name = name

            def run(self):
                barrier.wait(timeout=10)
                return _completed(f"done {self.name}", f"run-{self.name}")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(child_id),
                                session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child)
        futures = dispatcher.dispatch_many([
            SubagentRequest(task="one", label="one"),
            SubagentRequest(task="two", label="two"),
        ])
        receipts = [future.result(timeout=15) for future in futures]
        self.assertEqual(sorted(receipt.status for receipt in receipts),
                         ["completed", "completed"])
        self.assertEqual(sorted(receipt.child_id for receipt in receipts),
                         ["one", "two"])

    def test_dispatch_many_reserves_parent_token_budget_for_active_children(self):
        release = threading.Event()
        parent = RequestAttemptBudget(10, 100)
        granted = {}

        class Child:
            def run(self):
                release.wait(10)
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            granted[child_id] = budget
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(parent, build_child=build_child,
                                        max_children=2)
        futures = dispatcher.dispatch_many([
            SubagentRequest(task="one", label="one", max_request_attempts=3,
                            max_model_tokens=80),
            SubagentRequest(task="two", label="two", max_request_attempts=3,
                            max_model_tokens=80),
        ])
        try:
            self.assertEqual(granted["one"].max_attempts, 3)
            self.assertEqual(granted["two"].max_attempts, 3)
            self.assertEqual(granted["one"].max_tokens, 80)
            self.assertEqual(granted["two"].max_tokens, 20)
            self.assertLessEqual(
                sum(granted[label].max_tokens for label in ("one", "two")),
                parent.max_tokens)
        finally:
            release.set()

        receipts = [future.result(timeout=10) for future in futures]
        self.assertEqual([receipt.status for receipt in receipts],
                         ["completed", "completed"])
        self.assertEqual(parent.tokens_remaining, 100)

    def test_future_cancel_reaches_the_child_cancel_event(self):
        started = threading.Event()

        def build_child(budget, child_id, request):
            class Runtime:
                def run(self):
                    started.set()
                    request.cancel_event.wait(10)
                    return RunResult(RunStatus.CANCELLED,
                                     [{"role": "assistant", "content": "stopped"}],
                                     0, (), (), run_id="run-child")

            return ChildRuntime(runtime=Runtime(),
                                session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child)
        future = dispatcher.dispatch_async(SubagentRequest(task="work", label="one"))
        self.assertTrue(started.wait(10))
        self.assertTrue(future.cancel())
        receipt = future.result(timeout=10)
        self.assertEqual(receipt.status, "cancelled")

    def test_cancel_completed_child_is_rejected_without_changing_its_receipt(self):
        class Child:
            @staticmethod
            def run():
                return _completed("done", "run-child")

        def build_child(_budget, child_id, _request):
            return ChildRuntime(Child(), f"session-{child_id}")

        dispatcher = SubagentDispatcher(
            RequestAttemptBudget(None, None), build_child=build_child)
        future = dispatcher.dispatch_async(
            SubagentRequest(task="work", label="finished"))

        receipt = future.result(timeout=2)

        self.assertEqual(receipt.status, "completed")
        self.assertFalse(dispatcher.cancel("finished"))
        self.assertEqual(dispatcher.cancel_all(), 0)
        self.assertFalse(future.cancel())
        self.assertEqual(future.result(timeout=0).status, "completed")

    def test_dispatch_many_failed_child_releases_slot_for_later_batch(self):
        class Child:
            def __init__(self, should_fail):
                self.should_fail = should_fail

            def run(self):
                if self.should_fail:
                    raise RuntimeError("child exploded")
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(child_id == "one"),
                                session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child, max_children=1)
        [failed] = dispatcher.dispatch_many([
            SubagentRequest(task="work", label="one")])
        with self.assertRaisesRegex(RuntimeError, "child exploded"):
            failed.result(timeout=10)

        [succeeding] = dispatcher.dispatch_many([
            SubagentRequest(task="work", label="two")])
        self.assertEqual(succeeding.result(timeout=10).status, "completed")

    def test_a_finished_child_releases_the_concurrency_slot(self):
        release = threading.Event()

        class Child:
            def run(self):
                release.wait(10)
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child, max_children=1)
        first = dispatcher.dispatch_async(SubagentRequest(task="one", label="one"))
        with self.assertRaises(SubtaskLimitError):
            dispatcher.dispatch_async(SubagentRequest(task="two", label="two"))
        release.set()
        first.result(timeout=10)
        second = dispatcher.dispatch_async(SubagentRequest(task="three", label="three"))
        self.assertEqual(second.result(timeout=10).status, "completed")

    def test_a_label_cannot_be_reused_while_the_child_is_running(self):
        release = threading.Event()

        class Child:
            def run(self):
                release.wait(10)
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child)
        dispatcher.dispatch_async(SubagentRequest(task="one", label="same"))
        with self.assertRaises(ValueError):
            dispatcher.dispatch_async(SubagentRequest(task="two", label="same"))
        release.set()

    def test_a_completed_label_cannot_be_reused(self):
        class Child:
            def run(self):
                return _completed("done", "run-child")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(RequestAttemptBudget(None, None),
                                        build_child=build_child)
        first = dispatcher.dispatch_async(SubagentRequest(task="one", label="same"))
        self.assertEqual(first.result(timeout=10).status, "completed")
        with self.assertRaisesRegex(ValueError, "already been used"):
            dispatcher.dispatch_async(SubagentRequest(task="two", label="same"))


if __name__ == "__main__":
    unittest.main()
