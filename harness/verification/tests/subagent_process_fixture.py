"""Importable factories used by spawn-based process worker tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


def _result(summary: str, *, status: str = "completed", attempts: int = 0,
            tokens: int = 0, run_id: str = "spawn-test-run"):
    return SimpleNamespace(
        status=status,
        messages=[{"role": "assistant", "content": summary}] if summary else [],
        turns=1,
        tool_calls=(),
        run_id=run_id,
        request_attempts=attempts,
        max_request_attempts=None,
        max_model_tokens=None,
        accounted_model_tokens=tokens,
        input_tokens=tokens,
        output_tokens=0,
        usage_complete=True,
    )


class _FixtureRuntime:
    def __init__(self, run):
        self._run = run

    def run(self):
        return self._run()


class ObservedGate:
    """Pickle-safe gate proxy used to observe parent-side release attempts."""

    def __init__(self, event, opened):
        self._event = event
        self._opened = opened

    def wait(self, timeout=None):
        return self._event.wait(timeout)

    def set(self):
        self._opened.set()
        self._event.set()


class _FakeLocalAgent:
    LLM_MAX_TOKENS = 4096

    def __init__(self, response: str, *, barrier=None, failing_task: str = "") -> None:
        self.response = response
        self.barrier = barrier
        self.failing_task = failing_task

    def process_worker_descriptor(self):
        return {
            "factory": "subagent_process_fixture:build_local_agent",
            "config": {"response": self.response,
                       "failing_task": self.failing_task},
            "private_config": self.barrier,
        }

    def begin_model_usage(self):
        return None

    def model_usage_snapshot(self):
        return {}

    def llm(self, messages, max_tokens=None, cancel_event=None,
            attempt_guard=None, deadline=None):
        if callable(attempt_guard) and not attempt_guard():
            return "", RuntimeError("attempt rejected")
        if cancel_event is not None and cancel_event.is_set():
            return "", RuntimeError("cancelled")
        task = next((str(message.get("content") or "")
                     for message in reversed(messages)
                     if message.get("role") == "user"), "")
        if self.barrier is not None:
            self.barrier.wait(timeout=15)
        if task == self.failing_task:
            raise RuntimeError("child failed on purpose")
        return self.response.replace("{task}", task), None


def build_local_agent(config, private_config):
    return _FakeLocalAgent(
        str(config.get("response") or "local child result"),
        barrier=private_config,
        failing_task=str(config.get("failing_task") or ""))


def build(payload, private_config, channel, cancel_event):
    operation = str(payload.get("operation") or "result")
    if operation == "factory-error":
        marker = payload.get("marker")
        if marker:
            Path(marker).write_text("factory entered", encoding="utf-8")
        raise RuntimeError("factory failed")
    if operation == "mark":
        def run_mark():
            if callable(getattr(private_config, "set", None)):
                private_config.set()
            Path(payload["marker"]).write_text("worker ran", encoding="utf-8")
            return _result("marked")
        return _FixtureRuntime(run_mark)
    if operation == "echo":
        def run_echo():
            reply = channel.request("echo", {"value": payload.get("value", "")})
            return _result(str(reply.get("value") or ""))
        return _FixtureRuntime(run_echo)
    if operation == "budget":
        def run_budget():
            begun = channel.request("budget_begin", {})
            if not begun.get("accepted"):
                return _result("", status="budget_exceeded")
            request_id = begun["request_id"]
            admitted = channel.request(
                "budget_attempt", {"token_reservation": 25,
                                   "request_id": request_id})
            if not admitted.get("accepted"):
                return _result("", status="budget_exceeded")
            channel.request("budget_settle", {"tokens": 20,
                                                "request_id": request_id})
            return _result("budgeted", attempts=1, tokens=20)
        return _FixtureRuntime(run_budget)
    if operation == "budget-wait":
        def run_budget_wait():
            begun = channel.request("budget_begin", {})
            if not begun.get("accepted"):
                return _result("", status="budget_exceeded")
            request_id = begun["request_id"]
            admitted = channel.request(
                "budget_attempt", {"token_reservation": 25,
                                   "request_id": request_id})
            if not admitted.get("accepted"):
                return _result("", status="budget_exceeded")
            channel.emit({"kind": "budget_reserved"})
            cancel_event.wait(120)
            return _result("cancelled", status="cancelled")
        return _FixtureRuntime(run_budget_wait)
    if operation == "budget-denied":
        def run_budget_denied():
            begun = channel.request("budget_begin", {})
            admitted = channel.request(
                "budget_attempt", {"token_reservation": 0,
                                   "request_id": begun.get("request_id")})
            status = "budget_exceeded" if not admitted.get("accepted") else "unexpected"
            return _result(status, status=status)
        return _FixtureRuntime(run_budget_denied)
    if operation == "stale-budget-settle":
        def run_stale_budget_settle():
            first = channel.request("budget_begin", {})
            channel.request("budget_attempt", {
                "token_reservation": 0, "request_id": first["request_id"]})
            channel.request("budget_settle", {
                "tokens": 0, "request_id": first["request_id"]})
            channel.request("budget_begin", {})
            channel.request("budget_settle", {
                "tokens": 40, "request_id": first["request_id"]})
            return _result("unexpected stale settlement")
        return _FixtureRuntime(run_stale_budget_settle)
    if operation == "tool-failure":
        def run_tool_failure():
            channel.request("tool", {})
            return _result("unexpected tool success")
        return _FixtureRuntime(run_tool_failure)
    if operation == "crash":
        return _FixtureRuntime(lambda: os._exit(17))
    if operation == "crash-after-attempt":
        def run_crash_after_attempt():
            begun = channel.request("budget_begin", {})
            admitted = channel.request(
                "budget_attempt", {"token_reservation": 0,
                                   "request_id": begun.get("request_id")})
            if admitted.get("accepted"):
                os._exit(17)
            return _result("budget_exceeded", status="budget_exceeded")
        return _FixtureRuntime(run_crash_after_attempt)
    if operation == "tree":
        def run_tree():
            script = "import time; time.sleep(120)"
            child = subprocess.Popen(
                [sys.executable, "-c", script],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            channel.emit({"kind": "started", "payload": {"pid": child.pid}})
            cancel_event.wait(120)
            return _result("cancelled", status="cancelled")
        return _FixtureRuntime(run_tree)
    if operation == "tree-result":
        def run_tree_result():
            script = "import time; time.sleep(120)"
            child = subprocess.Popen(
                [sys.executable, "-c", script],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            channel.emit({"kind": "started", "payload": {"pid": child.pid}})
            return _result("tree finished")
        return _FixtureRuntime(run_tree_result)
    if operation == "wait":
        def run_wait():
            channel.emit({"kind": "started", "payload": {}})
            cancel_event.wait(120)
            return _result("cancelled", status="cancelled")
        return _FixtureRuntime(run_wait)
    if operation == "event-wait":
        def run_event_wait():
            channel.emit({"kind": "blocked_event"})
            cancel_event.wait(120)
            return _result("cancelled", status="cancelled")
        return _FixtureRuntime(run_event_wait)
    if operation == "surrogate-result":
        return _FixtureRuntime(lambda: _result("invalid surrogate: \ud800"))
    if operation == "oversized-result":
        return _FixtureRuntime(lambda: _result(
            "oversized", run_id="r" * (9 * 1024 * 1024)))
    if operation == "late":
        def run_late():
            channel.emit({"kind": "started", "payload": {}})
            cancel_event.wait(120)
            try:
                channel.request("late_rpc", {"text": "stale"})
            except Exception:
                pass
            channel.emit({"kind": "late", "payload": {"text": "stale"}})
            return _result("late result")
        return _FixtureRuntime(run_late)
    return _FixtureRuntime(lambda: _result("spawned"))


def run_nested_worker_owner(result_pipe):
    """Run a hanging worker so a test can simulate abrupt parent death."""
    test_dir = str(Path(__file__).resolve().parent)
    if test_dir not in sys.path:
        sys.path.insert(0, test_dir)
    import threading
    from oi_core.budget import RequestAttemptBudget
    from oi_core.tasks.process_worker import ProcessWorkerRuntime, ProcessWorkerSpec

    spec = ProcessWorkerSpec(
        factory="subagent_process_fixture:build",
        child_id="watchdog-child",
        parent_run_id="watchdog-parent",
        generation="watchdog-generation",
        payload={"operation": "tree"},
    )
    runtime_ref = {}

    def publish(event):
        result_pipe.send_bytes(json.dumps({
            "worker_pid": runtime_ref["runtime"].worker_pid,
            "event": dict(event),
        }).encode("utf-8"))

    runtime = ProcessWorkerRuntime(
        spec,
        cancel_event=threading.Event(),
        child_budget=RequestAttemptBudget(None, None),
        on_rpc=lambda _operation, _payload: {},
        on_event=publish,
    )
    runtime_ref["runtime"] = runtime
    runtime.run()
