"""Production chat bridges expose run-scoped asynchronous child handles."""
from __future__ import annotations

import json
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunResult, RunStatus, ToolCall
from oi_core.tasks.subagent import ChildRuntime, SealedJournal, SubagentRequest
from tools.local_chat import Chat
from tools.local_chat_subagent import SubagentBridge
from tools.web_chat.subagents import WebSubagentBridge
from tools.web_chat.tools import WebToolExecutor


def _result(status: RunStatus, text: str, run_id: str) -> RunResult:
    return RunResult(status, [{"role": "assistant", "content": text}],
                     1, (), (), run_id=run_id)


class _Hub:
    def __init__(self):
        self.events = []

    def publish(self, kind, **payload):
        self.events.append((kind, payload))


class _NonCooperativeChild:
    """A child that ignores both cancellation and the forced abort."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def run(self):
        self.started.set()
        self.release.wait(30)
        return _result(RunStatus.COMPLETED, "late", "run-late")


class _BuildRecorder:
    """Child builder that hands out one non-cooperative child and keeps its budget."""

    def __init__(self) -> None:
        self.budgets = []
        self.child: _NonCooperativeChild | None = None

    def __call__(self, budget, child_id, _request):
        self.budgets.append(budget)
        self.child = _NonCooperativeChild()
        return ChildRuntime(self.child, f"session-{child_id}")


class _RecordingStore:
    """Minimal journal: records writes so sealing is observable."""

    def __init__(self) -> None:
        self.appended: list = []

    def append_event(self, event):
        self.appended.append(event)
        return event

    def append_events(self, events):
        self.appended.extend(events)
        return list(events)

    def save_checkpoint(self, *_args, **_kwargs):
        self.appended.append("checkpoint")
        return 1

    def message_max_ordinal(self) -> int:
        return 7


class AsyncCloseBoundaryTests(unittest.TestCase):
    """ASYNC-CLOSE-001: parent close must terminate without child cooperation."""

    #: The close ladder is 2s cooperative + 1s forced; this bound only has to be
    #: larger than the ladder and much smaller than "forever".
    CLOSE_BOUND = 8.0

    @staticmethod
    def _local_bridge(build):
        chat = SimpleNamespace(active_budget=RequestAttemptBudget(None, None),
                               session_id="local-session", lock=threading.Lock(),
                               _lock=threading.Lock(),
                               _cancel_event=threading.Event())
        bridge = SubagentBridge(chat)
        bridge._build_child = build
        return bridge

    @staticmethod
    def _web_bridge(build):
        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                  lock=threading.Lock(),
                                  cancel_event=threading.Event(),
                                  child_system_prompt=lambda instruction: instruction)
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)
        # The dispatcher captures the builder at bind() time.
        bridge._build_child = build
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        return bridge

    def _assert_bounded_close(self, bridge, build):
        future = bridge.start(SubagentRequest(task="work", label="hang"))
        child = build.child
        self.assertTrue(child.started.wait(5))
        began = time.monotonic()
        closer = threading.Thread(target=bridge.finish_run, daemon=True)
        closer.start()
        try:
            closer.join(self.CLOSE_BOUND)
            self.assertFalse(closer.is_alive(),
                             "finish_run must not block on a non-cooperative child")
        finally:
            child.release.set()
        self.assertLess(time.monotonic() - began, self.CLOSE_BOUND)
        self.assertTrue(future.abandoned)
        self.assertTrue(future.forced)
        # The abandoned child must not be able to spend the parent ledger.
        self.assertFalse(build.budgets[0].reserve_attempt())
        self.assertTrue(build.budgets[0].revoked_reason)

    def test_local_finish_run_bounds_a_non_cooperative_child(self):
        build = _BuildRecorder()
        self._assert_bounded_close(self._local_bridge(build), build)

    def test_web_finish_run_bounds_a_non_cooperative_child(self):
        build = _BuildRecorder()
        self._assert_bounded_close(self._web_bridge(build), build)

    def test_local_abandoned_child_is_recorded_killed_not_completed(self):
        build = _BuildRecorder()
        bridge = self._local_bridge(build)
        future = bridge.start(SubagentRequest(task="work", label="hang"))
        self.assertTrue(build.child.started.wait(5))
        bridge.finish_run()
        # The abandoned thread still finishes its own run; its late result must
        # not overwrite the terminal outcome the parent already wrote.
        build.child.release.set()
        self.assertTrue(future._done.wait(5))
        self.assertEqual(future.result(timeout=0).status, "killed")
        records = [record for record in bridge._dispatcher._kernel.records
                   if record.child_id == future.child_id]
        self.assertEqual([record.kind for record in records], ["killed"])

    def test_abandoned_child_cannot_write_the_parent_journal(self):
        store = _RecordingStore()
        sealed = SealedJournal(store)

        sealed.append_event("before")
        self.assertEqual(store.appended, ["before"])
        self.assertTrue(sealed.seal())
        self.assertFalse(sealed.seal(), "sealing twice must not report a change")

        sealed.append_event("after")
        self.assertEqual(sealed.append_events(["batch"]), [])
        self.assertEqual(sealed.save_checkpoint("s", "r", {}), 0)
        self.assertEqual(store.appended, ["before"])
        # Sealing stops writes; it must not blind the child's own reads.
        self.assertEqual(sealed.message_max_ordinal(), 7)

    def test_child_that_finishes_first_keeps_its_own_outcome(self):
        """A close race must not rewrite a child that already reported success.

        Both bridges share this logic and only one of them got it right the
        first time, so both are checked.
        """
        for make in (self._local_bridge, self._web_bridge):
            with self.subTest(bridge=make.__name__,
                              child_id=f"fast-{make.__name__}"):
                build = _BuildRecorder()
                bridge = make(build)
                future = bridge.start(
                    SubagentRequest(task="work", label=f"fast-{make.__name__}"))
                self.assertTrue(build.child.started.wait(5))
                # Let the child finish on its own *before* the run closes.
                build.child.release.set()
                self.assertTrue(future._done.wait(5))
                bridge.finish_run()
                receipt = future.result(timeout=0)
                self.assertEqual(receipt.status, RunStatus.COMPLETED.value)
                self.assertFalse(future.abandoned_by_parent)
                records = [record for record in bridge._dispatcher._kernel.records
                           if record.child_id == future.child_id]
                self.assertEqual([record.kind for record in records],
                                 ["completed"])
                if make is self._web_bridge:
                    self.assertEqual(bridge.snapshot()[0]["status"],
                                     RunStatus.COMPLETED.value)


class AsyncSubagentBridgeTests(unittest.TestCase):
    def test_local_bridge_starts_polls_and_cleans_up_run_scoped_handle(self):
        started = threading.Event()
        release = threading.Event()
        chat = SimpleNamespace(active_budget=RequestAttemptBudget(None, None),
                               session_id="local-session", lock=threading.Lock(),
                               _lock=threading.Lock(),
                               _cancel_event=threading.Event())
        bridge = SubagentBridge(chat)

        class Child:
            def run(self):
                started.set()
                release.wait(2)
                return _result(RunStatus.COMPLETED, "local child done", "run-local")

        bridge._build_child = lambda _budget, child_id, _request: ChildRuntime(
            Child(), f"session-{child_id}")
        future = bridge.start(SubagentRequest(task="work", label="local-child"))

        self.assertTrue(started.wait(2))
        self.assertEqual(bridge.poll(future.child_id), ("running", None, ""))
        release.set()
        self.assertEqual(future.result(timeout=2).summary, "local child done")
        status, receipt, error = bridge.poll(future.child_id)
        self.assertEqual(status, RunStatus.COMPLETED.value)
        self.assertEqual(receipt.summary, "local child done")
        self.assertEqual(error, "")

        bridge.finish_run()
        self.assertEqual(bridge.poll(future.child_id), ("unknown", None, ""))

    def test_local_parent_finish_cancels_and_joins_pending_children(self):
        started = threading.Event()
        chat = SimpleNamespace(active_budget=RequestAttemptBudget(None, None),
                               session_id="local-session", lock=threading.Lock(),
                               _lock=threading.Lock(),
                               _cancel_event=threading.Event())
        bridge = SubagentBridge(chat)

        def build_child(_budget, child_id, request):
            class Child:
                def run(self):
                    started.set()
                    request.cancel_event.wait(2)
                    status = (RunStatus.CANCELLED if request.cancel_event.is_set()
                              else RunStatus.COMPLETED)
                    return _result(status, "stopped", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        future = bridge.start(SubagentRequest(task="work", label="pending-child"))
        self.assertTrue(started.wait(2))

        bridge.finish_run()

        self.assertTrue(future.done())
        self.assertEqual(future.result(timeout=0).status,
                         RunStatus.CANCELLED.value)
        self.assertEqual(bridge.cancel_all(), 0)

    def test_web_bridge_publishes_async_receipt_and_cleans_run_handles(self):
        started = threading.Event()
        release = threading.Event()
        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                 lock=threading.Lock(),
                                 cancel_event=threading.Event())
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        class Child:
            def run(self):
                started.set()
                release.wait(2)
                return _result(RunStatus.COMPLETED, "web child done", "run-web")

        bridge._build_child = lambda _budget, child_id, _request: ChildRuntime(
            Child(), f"session-{child_id}")
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        future = bridge.start(SubagentRequest(task="work", label="web-child"))

        self.assertTrue(started.wait(2))
        self.assertEqual(bridge.result(future.child_id), ("running", None, ""))
        release.set()
        self.assertEqual(future.result(timeout=2).summary, "web child done")
        status, receipt, error = bridge.result(future.child_id)
        self.assertEqual(status, RunStatus.COMPLETED.value)
        self.assertEqual(receipt.summary, "web child done")
        self.assertEqual(error, "")
        self.assertEqual(bridge.snapshot()[0]["status"], "completed")
        self.assertTrue(any(kind == "subagent_receipt"
                            for kind, _payload in session.hub.events))

        bridge.finish_run()
        self.assertEqual(bridge.result(future.child_id), ("unknown", None, ""))

    def test_web_parent_finish_cancels_and_joins_pending_children(self):
        started = threading.Event()
        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                 lock=threading.Lock(),
                                 cancel_event=threading.Event())
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        def build_child(_budget, child_id, request):
            class Child:
                def run(self):
                    started.set()
                    request.cancel_event.wait(2)
                    status = (RunStatus.CANCELLED if request.cancel_event.is_set()
                              else RunStatus.COMPLETED)
                    return _result(status, "stopped", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        future = bridge.start(SubagentRequest(task="work", label="pending-child"))
        self.assertTrue(started.wait(2))

        bridge.finish_run()

        self.assertTrue(future.done())
        self.assertEqual(future.result(timeout=0).status,
                         RunStatus.CANCELLED.value)
        self.assertEqual(bridge.snapshot()[0]["status"], "cancelled")

    def test_cancelled_parent_cannot_admit_a_late_child(self):
        chat = SimpleNamespace(
            active_budget=RequestAttemptBudget(None, None),
            session_id="local-session", _lock=threading.Lock(),
            _cancel_event=threading.Event())
        chat._cancel_event.set()
        local = SubagentBridge(chat)
        with self.assertRaisesRegex(RuntimeError, "parent run is cancelling"):
            local.start(SubagentRequest(task="work"))
        self.assertEqual(local._futures, {})

        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event())
        session.cancel_event.set()
        web = WebSubagentBridge(session, tool_specs={}, executor=None)
        web.bind(RequestAttemptBudget(None, None), "parent-run")
        with self.assertRaisesRegex(RuntimeError, "parent run is cancelling"):
            web.start(SubagentRequest(task="work"))
        self.assertEqual(web._futures, {})

    def test_cancelling_child_does_not_interrupt_a_shared_parent_adapter(self):
        started = threading.Event()

        class Adapter:
            def __init__(self):
                self.interrupts = 0

            def interrupt(self):
                self.interrupts += 1

        parent_adapter = Adapter()
        session = SimpleNamespace(
            session_id="web-session", hub=_Hub(), store=None,
            lock=threading.Lock(), cancel_event=threading.Event(),
            adapter=parent_adapter)
        bridge = WebSubagentBridge(session, tool_specs={}, executor=None,
                                   max_children=1)

        def build_child(_budget, child_id, request):
            class Child:
                def run(self):
                    started.set()
                    request.cancel_event.wait(2)
                    return _result(RunStatus.CANCELLED, "stopped", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        bridge._build_child = build_child
        bridge.bind(RequestAttemptBudget(None, None), "parent-run")
        future = bridge.start(SubagentRequest(task="work", label="child"))
        self.assertTrue(started.wait(2))
        with bridge._lock:
            bridge._child_adapters[future.child_id] = parent_adapter

        self.assertTrue(bridge.cancel(future.child_id))
        self.assertEqual(parent_adapter.interrupts, 0)
        self.assertEqual(future.result(timeout=2).status,
                         RunStatus.CANCELLED.value)
        bridge.finish_run()

    def test_local_chat_routes_async_tool_calls_to_the_bridge(self):
        class FakeBridge:
            def start(self, request):
                self.request = request
                return SimpleNamespace(child_id="local-id")

            @staticmethod
            def poll(child_id):
                return "running", None, ""

            @staticmethod
            def cancel(child_id):
                return child_id == "local-id"

        chat = Chat.__new__(Chat)
        chat.tool_specs = {name: object() for name in (
            "subagent_start", "subagent_result", "subagent_cancel")}
        chat.subagents = FakeBridge()

        started = json.loads(chat._execute_tool({
            "tool": "subagent_start", "task": "inspect one path"}))
        status = json.loads(chat._execute_tool({
            "tool": "subagent_result", "child_id": "local-id"}))
        cancelled = json.loads(chat._execute_tool({
            "tool": "subagent_cancel", "child_id": "local-id"}))

        self.assertEqual(started, {"child_id": "local-id", "status": "running"})
        self.assertEqual(chat.subagents.request.task, "inspect one path")
        self.assertEqual(status["status"], "running")
        self.assertEqual(cancelled["status"], "cancelling")

    def test_web_tool_executor_routes_async_tool_calls_to_the_bridge(self):
        class FakeBridge:
            def start(self, request):
                self.request = request
                return SimpleNamespace(child_id="web-id")

            @staticmethod
            def result(child_id):
                return "running", None, ""

            @staticmethod
            def cancel(child_id):
                return child_id == "web-id"

        with TemporaryDirectory() as workspace:
            executor = WebToolExecutor(Path(workspace))
            executor.subagent_bridge = FakeBridge()
            started = executor.execute(ToolCall(
                "start", "subagent_start", {"task": "inspect one path"}))
            status = executor.execute(ToolCall(
                "poll", "subagent_result", {"child_id": "web-id"}))
            cancelled = executor.execute(ToolCall(
                "cancel", "subagent_cancel", {"child_id": "web-id"}))

        self.assertEqual(json.loads(started.output),
                         {"child_id": "web-id", "status": "running"})
        self.assertEqual(executor.subagent_bridge.request.task, "inspect one path")
        self.assertEqual(json.loads(status.output)["status"], "running")
        self.assertEqual(json.loads(cancelled.output)["status"], "cancelling")

    def test_async_labels_are_unique_and_sync_labels_remain_compatible(self):
        def build_child(_budget, child_id, _request):
            class Child:
                @staticmethod
                def run():
                    return _result(RunStatus.COMPLETED, "done", f"run-{child_id}")

            return ChildRuntime(Child(), f"session-{child_id}")

        local_chat = SimpleNamespace(
            active_budget=RequestAttemptBudget(None, None),
            session_id="local-session", lock=threading.Lock(),
            _lock=threading.Lock(), _cancel_event=threading.Event())
        local = SubagentBridge(local_chat)
        local._build_child = build_child
        local_futures = [local.start(SubagentRequest(task="work", label="same"))
                         for _ in range(2)]
        self.assertNotEqual(local_futures[0].child_id, local_futures[1].child_id)
        local.finish_run()
        self.assertEqual(local.dispatch(
            SubagentRequest(task="sync", label="same")).child_id, "same")
        local.finish_run()

        session = SimpleNamespace(session_id="web-session", hub=_Hub(), store=None,
                                 lock=threading.Lock(),
                                 cancel_event=threading.Event())
        web = WebSubagentBridge(session, tool_specs={}, executor=None)
        web._build_child = build_child
        web.bind(RequestAttemptBudget(None, None), "parent-run")
        web_futures = [web.start(SubagentRequest(task="work", label="same"))
                       for _ in range(2)]
        self.assertNotEqual(web_futures[0].child_id, web_futures[1].child_id)
        web.finish_run()
        self.assertEqual(web.dispatch(
            SubagentRequest(task="sync", label="same")).child_id, "same")
        web.finish_run()


if __name__ == "__main__":
    unittest.main()
