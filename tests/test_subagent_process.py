"""Spawn and process-tree tests for isolated subagent workers."""
from __future__ import annotations

import csv
import ctypes
import io
import json
import multiprocessing
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from ctypes import wintypes
from unittest import mock

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from subagent_process_fixture import ObservedGate, run_nested_worker_owner

from oi_core.budget import RequestAttemptBudget
from oi_core.process_lifetime import WindowsProcessJob
from oi_core.tasks.kernel import SubtaskKernel
from oi_core.tasks.process_worker import (
    WORKER_CONTRACT_VERSION,
    ProcessWorkerError,
    ProcessWorkerRuntime,
    ProcessWorkerSpec,
    WorkerCrashedError,
    WorkerNotStartedError,
    WorkerTerminatedError,
)


_FACTORY = "subagent_process_fixture:build"


def _pid_running(pid: int, *, timeout: float = 1.0) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(0.1, timeout), check=False)
        except subprocess.TimeoutExpired as exc:
            raise AssertionError("tasklist did not return before the PID check deadline") from exc
        if result.returncode != 0:
            raise AssertionError(f"tasklist failed with {result.returncode}")
        for row in csv.reader(io.StringIO(result.stdout)):
            if len(row) >= 2:
                try:
                    if int(row[1]) == pid:
                        return True
                except ValueError:
                    continue
        return False

    try:
        result = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=max(0.1, timeout), check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AssertionError("ps could not determine the process state") from exc
    if result.returncode != 0:
        raise AssertionError(f"ps failed with {result.returncode}")
    state = result.stdout.strip().split()
    return bool(state) and not state[0].startswith("Z")


def _wait_pid_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if not _pid_running(pid, timeout=min(1.0, remaining)):
            return True
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


def _kill_test_process_tree(pid: int | None) -> None:
    if pid is None or not _pid_running(pid):
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=5, check=False)
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _spec(operation: str, **payload) -> ProcessWorkerSpec:
    return ProcessWorkerSpec(
        factory=_FACTORY,
        child_id="child-test",
        parent_run_id="parent-test-run",
        generation="generation-test",
        payload={"operation": operation, **payload},
    )


def _runtime(operation: str, *, child_budget=None, cancel_event=None,
             private_config=None, on_rpc=None, on_event=None, on_start=None,
             **payload) -> ProcessWorkerRuntime:
    return ProcessWorkerRuntime(
        _spec(operation, **payload),
        private_config=private_config,
        cancel_event=(cancel_event if cancel_event is not None else threading.Event()),
        child_budget=(child_budget if child_budget is not None
                      else RequestAttemptBudget(None, None)),
        on_rpc=(on_rpc if on_rpc is not None else lambda _operation, _payload: {}),
        on_event=on_event,
        on_start=on_start,
    )


class WindowsProcessJobTests(unittest.TestCase):
    def test_wait_timeout_retains_the_handle_for_a_later_reap_attempt(self):
        class Kernel:
            def __init__(self):
                self.wait_results = [258, 258, 258, 0]
                self.wait_timeouts = []
                self.closed = []
                self.terminations = 0

            def WaitForSingleObject(self, _handle, timeout):
                self.wait_timeouts.append(timeout)
                return self.wait_results.pop(0)

            def TerminateJobObject(self, _handle, _code):
                self.terminations += 1
                return True

            def CloseHandle(self, handle):
                self.closed.append(handle)
                return True

        kernel = Kernel()
        job = WindowsProcessJob(kernel, 17)

        self.assertFalse(job.close(timeout_ms=1))
        self.assertEqual(job._handle, 17)
        self.assertEqual(kernel.closed, [])
        self.assertTrue(job.close(timeout_ms=1))
        self.assertIsNone(job._handle)
        self.assertEqual(kernel.closed, [17])
        self.assertEqual(kernel.terminations, 2)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object is platform-specific")
    def test_attach_uses_stable_process_handle_and_pointer_sized_job_handle(self):
        class Function:
            def __init__(self, result):
                self.result = result
                self.argtypes = None
                self.restype = None
                self.calls = []

            def __call__(self, *args):
                self.calls.append(args)
                return self.result

        class Kernel:
            def __init__(self):
                self.CreateJobObjectW = Function(0x123456789ABC)
                self.SetInformationJobObject = Function(True)
                self.OpenProcess = Function(0)
                self.AssignProcessToJobObject = Function(True)
                self.CloseHandle = Function(True)
                self.TerminateJobObject = Function(True)
                self.WaitForSingleObject = Function(0)

        class Popen:
            _handle = 0x76543210FEDC

        class Process:
            pid = 42
            _popen = Popen()

        kernel = Kernel()
        with mock.patch("oi_core.process_lifetime.ctypes.WinDLL",
                        return_value=kernel):
            job = WindowsProcessJob.attach_process(Process())

        self.assertIsNotNone(job)
        self.assertIs(kernel.CreateJobObjectW.restype, wintypes.HANDLE)
        self.assertEqual(kernel.AssignProcessToJobObject.calls[0][1],
                         Process._popen._handle)
        self.assertEqual(kernel.OpenProcess.calls, [])
        self.assertTrue(job.close())


class ProcessWorkerTests(unittest.TestCase):
    def test_spawn_worker_returns_a_versioned_result(self):
        runtime = _runtime("result")
        with mock.patch(
                "oi_core.tasks.process_worker.multiprocessing.get_context",
                wraps=multiprocessing.get_context) as get_context:
            result = runtime.run()

        get_context.assert_called_once_with("spawn")
        self.assertEqual(json.loads(runtime.spec.to_json())["contract_version"],
                         WORKER_CONTRACT_VERSION)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.summary, "spawned")
        self.assertIsNotNone(runtime.worker_pid)
        self.assertTrue(runtime.factory_started)
        self.assertTrue(runtime.reaped)

    def test_interrupt_before_run_prevents_later_spawn(self):
        factory_entered = multiprocessing.get_context("spawn").Event()
        runtime = _runtime(
            "mark", marker="unused.txt", private_config=factory_entered)

        self.assertTrue(runtime.interrupt())
        with self.assertRaises(WorkerNotStartedError):
            runtime.run()

        self.assertIsNone(runtime.worker_pid)
        self.assertFalse(factory_entered.is_set())
        self.assertTrue(runtime.reaped)

    def test_parent_brokers_child_rpc(self):
        calls = []

        def on_rpc(operation, payload):
            calls.append(operation)
            return {"value": payload["value"] + "-parent"}

        result = _runtime("echo", value="from-child", on_rpc=on_rpc).run()

        self.assertEqual(result.summary, "from-child-parent")
        self.assertEqual(calls, ["echo"])

    def test_budget_rpcs_charge_the_parent_child_reservation(self):
        parent = RequestAttemptBudget(3, 100)
        kernel = SubtaskKernel(parent, parent_id="parent-test")
        child = kernel.reserve_child(
            "child-test", requested_attempts=2, requested_tokens=60)
        runtime = _runtime("budget", child_budget=child.budget)

        result = runtime.run()
        record = kernel.record_success(
            "child-test", summary=result.summary,
            usage={"attempts": result.request_attempts,
                   "tokens": result.accounted_model_tokens})

        self.assertEqual(record.status, "completed")
        self.assertEqual(parent.attempts_used, 1)
        self.assertEqual(parent.tokens_used, 20)
        self.assertEqual(parent.attempts_remaining, 2)
        self.assertEqual(parent.tokens_remaining, 80)

    def test_interrupt_loses_after_result_acceptance_without_revoking_budget(self):
        budget = RequestAttemptBudget(2, 100)
        runtime = _runtime("budget", child_budget=budget)
        cleanup_entered = threading.Event()
        allow_cleanup = threading.Event()
        original_reap = runtime.terminate_and_reap

        def hold_cleanup():
            cleanup_entered.set()
            allow_cleanup.wait(5)
            return original_reap()

        runtime.terminate_and_reap = hold_cleanup
        results = []
        errors = []

        def run_worker():
            try:
                results.append(runtime.run())
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-terminal-arbiter-test")
        runner.start()
        try:
            self.assertTrue(cleanup_entered.wait(10), "worker result was not accepted")
            self.assertFalse(runtime.interrupt())
            self.assertEqual(budget.revoked_reason, "")
            allow_cleanup.set()
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertFalse(errors)
            self.assertEqual(results[0].summary, "budgeted")
            self.assertEqual(budget.revoked_reason, "worker_completed")
            self.assertTrue(runtime.reaped)
        finally:
            allow_cleanup.set()
            if runner.is_alive():
                runtime.interrupt()
                runner.join(5)

    def test_budget_rejection_does_not_consume_parent_attempt(self):
        budget = RequestAttemptBudget(0, None)
        result = _runtime("budget-denied", child_budget=budget).run()

        self.assertEqual(result.status, "budget_exceeded")
        self.assertEqual(budget.attempts_used, 0)

    def test_stale_budget_settlement_cannot_settle_a_later_request(self):
        parent = RequestAttemptBudget(3, 100)
        kernel = SubtaskKernel(parent, parent_id="parent-stale-settle")
        child = kernel.reserve_child(
            "child-stale-settle", requested_attempts=2, requested_tokens=100)
        runtime = _runtime("stale-budget-settle", child_budget=child.budget)

        with self.assertRaises(WorkerCrashedError):
            runtime.run()

        self.assertEqual(parent.attempts_used, 1)
        self.assertEqual(parent.tokens_used, 0)
        self.assertEqual(parent.nested_usage("child-stale-settle"),
                         {"attempts": 1, "tokens": 0})
        kernel.record_failure("child-stale-settle", "stale settlement rejected")
        self.assertEqual(parent.tokens_used, 100)
        self.assertEqual(parent.nested_tokens_reserved, 0)
        self.assertTrue(runtime.reaped)

    def test_tool_handler_exception_marks_side_effect_unknown(self):
        effects = []

        def on_rpc(operation, _payload):
            if operation == "tool":
                effects.append("started")
                raise RuntimeError("tool failed after entering handler")
            return {}

        runtime = _runtime("tool-failure", on_rpc=on_rpc)
        with self.assertRaises(WorkerCrashedError) as caught:
            runtime.run()

        self.assertEqual(effects, ["started"])
        self.assertTrue(caught.exception.side_effect_unknown)
        self.assertTrue(runtime.reaped)

    def test_interrupt_reports_an_active_parent_tool_callback(self):
        callback_entered = threading.Event()
        release_callback = threading.Event()
        errors = []

        def on_rpc(operation, _payload):
            if operation == "tool":
                callback_entered.set()
                release_callback.wait(5)
                return {"side_effect_unknown": True}
            return {}

        runtime = _runtime("tool-failure", on_rpc=on_rpc)

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-blocked-broker-test")
        runner.start()
        try:
            self.assertTrue(callback_entered.wait(10))
            self.assertFalse(runtime.interrupt())
            self.assertTrue(runtime.reaped)
            self.assertTrue(runtime.side_effect_unknown)
            release_callback.set()
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertTrue(errors)
            self.assertIsInstance(errors[0], WorkerTerminatedError)
            self.assertTrue(errors[0].side_effect_unknown)
        finally:
            release_callback.set()
            if runner.is_alive():
                runner.join(5)

    def test_interrupt_reaps_worker_while_event_callback_is_blocked(self):
        callback_entered = threading.Event()
        release_callback = threading.Event()
        errors = []

        def on_event(event):
            if event.get("kind") == "blocked_event":
                callback_entered.set()
                release_callback.wait(5)

        runtime = _runtime("event-wait", on_event=on_event)

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-blocked-event-test")
        runner.start()
        try:
            self.assertTrue(callback_entered.wait(10))
            worker_pid = runtime.worker_pid
            started = time.monotonic()
            self.assertFalse(runtime.interrupt())
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertTrue(runtime.reaped)
            self.assertTrue(runtime.side_effect_unknown)
            self.assertIsNotNone(worker_pid)
            self.assertFalse(_pid_running(worker_pid))
            release_callback.set()
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertIsInstance(errors[0], WorkerTerminatedError)
            self.assertTrue(errors[0].side_effect_unknown)
        finally:
            release_callback.set()
            if runner.is_alive():
                runtime.interrupt()
                runner.join(5)

    def test_budget_settlement_hook_failure_cannot_skip_os_reap(self):
        callback_entered = threading.Event()
        errors = []

        def failed_settlement(_tokens):
            raise RuntimeError("settlement callback failed")

        def on_event(event):
            if event.get("kind") == "budget_reserved":
                callback_entered.set()

        budget = RequestAttemptBudget(2, 100, on_settle=failed_settlement)
        runtime = _runtime("budget-wait", child_budget=budget, on_event=on_event)

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-budget-revoke-test")
        runner.start()
        try:
            self.assertTrue(callback_entered.wait(10))
            worker_pid = runtime.worker_pid
            self.assertFalse(runtime.interrupt())
            self.assertTrue(runtime.reaped)
            self.assertTrue(runtime.side_effect_unknown)
            self.assertIsNotNone(worker_pid)
            self.assertFalse(_pid_running(worker_pid))
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertIsInstance(errors[0], WorkerTerminatedError)
            self.assertTrue(errors[0].side_effect_unknown)
        finally:
            if runner.is_alive():
                runtime.interrupt()
                runner.join(5)

    def test_monitor_treats_closed_process_handle_as_parent_reap(self):
        class ClosedProcess:
            def is_alive(self):
                raise ValueError("process handle is closed")

        class QuietConnection:
            def poll(self, _timeout):
                return False

        runtime = _runtime("wait")
        runtime._process = ClosedProcess()
        runtime._connection = QuietConnection()
        runtime._process_reaped = True
        runtime._process_tree_reaped = True
        runtime._process_closed = True
        runtime._forced = True
        runtime._fenced = True

        with self.assertRaises(WorkerTerminatedError):
            runtime._monitor()

    def test_surrogate_result_is_safely_encoded_and_reaped(self):
        runtime = _runtime("surrogate-result")

        result = runtime.run()

        self.assertEqual(result.summary, "invalid surrogate: ?")
        self.assertTrue(runtime.reaped)

    def test_oversized_terminal_frame_closes_ipc_and_reaps_worker(self):
        runtime = _runtime("oversized-result")

        with self.assertRaises(ProcessWorkerError):
            runtime.run()

        self.assertTrue(runtime.reaped)

    def test_force_termination_reaps_worker_and_descendant(self):
        started = threading.Event()
        events = []

        def on_event(event):
            events.append(dict(event))
            if event.get("kind") == "started":
                started.set()

        runtime = _runtime("tree", on_event=on_event)
        errors = []

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-worker-test")
        runner.start()
        try:
            self.assertTrue(started.wait(10), "spawned worker did not become ready")
            event = next(item for item in events if item.get("kind") == "started")
            child_pid = int(event["payload"]["pid"])
            self.assertTrue(_pid_running(child_pid))
            self.assertTrue(runtime.interrupt())
            runner.join(5)
            self.assertFalse(runner.is_alive(), "worker supervisor thread did not finish")
            self.assertTrue(errors)
            self.assertIsInstance(errors[0], WorkerTerminatedError)
            self.assertTrue(runtime.reaped)
            self.assertTrue(_wait_pid_dead(child_pid), "worker descendant survived termination")
        finally:
            if runner.is_alive():
                runtime.interrupt()
                runner.join(5)

    def test_successful_result_reaps_worker_descendant_before_return(self):
        started = threading.Event()
        events = []

        def on_event(event):
            events.append(dict(event))
            if event.get("kind") == "started":
                started.set()

        runtime = _runtime("tree-result", on_event=on_event)
        result = runtime.run()

        event = next(item for item in events if item.get("kind") == "started")
        child_pid = int(event["payload"]["pid"])
        self.assertEqual(result.summary, "tree finished")
        self.assertTrue(started.is_set())
        self.assertTrue(runtime.reaped)
        self.assertTrue(_wait_pid_dead(child_pid), "successful result left a descendant")

    def test_parent_process_exit_kills_worker_and_descendant(self):
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        owner = context.Process(
            target=run_nested_worker_owner, args=(send,), daemon=False)
        worker_pid = None
        child_pid = None
        owner.start()
        send.close()
        try:
            self.assertTrue(receive.poll(20), "nested worker did not report its PIDs")
            message = json.loads(receive.recv_bytes(1024 * 1024).decode("utf-8"))
            worker_pid = int(message["worker_pid"])
            child_pid = int(message["event"]["payload"]["pid"])
            self.assertTrue(_pid_running(worker_pid))
            self.assertTrue(_pid_running(child_pid))
            owner.terminate()
            owner.join(5)
            self.assertFalse(owner.is_alive())
            self.assertTrue(_wait_pid_dead(worker_pid, timeout=10),
                            "worker survived parent process death")
            self.assertTrue(_wait_pid_dead(child_pid, timeout=10),
                            "descendant survived parent process death")
        finally:
            if owner.is_alive():
                owner.terminate()
                owner.join(5)
            _kill_test_process_tree(worker_pid)
            _kill_test_process_tree(child_pid)
            receive.close()

    def test_parent_cancel_event_cooperatively_stops_worker_tree(self):
        cancel_event = threading.Event()
        started = threading.Event()
        events = []

        def on_event(event):
            events.append(dict(event))
            if event.get("kind") == "started":
                started.set()

        runtime = _runtime("tree", cancel_event=cancel_event, on_event=on_event)
        results = []
        errors = []

        def run_worker():
            try:
                results.append(runtime.run())
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-cooperative-cancel-test")
        runner.start()
        try:
            self.assertTrue(started.wait(10), "worker descendant did not start")
            event = next(item for item in events if item.get("kind") == "started")
            child_pid = int(event["payload"]["pid"])
            cancel_event.set()
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertFalse(errors)
            self.assertEqual(results[0].status, "cancelled")
            self.assertTrue(runtime.reaped)
            self.assertTrue(_wait_pid_dead(child_pid), "cancelled worker left a descendant")
        finally:
            if runner.is_alive():
                runtime.interrupt()
                runner.join(5)

    def test_interrupt_during_process_start_keeps_gate_closed(self):
        base_context = multiprocessing.get_context("spawn")
        start_entered = threading.Event()
        release_start = threading.Event()
        factory_entered = base_context.Event()
        errors = []
        interrupt_results = []

        original_start = multiprocessing.context.SpawnProcess.start

        def delayed_start(process):
            original_start(process)
            start_entered.set()
            release_start.wait(5)

        runtime = _runtime("mark", marker="unused.txt",
                           private_config=factory_entered)

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-start-race-test")
        with mock.patch(
                "multiprocessing.context.SpawnProcess.start",
                new=delayed_start):
            runner.start()
            try:
                self.assertTrue(start_entered.wait(10))

                def interrupt_worker():
                    interrupt_results.append(runtime.interrupt())

                interrupter = threading.Thread(
                    target=interrupt_worker, name="process-start-race-interrupt")
                interrupter.start()
                deadline = time.monotonic() + 5
                while not runtime._forced and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(runtime._forced)
                release_start.set()
                runner.join(10)
                interrupter.join(10)
                self.assertFalse(runner.is_alive())
                self.assertFalse(interrupter.is_alive())
                self.assertTrue(errors)
                self.assertIsInstance(errors[0], WorkerNotStartedError)
                self.assertTrue(interrupt_results[0])
                self.assertFalse(factory_entered.is_set())
                self.assertTrue(runtime.reaped)
                self.assertTrue(_wait_pid_dead(runtime.worker_pid))
            finally:
                release_start.set()
                if runner.is_alive():
                    runtime.interrupt()
                    runner.join(10)

    def test_cancel_during_parent_start_hook_keeps_gate_closed(self):
        cancel_event = threading.Event()
        hook_entered = threading.Event()
        release_hook = threading.Event()
        factory_entered = multiprocessing.get_context("spawn").Event()
        errors = []
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "factory-ran.txt"

            def on_start():
                hook_entered.set()
                release_hook.wait(5)

            runtime = _runtime(
                "mark", marker=str(marker), private_config=factory_entered,
                cancel_event=cancel_event, on_start=on_start)

            def run_worker():
                try:
                    runtime.run()
                except BaseException as exc:
                    errors.append(exc)

            runner = threading.Thread(target=run_worker, name="process-start-cancel-test")
            runner.start()
            try:
                self.assertTrue(hook_entered.wait(10))
                cancel_event.set()
                release_hook.set()
                runner.join(5)
                self.assertFalse(runner.is_alive())
                self.assertTrue(errors)
                self.assertIsInstance(errors[0], WorkerNotStartedError)
                self.assertFalse(factory_entered.is_set())
                self.assertFalse(marker.exists())
                self.assertTrue(runtime.reaped)
            finally:
                release_hook.set()
                if runner.is_alive():
                    runtime.interrupt()
                    runner.join(5)

    def test_fence_rejects_late_rpc_and_event(self):
        started = threading.Event()
        events = []
        rpc_calls = []
        budget = RequestAttemptBudget(2, None)

        def on_event(event):
            events.append(dict(event))
            if event.get("kind") == "started":
                started.set()

        runtime = _runtime(
            "late", child_budget=budget, on_event=on_event,
            on_rpc=lambda operation, payload: rpc_calls.append((operation, payload)) or {})
        errors = []

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-fence-test")
        runner.start()
        try:
            self.assertTrue(started.wait(10), "spawned worker did not become ready")
            runtime.fence()
            runner.join(5)
            self.assertFalse(runner.is_alive())
            self.assertEqual(rpc_calls, [])
            self.assertEqual(budget.attempts_used, 0)
            self.assertTrue(all(item.get("kind") != "late" for item in events))
            self.assertTrue(any(isinstance(exc, WorkerTerminatedError) for exc in errors))
            self.assertTrue(runtime.reaped)
        finally:
            if runner.is_alive():
                runtime.interrupt()
                runner.join(5)

    def test_factory_failure_is_classified_after_factory_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "factory-entered.txt"
            runtime = _runtime("factory-error", marker=str(marker))

            with self.assertRaises(WorkerCrashedError) as caught:
                runtime.run()

            self.assertEqual(marker.read_text(encoding="utf-8"), "factory entered")
            self.assertTrue(runtime.factory_started)
            self.assertFalse(caught.exception.not_started)
            self.assertTrue(runtime.reaped)

    def test_worker_crash_before_provider_request_is_reaped(self):
        runtime = _runtime("crash")

        with self.assertRaises(WorkerCrashedError):
            runtime.run()

        self.assertTrue(runtime.factory_started)
        self.assertTrue(runtime.reaped)

    def test_worker_crash_after_admitted_attempt_keeps_parent_charge(self):
        budget = RequestAttemptBudget(1, None)
        runtime = _runtime("crash-after-attempt", child_budget=budget)

        with self.assertRaises(WorkerCrashedError):
            runtime.run()

        self.assertEqual(budget.attempts_used, 1)
        self.assertTrue(runtime.reaped)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object is platform-specific")
    def test_interrupt_waits_for_job_attach_before_reaping(self):
        attach_entered = threading.Event()
        release_attach = threading.Event()
        interrupt_results = []
        errors = []

        class Job:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True
                return True

        job = Job()

        def attach(_pid):
            attach_entered.set()
            release_attach.wait(5)
            return job

        runtime = _runtime("wait")

        def run_worker():
            try:
                runtime.run()
            except BaseException as exc:
                errors.append(exc)

        runner = threading.Thread(target=run_worker, name="process-job-attach-race")
        with mock.patch(
                "oi_core.tasks.process_worker.WindowsProcessJob.attach_process",
                side_effect=attach):
            runner.start()
            try:
                self.assertTrue(attach_entered.wait(10))
                interrupter = threading.Thread(
                    target=lambda: interrupt_results.append(runtime.interrupt()),
                    name="process-job-attach-interrupt")
                interrupter.start()
                deadline = time.monotonic() + 5
                while not runtime._forced and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(runtime._forced)
                self.assertFalse(runtime.reaped)
                release_attach.set()
                runner.join(10)
                interrupter.join(10)
                self.assertFalse(runner.is_alive())
                self.assertFalse(interrupter.is_alive())
                self.assertIsInstance(errors[0], WorkerNotStartedError)
                self.assertTrue(interrupt_results[0])
                self.assertTrue(job.closed)
                self.assertTrue(runtime.reaped)
                self.assertTrue(_wait_pid_dead(runtime.worker_pid))
            finally:
                release_attach.set()
                if runner.is_alive():
                    runtime.interrupt()
                    runner.join(10)

    @unittest.skipUnless(os.name == "nt", "Windows Job Object is platform-specific")
    def test_parent_cancel_before_job_attach_skips_stale_pid_attachment(self):
        cancel_event = threading.Event()
        runtime = _runtime("wait", cancel_event=cancel_event)
        original_start = multiprocessing.context.SpawnProcess.start

        def start_then_cancel(process):
            original_start(process)
            cancel_event.set()

        with mock.patch("multiprocessing.context.SpawnProcess.start",
                        new=start_then_cancel), \
                mock.patch(
                    "oi_core.tasks.process_worker.WindowsProcessJob.attach_process") as attach:
            with self.assertRaises(WorkerNotStartedError):
                runtime.run()

        attach.assert_not_called()
        self.assertTrue(runtime.reaped)
        self.assertTrue(_wait_pid_dead(runtime.worker_pid))

    @unittest.skipUnless(os.name == "nt", "Windows Job Object is platform-specific")
    def test_job_attach_failure_never_releases_the_start_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "factory-ran.txt"
            base_context = multiprocessing.get_context("spawn")
            gate_opened = base_context.Event()
            runtime = _runtime("mark", marker=str(marker))

            class ObservedContext:
                def __init__(self):
                    self.event_count = 0

                def Pipe(self, *args, **kwargs):
                    return base_context.Pipe(*args, **kwargs)

                def Event(self):
                    self.event_count += 1
                    event = base_context.Event()
                    if self.event_count == 1:
                        return ObservedGate(event, gate_opened)
                    return event

                def Process(self, *args, **kwargs):
                    return base_context.Process(*args, **kwargs)

            with mock.patch(
                    "oi_core.tasks.process_worker.multiprocessing.get_context",
                    return_value=ObservedContext()), \
                    mock.patch(
                        "oi_core.tasks.process_worker.WindowsProcessJob.attach_process",
                        return_value=None):
                with self.assertRaises(WorkerNotStartedError):
                    runtime.run()

            self.assertFalse(gate_opened.is_set())
            self.assertFalse(marker.exists())
            self.assertTrue(runtime.reaped)


if __name__ == "__main__":
    unittest.main()
