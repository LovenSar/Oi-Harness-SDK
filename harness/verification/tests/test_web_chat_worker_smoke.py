from __future__ import annotations

import json
import subprocess
import threading
import time
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from harness.tools import cli as web_cli
from harness.tools.cli import build_parser
from harness.tools.web_chat import server as web_server, worker_smoke
from harness.tools.web_chat.server import WorkerSmokeLifecycle


def _run_to_completion(smoke: worker_smoke.WorkerSmoke) -> dict:
    state = smoke.start()
    assert state["state"] == "running"
    reader_done = threading.Event()
    inconsistent = []

    def read_snapshots():
        while not reader_done.is_set():
            snapshot = smoke.snapshot()
            workers = snapshot["workers"]
            if (len(workers) != 5
                    or (snapshot["state"] == "completed"
                        and any(row["state"] != "completed" for row in workers))
                    or (snapshot["state"] == "running"
                        and not any(row["state"] == "running" for row in workers))):
                inconsistent.append(snapshot)
                return

    reader = threading.Thread(target=read_snapshots, daemon=True)
    reader.start()
    deadline = time.monotonic() + 12
    try:
        while state["state"] == "running" and time.monotonic() < deadline:
            state = smoke.poll()
            if state["state"] == "running":
                time.sleep(0.005)
    finally:
        reader_done.set()
        reader.join(timeout=2)
    assert state["state"] == "completed", state
    assert not inconsistent
    return state


@pytest.mark.parametrize(("arguments", "expected"), [
    ([], False),
    (["--worker-smoke"], True),
    (["--no-worker-smoke"], False),
])
def test_cli_worker_smoke_flag_is_opt_in(arguments, expected):
    assert build_parser().parse_args(arguments).worker_smoke is expected


class _ServerStub:
    def __init__(self, *, interrupt=False):
        self.interrupt = interrupt
        self.close_calls = 0

    def serve_forever(self):
        if self.interrupt:
            raise KeyboardInterrupt

    def server_close(self):
        self.close_calls += 1

    def shutdown(self):
        pass


class _LifecycleHandle:
    def __init__(self):
        self.snapshot = lambda: {"source": "worker_smoke", "state": "running"}
        self.close_calls = 0

    def close(self):
        self.close_calls += 1


class _CliManagerStub:
    def __init__(self):
        self.sessions_dir = Path("synthetic-sessions")
        self.active = SimpleNamespace(
            adapter=SimpleNamespace(model="synthetic-model"),
            session_id="synthetic-session",
        )
        self.active_id = "synthetic-session"
        self.close_calls = 0

    def close_all(self):
        self.close_calls += 1


def _prepare_cli_run(monkeypatch, arguments, *, interrupt=False, serve_error=None):
    monkeypatch.setattr(web_cli, "_load_local_env", lambda: None)
    args = web_cli.build_parser().parse_args(["--no-browser", *arguments])
    owned = _LifecycleHandle()
    unrelated = _LifecycleHandle()
    lifecycle_start = Mock(return_value=owned)
    monkeypatch.setattr(
        web_server.WorkerSmokeLifecycle, "start", staticmethod(lifecycle_start),
    )
    manager = _CliManagerStub()
    session_manager_module = __import__(
        "harness.tools.web_chat.sessions", fromlist=["SessionManager"],
    )
    monkeypatch.setattr(
        session_manager_module, "SessionManager",
        lambda *args, **kwargs: manager,
    )
    monkeypatch.setattr(web_cli, "read_lock", lambda port: None)
    monkeypatch.setattr(web_cli, "check_dependencies", lambda **kwargs: [])
    monkeypatch.setattr(web_cli, "port_free", lambda host, port: True)
    monkeypatch.setattr(web_cli, "write_lock", lambda port: None)
    monkeypatch.setattr(web_cli, "release_lock", lambda *args, **kwargs: None)
    monkeypatch.setattr(web_cli.atexit, "register", lambda *args, **kwargs: None)
    captured = {}
    server_stub = _ServerStub()

    def serve_stub(manager, host, port, **kwargs):
        captured.update(kwargs)
        if serve_error is not None:
            raise serve_error
        return server_stub

    monkeypatch.setattr(web_server, "serve", serve_stub)

    class ThreadStub:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            if interrupt:
                raise KeyboardInterrupt

        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass

    monkeypatch.setattr(web_cli.threading, "Thread", ThreadStub)
    monkeypatch.setattr(web_cli, "_install_signal_handlers", lambda event: event.set())
    return args, captured, owned, unrelated, lifecycle_start, manager, server_stub


def test_cli_run_default_does_not_start_worker_smoke(monkeypatch):
    args, captured, owned, unrelated, lifecycle_start, _, _ = _prepare_cli_run(
        monkeypatch, [],
    )

    assert web_cli.run(args) == 0
    lifecycle_start.assert_not_called()
    assert captured["worker_status_source"] is None
    assert owned.close_calls == unrelated.close_calls == 0


def test_cli_run_worker_smoke_injects_and_closes_its_lifecycle(monkeypatch):
    args, captured, owned, unrelated, lifecycle_start, _, _ = _prepare_cli_run(
        monkeypatch, ["--worker-smoke"],
    )

    assert web_cli.run(args) == 0
    lifecycle_start.assert_called_once_with()
    assert captured["worker_status_source"] is owned.snapshot
    assert owned.close_calls == 1
    assert unrelated.close_calls == 0


def test_cli_run_keyboard_interrupt_closes_only_its_lifecycle(monkeypatch):
    args, _, owned, unrelated, lifecycle_start, _, _ = _prepare_cli_run(
        monkeypatch, ["--worker-smoke"], interrupt=True,
    )

    assert web_cli.run(args) == 0
    lifecycle_start.assert_called_once_with()
    assert owned.close_calls == 1
    assert unrelated.close_calls == 0


def test_cli_run_serve_start_failure_closes_only_its_lifecycle(monkeypatch):
    args, captured, owned, unrelated, lifecycle_start, _, _ = _prepare_cli_run(
        monkeypatch, ["--worker-smoke"], serve_error=RuntimeError("synthetic serve error"),
    )

    with pytest.raises(RuntimeError, match="synthetic serve error"):
        web_cli.run(args)
    lifecycle_start.assert_called_once_with()
    assert captured["worker_status_source"] is owned.snapshot
    assert owned.close_calls == 1
    assert unrelated.close_calls == 0


def _prepare_server_main(monkeypatch, arguments, *, interrupt=False, serve_error=None):
    monkeypatch.setattr(web_cli, "_load_local_env", lambda: None)
    monkeypatch.setattr(web_server.sys, "argv", ["web-chat", *arguments])
    session = SimpleNamespace(
        adapter=SimpleNamespace(model="synthetic-model", base_url="http://synthetic"),
        workspace=Path("synthetic-workspace"),
        journal_dir=Path("synthetic-journal"),
        capabilities=None,
    )
    monkeypatch.setattr(web_server, "ChatSession", lambda *args, **kwargs: session)
    owned = _LifecycleHandle()
    unrelated = _LifecycleHandle()
    lifecycle_start = Mock(return_value=owned)
    monkeypatch.setattr(
        web_server.WorkerSmokeLifecycle, "start", staticmethod(lifecycle_start),
    )
    captured = {}
    server_stub = _ServerStub(interrupt=interrupt)

    def serve_stub(session_arg, host, port, **kwargs):
        captured.update(kwargs)
        if serve_error is not None:
            raise serve_error
        return server_stub

    monkeypatch.setattr(web_server, "serve", serve_stub)
    return captured, owned, unrelated, lifecycle_start, server_stub


@pytest.mark.parametrize("arguments", [[], ["--no-worker-smoke"]])
def test_server_main_default_and_no_worker_smoke_do_not_start_fixture(
        monkeypatch, arguments):
    captured, owned, unrelated, lifecycle_start, _ = _prepare_server_main(
        monkeypatch, arguments,
    )

    web_server.main()
    lifecycle_start.assert_not_called()
    assert captured["worker_status_source"] is None
    assert owned.close_calls == unrelated.close_calls == 0


def test_server_main_worker_smoke_injects_same_snapshot_and_closes_on_serve_error(
        monkeypatch):
    captured, owned, unrelated, lifecycle_start, _ = _prepare_server_main(
        monkeypatch, ["--worker-smoke"],
        serve_error=RuntimeError("synthetic serve error"),
    )

    with pytest.raises(RuntimeError, match="synthetic serve error"):
        web_server.main()
    lifecycle_start.assert_called_once_with()
    assert captured["worker_status_source"] is owned.snapshot
    assert owned.close_calls == 1
    assert unrelated.close_calls == 0


def test_server_main_keyboard_interrupt_closes_only_its_lifecycle(monkeypatch):
    _, owned, unrelated, lifecycle_start, server_stub = _prepare_server_main(
        monkeypatch, ["--worker-smoke"], interrupt=True,
    )

    web_server.main()
    lifecycle_start.assert_called_once_with()
    assert server_stub.close_calls == 1
    assert owned.close_calls == 1
    assert unrelated.close_calls == 0


class _LifecycleFixture:
    def __init__(self, states):
        self.states = iter(states)
        self.state = "idle"
        self.poll_calls = 0
        self.snapshot_calls = 0
        self.close_calls = 0
        self.terminal = threading.Event()

    def start(self):
        self.state = "running"
        return {"source": "worker_smoke", "state": self.state,
                "run_dir": "synthetic-run-dir"}

    def poll(self):
        self.poll_calls += 1
        self.state = next(self.states)
        if self.state in {"completed", "failed", "cancelled", "timed_out"}:
            self.terminal.set()
        return {"source": "worker_smoke", "state": self.state}

    def snapshot(self):
        self.snapshot_calls += 1
        return {"source": "worker_smoke", "state": self.state, "workers": []}

    def close(self):
        self.close_calls += 1


def test_lifecycle_polls_to_terminal_and_closes_only_its_own_instance(capsys):
    owned = _LifecycleFixture(["running", "running", "completed"])
    unrelated = _LifecycleFixture(["running"])
    lifecycle = WorkerSmokeLifecycle.start(
        smoke_factory=lambda: owned, poll_interval=0.01,
    )
    try:
        assert owned.terminal.wait(timeout=2)
        snapshot = lifecycle.snapshot()
        assert snapshot["source"] == "worker_smoke"
        assert snapshot["state"] == "completed"
        assert owned.snapshot_calls == 1
        assert owned.poll_calls >= 3
        assert unrelated.close_calls == 0
        output = capsys.readouterr().out
        assert "run_dir=synthetic-run-dir" in output
        assert "证据保留" in output
    finally:
        lifecycle.close()
        lifecycle.close()
    assert owned.close_calls == 1
    assert unrelated.close_calls == 0


def test_lifecycle_closes_fixture_after_partial_start_failure():
    class PartialFixture(_LifecycleFixture):
        def start(self):
            raise RuntimeError("synthetic partial startup")

    owned = PartialFixture([])
    with pytest.raises(RuntimeError, match="synthetic partial startup"):
        WorkerSmokeLifecycle.start(smoke_factory=lambda: owned, poll_interval=0.01)
    assert owned.close_calls == 1


def test_lifecycle_reports_terminal_start_state_without_starting_monitor(capsys):
    class TerminalStartFixture(_LifecycleFixture):
        def start(self):
            self.state = "failed"
            return {"source": "worker_smoke", "state": self.state,
                    "run_dir": "synthetic-run-dir"}

    owned = TerminalStartFixture([])
    lifecycle = WorkerSmokeLifecycle.start(smoke_factory=lambda: owned)
    try:
        assert lifecycle._thread is None
        assert owned.poll_calls == 0
        output = capsys.readouterr().out
        assert "state=failed；run_dir=synthetic-run-dir" in output
        assert "已启动" not in output
        assert "证据保留" in output
    finally:
        lifecycle.close()


def test_five_real_workers_validate_isolated_receipts_and_generations():
    first = worker_smoke.WorkerSmoke(timeout_seconds=10)
    second = worker_smoke.WorkerSmoke(timeout_seconds=10)
    try:
        first_state = _run_to_completion(first)
        second_state = _run_to_completion(second)

        assert first_state["source"] == second_state["source"] == "worker_smoke"
        assert first_state["generation_id"] != second_state["generation_id"]
        assert first_state["run_dir"] != second_state["run_dir"]

        all_session_ids = set()
        all_intent_ids = set()
        for state in (first_state, second_state):
            workers = state["workers"]
            assert [item["worker_id"] for item in workers] == list(worker_smoke.WORKER_IDS)
            assert [item["mode"] for item in workers] == [
                "synthetic_execution", "synthetic_execution", "synthetic_execution",
                "synthetic_backup", "synthetic_backup",
            ]
            assert all(item["state"] == "completed" and item["verified"] for item in workers)
            assert len({item["pid"] for item in workers}) == 5
            assert all(item["model_calls"] == 2 and item["tool_calls"] == 1 for item in workers)
            assert all(item["context_tokens"] is None for item in workers)

            receipts = []
            for item in workers:
                path = Path(state["run_dir"]) / item["evidence_path"]
                receipt = json.loads(path.read_text(encoding="utf-8"))
                receipts.append(receipt)
                marker = receipt["markers"]["user"]
                assert receipt["source"] == "worker_smoke"
                assert receipt["generation_id"] == state["generation_id"]
                assert receipt["worker_id"] == item["worker_id"]
                assert receipt["pid"] == item["pid"]
                assert receipt["cwd"] == str(
                    (Path(state["run_dir"]) / item["worker_id"]).resolve()
                )
                assert receipt["markers"] == {
                    "user": marker,
                    "tool": f"tool:{marker}",
                    "assistant": f"assistant:{marker}|tool:{marker}",
                }
                assert receipt["tool_call_ids"] == [worker_smoke.CALL_ID]
                assert receipt["tool_result_call_ids"] == [worker_smoke.CALL_ID]
                assert receipt["counts"] == {"model": 2, "tool": 1}
                assert receipt["token_usage"]["input"] is None
                assert receipt["token_usage"]["output"] is None
                all_session_ids.add(receipt["session_id"])
                all_intent_ids.add(receipt["intent_id"])

            intervals = [
                (row["timings"]["runtime_started_monotonic_ns"],
                 row["timings"]["runtime_finished_monotonic_ns"])
                for row in receipts
            ]
            assert max(start for start, _ in intervals) < min(end for _, end in intervals)
            assert len({row["session_id"] for row in receipts}) == 5
            assert len({row["intent_id"] for row in receipts}) == 5
        assert len(all_session_ids) == 10
        assert len(all_intent_ids) == 10
    finally:
        first.close()
        second.close()


class _FakeProcess:
    _next_pid = 50000

    def __init__(self, returncode: int | None = None):
        type(self)._next_pid += 1
        self.pid = type(self)._next_pid
        self.returncode = returncode
        self.stdin = StringIO()
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fixed-smoke-process", timeout)
        return self.returncode


def test_process_failure_and_close_are_scoped_to_owned_handles(monkeypatch):
    captured_envs = []

    def normal_popen(*args, **kwargs):
        captured_envs.append(dict(kwargs["env"]))
        return _FakeProcess()

    monkeypatch.setattr(worker_smoke.subprocess, "Popen", normal_popen)
    independent = worker_smoke.WorkerSmoke()
    independent.start()
    assert all(item["state"] == "running" for item in independent.snapshot()["workers"])
    assert all("PYTHONPATH" not in env and "OPENAI_API_KEY" not in env
               and "ANTHROPIC_API_KEY" not in env for env in captured_envs)

    launch_count = 0

    def fail_third_launch(*args, **kwargs):
        nonlocal launch_count
        launch_count += 1
        if launch_count == 3:
            raise OSError("synthetic launch failure")
        return _FakeProcess()

    monkeypatch.setattr(worker_smoke.subprocess, "Popen", fail_third_launch)
    partial = worker_smoke.WorkerSmoke()
    partial_state = partial.start()
    assert partial_state["state"] == "failed"
    assert [row["state"] for row in partial_state["workers"]] == [
        "cancelled", "cancelled", "failed", "not_started", "not_started",
    ]
    assert all(row["state"] == "running" for row in independent.snapshot()["workers"])

    partial.close()
    assert [row["state"] for row in partial.snapshot()["workers"]] == [
        "cancelled", "cancelled", "failed", "not_started", "not_started",
    ]
    assert all(row["state"] == "running" for row in independent.snapshot()["workers"])
    independent.close()
    assert all(row["state"] == "cancelled" for row in independent.snapshot()["workers"])


def test_child_exit_is_attributed_to_its_slot(monkeypatch):
    processes = {}

    def one_child_fails(*args, **kwargs):
        worker_id = Path(kwargs["cwd"]).name
        process = _FakeProcess(returncode=23 if worker_id == "worker-4" else None)
        processes[worker_id] = process
        return process

    monkeypatch.setattr(worker_smoke.subprocess, "Popen", one_child_fails)
    smoke = worker_smoke.WorkerSmoke()
    try:
        smoke.start()
        state = smoke.poll()
        assert state["workers"][3]["state"] == "failed"
        assert state["workers"][3]["exit_code"] == 23
        assert all(row["state"] == "running" for index, row in enumerate(state["workers"])
                   if index != 3)
        assert not any(processes[name].terminated for name in worker_smoke.WORKER_IDS
                       if name != "worker-4")
    finally:
        smoke.close()


def test_timeout_reclaims_only_the_five_owned_processes(monkeypatch):
    clock = _FakeClock()
    processes = []

    def never_finishes(*args, **kwargs):
        process = _FakeProcess()
        processes.append(process)
        return process

    monkeypatch.setattr(worker_smoke.subprocess, "Popen", never_finishes)
    monkeypatch.setattr(worker_smoke.time, "monotonic", clock)
    smoke = worker_smoke.WorkerSmoke(timeout_seconds=1)
    smoke.start()
    clock.advance(2)
    state = smoke.poll()
    assert state["state"] == "timed_out"
    assert all(row["state"] == "timed_out" and not row["alive"]
               for row in state["workers"])
    assert len(processes) == 5
    assert all(process.terminated for process in processes)
    smoke.close()


class _FakeClock:
    def __init__(self, now: float = 0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_progress_schedule_uses_instruction_phase_and_distinct_evidence():
    clock = _FakeClock(10)
    execution = worker_smoke.ProgressInstruction(
        "task-a", {"launch": (1, 2, 4), "tool": (5, 8)}
    )
    backup = worker_smoke.ProgressInstruction(
        "task-b", {"launch": (3, 6), "tool": (7, 9)}
    )
    first = worker_smoke.ProgressMonitor(execution, clock=clock)
    second = worker_smoke.ProgressMonitor(backup, clock=clock)

    a = first.observe(1, "launch", 1, "same-work", observed_at=clock())
    b = second.observe(1, "launch", 1, "same-work", observed_at=clock())
    assert a.next_check_at == 11
    assert b.next_check_at == 13

    first.note_no_observation()
    assert first.view.consecutive_repeats == 0
    duplicate_read = first.observe(1, "launch", 1, "same-work", observed_at=clock())
    assert duplicate_read.last_kind == "duplicate_read"
    assert duplicate_read.consecutive_repeats == 0

    clock.advance(1)
    repeated = first.observe(2, "launch", 1, "same-work", observed_at=clock())
    assert repeated.last_kind == "repeat"
    assert repeated.consecutive_repeats == 1
    assert repeated.next_check_at == 13

    clock.advance(2)
    repeated_again = first.observe(3, "launch", 1, "same-work", observed_at=clock())
    assert repeated_again.consecutive_repeats == 2
    assert repeated_again.next_check_at == 17

    clock.advance(1)
    growth = first.observe(4, "launch", 4, "same-work", observed_at=clock())
    assert growth.last_kind == "progress"
    assert growth.consecutive_repeats == 0
    assert growth.next_check_at == 15

    phase_change = first.observe(5, "tool", 5, "tool-started", observed_at=clock())
    assert phase_change.last_kind == "progress"
    assert phase_change.consecutive_repeats == 0
    assert phase_change.next_check_at == 19


def test_snapshot_is_read_only_and_contains_five_slots():
    smoke = worker_smoke.WorkerSmoke()
    before = smoke.snapshot()
    again = smoke.snapshot()
    assert before == again
    assert before["source"] == "worker_smoke"
    assert [row["worker_id"] for row in before["workers"]] == list(worker_smoke.WORKER_IDS)
    assert all(row["state"] == "idle" for row in before["workers"])
    smoke.close()
    with pytest.raises(RuntimeError):
        smoke.start()
