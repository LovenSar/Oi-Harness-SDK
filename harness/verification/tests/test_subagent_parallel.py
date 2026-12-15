"""Parallel sub-agent dispatch inside one tool batch."""
from __future__ import annotations

import json
import multiprocessing
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
sys.path.insert(0, str(Path(__file__).parent))
import local_chat
from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunResult, RunStatus
from oi_core.storage import SQLiteRuntimeStore
from oi_core.tasks import (ChildRuntime, SubagentDispatcher,
                                 SubagentRequest, SubtaskKernel)
from oi_core.tasks.kernel import SubtaskLimitError
from harness.tools.web_chat.subagents import WebSubagentBridge
from local_chat_fakes import FakeAgent


class ParallelSubagentAgent(FakeAgent):
    """A parent that dispatches two children in one assistant reply."""

    def __init__(self, barrier=None, failing_task=""):
        super().__init__()
        self.barrier = barrier
        self.failing_task = failing_task
        self.parent_calls = 0
        self.child_tasks: list[str] = []
        self._child_lock = threading.Lock()

    def process_worker_descriptor(self):
        return {
            "factory": "subagent_process_fixture:build_local_agent",
            "config": {"response": "child answered {task}",
                       "failing_task": self.failing_task},
            "private_config": self.barrier,
        }

    def llm(self, messages):
        self.seen.append(json.dumps(messages, ensure_ascii=False))
        children = [str(message.get("content") or "") for message in messages
                    if message.get("role") == "user"
                    and str(message.get("content") or "").startswith("child task")]
        if children:
            task = children[-1]
            with self._child_lock:
                self.child_tasks.append(task)
            if self.barrier is not None:
                # Both children have to reach this point while the other one
                # is still running. A serial dispatch breaks the barrier.
                self.barrier.wait(timeout=15)
            if task == self.failing_task:
                raise RuntimeError("child failed on purpose")
            self.last_reasoning = "child reasoning"
            return f"child answered {task}", None
        self.parent_calls += 1
        if self.parent_calls == 1:
            return "parent dispatch", None
        return "parent done", None

    def parse_tool_calls(self, reply):
        if str(reply) == "parent dispatch":
            return [{"tool": "subagent", "task": "child task one", "label": "one"},
                    {"tool": "subagent", "task": "child task two", "label": "two"}]
        return []


class KernelReservationTests(unittest.TestCase):
    def test_a_running_child_keeps_its_ceiling_out_of_the_parent_remainder(self):
        parent = RequestAttemptBudget(10, 180)
        kernel = SubtaskKernel(parent, parent_id="parent")
        first = kernel.derive_budget(requested_tokens=180)
        kernel.create_child("first", first, depth=1)

        second = kernel.derive_budget(requested_tokens=180)

        # The first child may still spend its whole ceiling, so the parent
        # cannot hand the same remainder to a second child.
        self.assertEqual(second.max_tokens, 0)

    def test_a_finished_child_releases_its_ceiling(self):
        parent = RequestAttemptBudget(10, 180)
        kernel = SubtaskKernel(parent, parent_id="parent")
        first = kernel.reserve_child("first", requested_tokens=60)
        first.budget.begin_request()
        first.budget.reserve_attempt(60)
        first.budget.settle_request(60, 0)
        kernel.record_success("first", summary="done")

        second = kernel.reserve_child("second", requested_tokens=60)

        self.assertEqual(second.budget.max_tokens, 60)
        self.assertEqual(parent.tokens_used, 60)

    def test_parallel_children_split_the_parent_remainder(self):
        parent = RequestAttemptBudget(10, 180)
        kernel = SubtaskKernel(parent, parent_id="parent")
        ceilings: list[int | None] = []
        lock = threading.Lock()

        def reserve(label: str) -> None:
            spec = kernel.reserve_child(label, requested_tokens=60)
            with lock:
                ceilings.append(spec.budget.max_tokens)

        threads = [threading.Thread(target=reserve, args=(label,))
                   for label in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertEqual(sorted(ceilings), [60, 60])
        self.assertLessEqual(sum(value or 0 for value in ceilings), 180)


class DispatcherConcurrencyTests(unittest.TestCase):
    def test_two_children_run_at_the_same_time(self):
        parent = RequestAttemptBudget(None, None)
        started = threading.Barrier(2, timeout=15)

        class Child:
            def run(self):
                started.wait(timeout=15)
                return RunResult(RunStatus.COMPLETED,
                                 [{"role": "assistant", "content": "child done"}],
                                 1, (), (), run_id="child-run")

        def build_child(budget, child_id, request):
            return ChildRuntime(runtime=Child(), session_id=f"session-{child_id}")

        dispatcher = SubagentDispatcher(parent, build_child=build_child)
        receipts = []
        lock = threading.Lock()

        def dispatch(label: str) -> None:
            receipt = dispatcher.dispatch(
                SubagentRequest(task=f"task {label}", label=label))
            with lock:
                receipts.append(receipt)

        threads = [threading.Thread(target=dispatch, args=(label,))
                   for label in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        self.assertEqual(len(receipts), 2)
        self.assertTrue(all(receipt.status == "completed" for receipt in receipts))
        self.assertEqual(sorted(receipt.child_id for receipt in receipts), ["one", "two"])


class _NullHub:
    def publish(self, *_args, **_kwargs):
        return None


class _OfflineBridgeSession:
    def __init__(self):
        self.session_id = "offline-web-parent"
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.hub = _NullHub()


class _ChildConcurrencyProbe:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.entered: list[str] = []
        self.barriers: dict[str, threading.Barrier] = {}
        self.gates: dict[str, threading.Event] = {}

    def enter(self, task_id: str) -> None:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.entered.append(task_id)

    def leave(self) -> None:
        with self.lock:
            self.active -= 1


class _OfflineBridgeChild:
    def __init__(self, probe: _ChildConcurrencyProbe, task_id: str):
        self.probe = probe
        self.task_id = task_id

    def run(self):
        self.probe.enter(self.task_id)
        try:
            barrier = self.probe.barriers.get(self.task_id)
            if barrier is not None:
                barrier.wait(timeout=30)
            gate = self.probe.gates.get(self.task_id)
            if gate is not None:
                gate.wait(timeout=30)
            return RunResult(
                RunStatus.COMPLETED,
                [{"role": "assistant", "content": f"completed {self.task_id}"}],
                1, (), (), run_id=self.task_id)
        finally:
            self.probe.leave()


class WebBridgePressureTests(unittest.TestCase):
    @staticmethod
    def _bridge(probe):
        session = _OfflineBridgeSession()
        bridge = WebSubagentBridge(
            session, tool_specs={}, executor=object(), max_children=8)

        def build_child(_budget, child_id, request):
            child = _OfflineBridgeChild(probe, request.task)
            return ChildRuntime(child, f"offline-{child_id}")

        bridge._build_child = build_child
        bridge.bind(RequestAttemptBudget(None, None), "offline-parent-run")
        return bridge

    def test_single_submit_twenty_enforces_eight_active_and_releases_slots(self):
        probe = _ChildConcurrencyProbe()
        initial_tasks = [f"single-submit-task-{index:02d}" for index in range(20)]
        first_eight = initial_tasks[:8]
        gate = threading.Event()
        barrier = threading.Barrier(9, timeout=30)
        for task_id in first_eight:
            probe.barriers[task_id] = barrier
            probe.gates[task_id] = gate
        bridge = self._bridge(probe)
        accepted = {}
        rejected = []
        try:
            for task_id in initial_tasks:
                request = SubagentRequest(task=task_id, label=task_id)
                try:
                    accepted[task_id] = bridge.start(request)
                except SubtaskLimitError:
                    rejected.append(task_id)

            self.assertEqual(len(accepted), 8)
            self.assertEqual(len(rejected), 12)
            self.assertEqual(set(accepted), set(first_eight))
            self.assertEqual(set(rejected), set(initial_tasks[8:]))
            barrier.wait(timeout=30)
            with probe.lock:
                self.assertEqual(probe.active, 8)
                self.assertEqual(probe.peak, 8)
                self.assertEqual(set(probe.entered), set(first_eight))

            gate.set()
            for future in accepted.values():
                self.assertEqual(future.result(timeout=30).status, "completed")
            with probe.lock:
                self.assertEqual(probe.active, 0)
                self.assertEqual(set(probe.entered), set(first_eight))

            restarted = bridge.start(SubagentRequest(
                task="single-submit-after-release", label="after-release"))
            self.assertEqual(restarted.result(timeout=30).status, "completed")
            with probe.lock:
                self.assertEqual(probe.peak, 8)
                self.assertEqual(probe.entered.count("single-submit-after-release"), 1)
        finally:
            gate.set()
            barrier.abort()
            bridge.finish_run()

    def test_twenty_children_complete_in_eight_eight_four_barrier_waves(self):
        probe = _ChildConcurrencyProbe()
        bridge = self._bridge(probe)
        futures_by_task = {}
        try:
            for wave, count in ((1, 8), (2, 8), (3, 4)):
                tasks = [f"stress-wave-{wave}-task-{index:02d}"
                         for index in range(count)]
                barrier = threading.Barrier(count + 1, timeout=30)
                gate = threading.Event()
                for task_id in tasks:
                    probe.barriers[task_id] = barrier
                    probe.gates[task_id] = gate
                    futures_by_task[task_id] = bridge.start(
                        SubagentRequest(task=task_id, label=task_id))

                barrier.wait(timeout=30)
                with probe.lock:
                    self.assertEqual(probe.active, count)
                    self.assertEqual(probe.peak, 8)
                gate.set()
                for task_id in tasks:
                    self.assertEqual(
                        futures_by_task[task_id].result(timeout=30).status,
                        "completed")

            dispatcher = bridge.dispatcher
            self.assertIsNotNone(dispatcher)
            refs = dispatcher.refs
            self.assertEqual(len(refs), 20)
            self.assertTrue(all(ref.endswith(":completed") for ref in refs))
            self.assertTrue(all(
                dispatcher.child_status(futures_by_task[task_id].child_id)
                == "completed" for task_id in futures_by_task))
            with probe.lock:
                self.assertEqual(probe.peak, 8)
                self.assertEqual(probe.active, 0)
                self.assertEqual(len(probe.entered), 20)
        finally:
            for gate in probe.gates.values():
                gate.set()
            for barrier in set(probe.barriers.values()):
                barrier.abort()
            bridge.finish_run()


class LocalChatParallelTests(unittest.TestCase):
    def test_one_turn_dispatches_two_children_at_the_same_time(self):
        barrier = multiprocessing.get_context("spawn").Barrier(2, timeout=15)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = ParallelSubagentAgent(barrier=barrier)
            chat = local_chat.Chat(agent, work, None, store=store,
                                   domain="programming")
            try:
                events = chat.run_turn("please dispatch two children")
                tools = [event for event in events if event.get("kind") == "tool"]
                subagents = [event for event in tools
                             if event.get("name") == "subagent"]
                self.assertEqual(len(subagents), 2)
                child_outputs = [str(event.get("output")) for event in subagents]
                self.assertTrue(any("child answered child task one" in output
                                    for output in child_outputs))
                self.assertTrue(any("child answered child task two" in output
                                    for output in child_outputs))
                checkpoint = store.load_latest_checkpoint(chat.session_id)
                refs = checkpoint["state"]["subtask_refs"]
                self.assertEqual(len(refs), 2)
            finally:
                chat.shutdown()
                store.close()

    def test_a_failing_child_does_not_stop_its_sibling(self):
        barrier = multiprocessing.get_context("spawn").Barrier(2, timeout=15)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = ParallelSubagentAgent(barrier=barrier,
                                          failing_task="child task one")
            chat = local_chat.Chat(agent, work, None, store=store,
                                   domain="programming")
            try:
                events = chat.run_turn("please dispatch two children")
                tools = [event for event in events if event.get("kind") == "tool"
                         and event.get("name") == "subagent"]
                receipts = [json.loads(str(event.get("output"))) for event in tools]
                self.assertEqual(len(tools), 2)
                statuses = sorted(receipt["status"] for receipt in receipts)
                self.assertEqual(statuses, ["completed", "model_error"])
                self.assertTrue(any(receipt["summary"] for receipt in receipts))
            finally:
                chat.shutdown()
                store.close()


if __name__ == "__main__":
    unittest.main()
