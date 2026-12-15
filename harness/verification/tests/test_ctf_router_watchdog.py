from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

from adapters.ctf.ctf_router.watchdog import (
    RouterWatchdog, WatchdogSpec, pid_alive,
)


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeProcess:
    def __init__(self, pid: int):
        self.pid = int(pid)
        self.returncode = None

    def poll(self):
        return self.returncode


class FakePopen:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.processes: list[FakeProcess] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        process = FakeProcess(900 + len(self.processes))
        self.processes.append(process)
        return process


def _spec(tmp_path, **overrides):
    values = {
        "argv": ["router", "--status", "status.json"],
        "cwd": str(tmp_path),
        "status_path": str(tmp_path / "router_status.json"),
        "state_path": str(tmp_path / "watchdog_state.json"),
        "log_path": str(tmp_path / "router.log"),
        "stop_path": str(tmp_path / "watchdog.stop"),
        "stale_seconds": 10.0,
        "poll_seconds": 0.0,
        "startup_grace_seconds": 0.0,
        "max_restarts": 3,
        "restart_backoff_seconds": 0.0,
    }
    values.update(overrides)
    return WatchdogSpec.from_mapping(values)


def _write_status(path, *, pid=111, age=0.0, now=1_000.0, **extra):
    payload = {
        "schema": 1, "pid": pid, "tick": 7,
        "updated_ts": float(now) - float(age),
        "workers": [], "challenges": [],
    }
    payload.update(extra)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_watchdog_restarts_a_stale_live_router(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    popen = FakePopen()
    terminated = []
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path), popen_factory=popen,
        pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: terminated.append(int(pid)) or True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=1) == 0

    assert terminated == [111]
    assert len(popen.calls) == 1
    assert popen.calls[0][0] == "router"
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["last_action"] == "restart:router_status_stale"
    assert state["restarts"] == 1


def test_watchdog_does_not_kill_a_live_child_that_has_not_published_status(
        tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    popen = FakePopen()
    terminated = []
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path, startup_grace_seconds=0.0), popen_factory=popen,
        pid_check=lambda pid: int(pid) == 900,
        terminate=lambda pid: terminated.append(int(pid)) or True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    watchdog.run(max_cycles=2)
    assert len(popen.calls) == 1
    clock.advance(46)
    watchdog.run(max_cycles=1)

    assert terminated == []
    assert len(popen.calls) == 1
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["last_action"] == "startup_grace"


def test_watchdog_leaves_a_fresh_router_and_workers_alone(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=0,
                  workers=[{"worker_id": "worker-1", "state": "running",
                            "pid": 222}])
    popen = FakePopen()
    terminated = []
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path), popen_factory=popen,
        pid_check=lambda pid: int(pid) in {111, 222},
        terminate=lambda pid: terminated.append(int(pid)) or True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=1) == 0

    assert popen.calls == []
    assert terminated == []
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["healthy"] is True
    assert state["last_action"] == "healthy"


def test_watchdog_waits_after_router_finishes_until_stopped(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=0, task_finished=True)
    popen = FakePopen()
    clock = FakeClock()
    waits = []
    spec = _spec(tmp_path, poll_seconds=1.0)

    def wait(seconds):
        waits.append(seconds)
        clock.advance(seconds)
        if len(waits) == 3:
            spec.stop_path.write_text("stop", encoding="utf-8")

    watchdog = RouterWatchdog(
        spec, popen_factory=popen,
        pid_check=lambda pid: True, terminate=lambda pid: True,
        clock=clock, sleep=wait)

    assert watchdog.run(max_cycles=5) == 0
    assert len(waits) == 3
    assert popen.calls == []
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["last_action"] == "stop_requested"


def test_finished_router_is_not_restarted_if_status_temporarily_disappears(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=0, stopped=True)
    spec = _spec(tmp_path, poll_seconds=1.0)
    clock = FakeClock()
    popen = FakePopen()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock.advance(seconds)
        if len(waits) == 1:
            status.unlink()
        if len(waits) == 3:
            spec.stop_path.write_text("stop", encoding="utf-8")

    watchdog = RouterWatchdog(
        spec, popen_factory=popen, pid_check=lambda pid: False,
        terminate=lambda pid: True, clock=clock, sleep=wait)

    assert watchdog.run(max_cycles=5) == 0
    assert len(waits) == 3
    assert popen.calls == []


def test_watchdog_resumes_supervision_when_finished_router_becomes_active(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=0, task_finished=True)
    spec = _spec(tmp_path, poll_seconds=1.0)
    clock = FakeClock()
    popen = FakePopen()
    actions = []

    def wait(seconds):
        state = json.loads(spec.state_path.read_text(encoding="utf-8"))
        actions.append(state["last_action"])
        clock.advance(seconds)
        if len(actions) == 1:
            _write_status(status, pid=111, now=clock(), task_finished=False)
        if len(actions) == 2:
            spec.stop_path.write_text("stop", encoding="utf-8")

    watchdog = RouterWatchdog(
        spec, popen_factory=popen, pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: True, clock=clock, sleep=wait)

    assert watchdog.run(max_cycles=5) == 0
    assert actions == ["router_finished", "healthy"]
    assert popen.calls == []


def test_watchdog_observes_a_dead_worker_without_restarting_the_router(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=0,
                  workers=[{"worker_id": "worker-1", "state": "running",
                            "pid": 222}])
    popen = FakePopen()
    terminated = []
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path), popen_factory=popen,
        pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: terminated.append(int(pid)) or True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=1) == 0

    assert terminated == []
    assert popen.calls == []
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["healthy"] is True
    assert state["dead_workers"] == ["worker-1"]


def test_watchdog_terminates_worker_trees_before_restart(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100,
                  workers=[{"worker_id": "worker-1", "state": "scouting",
                            "pid": 222}])
    popen = FakePopen()
    terminated = []
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path), popen_factory=popen,
        pid_check=lambda pid: int(pid) in {111, 222},
        terminate=lambda pid: terminated.append(int(pid)) or True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=1) == 0

    assert terminated == [111, 222]
    assert len(popen.calls) == 1


def test_watchdog_waits_when_old_router_cannot_be_terminated(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    spec = _spec(tmp_path, poll_seconds=1.0)
    clock = FakeClock()
    popen = FakePopen()
    terminated = []

    def wait(seconds):
        clock.advance(seconds)
        spec.stop_path.write_text("stop", encoding="utf-8")

    watchdog = RouterWatchdog(
        spec, popen_factory=popen, pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: terminated.append(pid) or False,
        clock=clock, sleep=wait)

    assert watchdog.run(max_cycles=3) == 0
    assert terminated == [111]
    assert popen.calls == []
    assert clock() - 1000.0 == 1.0


def test_watchdog_restarts_forever_by_default(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    popen = FakePopen()
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path, max_restarts=0), popen_factory=popen,
        pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=30) == 0

    assert len(popen.calls) == 30
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["restarts"] == 30
    assert state["last_action"] != "restart_limit"


def test_watchdog_ignores_legacy_positive_restart_limits(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    popen = FakePopen()
    clock = FakeClock()
    watchdog = RouterWatchdog(
        _spec(tmp_path, max_restarts=20), popen_factory=popen,
        pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: True,
        clock=clock, sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=25) == 0

    assert len(popen.calls) == 25
    state = json.loads((tmp_path / "watchdog_state.json").read_text("utf-8"))
    assert state["last_action"] != "restart_limit"


def test_watchdog_retries_after_router_start_fails(tmp_path):
    clock = FakeClock()
    waits = []
    popen = FakePopen()
    attempts = []

    def flaky_popen(argv, **kwargs):
        attempts.append(list(argv))
        if len(attempts) <= 2:
            raise OSError("temporary startup failure")
        return popen(argv, **kwargs)

    def wait(seconds):
        waits.append(seconds)
        clock.advance(seconds)

    watchdog = RouterWatchdog(
        _spec(tmp_path, max_restarts=20, poll_seconds=1.0,
              restart_backoff_seconds=2.0),
        popen_factory=flaky_popen, pid_check=lambda pid: False,
        terminate=lambda pid: True, clock=clock, sleep=wait)

    assert watchdog.run(max_cycles=4) == 0
    assert len(attempts) >= 3
    assert len(popen.calls) >= 1
    assert sum(waits) >= 2.0


def test_watchdog_retries_when_router_log_directory_is_unavailable(tmp_path):
    blocked = tmp_path / "not_a_directory"
    blocked.write_text("file", encoding="utf-8")
    clock = FakeClock()
    spec = _spec(tmp_path, log_path=str(blocked / "router.log"),
                 restart_backoff_seconds=2.0, poll_seconds=1.0)
    watchdog = RouterWatchdog(
        spec, popen_factory=FakePopen(), pid_check=lambda pid: False,
        terminate=lambda pid: True, clock=clock,
        sleep=lambda seconds: clock.advance(seconds))

    assert watchdog.run(max_cycles=3) == 0
    assert clock() - 1000.0 >= 2.0
    state = json.loads(spec.state_path.read_text(encoding="utf-8"))
    assert state["last_action"] == "router_start_failed"
    assert state["failed_starts"] == 3


def test_watchdog_honors_stop_during_restart_backoff(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    popen = FakePopen()
    clock = FakeClock()
    spec = _spec(tmp_path, poll_seconds=1.0,
                 restart_backoff_seconds=10.0)

    def wait(seconds):
        clock.advance(seconds)
        spec.stop_path.write_text("stop", encoding="utf-8")

    watchdog = RouterWatchdog(
        spec, popen_factory=popen, pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: True, clock=clock, sleep=wait)
    watchdog._restarts = 1

    assert watchdog.run(max_cycles=3) == 0
    assert popen.calls == []
    assert clock() - 1000.0 <= 1.0


def test_watchdog_does_not_restart_after_finish_during_backoff(tmp_path):
    status = tmp_path / "router_status.json"
    _write_status(status, pid=111, age=100)
    spec = _spec(tmp_path, poll_seconds=1.0,
                 restart_backoff_seconds=2.0)
    clock = FakeClock()
    popen = FakePopen()
    waits = []

    def wait(seconds):
        waits.append(seconds)
        clock.advance(seconds)
        if len(waits) == 1:
            _write_status(status, pid=111, now=clock(), task_finished=True)
        if len(waits) == 3:
            spec.stop_path.write_text("stop", encoding="utf-8")

    watchdog = RouterWatchdog(
        spec, popen_factory=popen, pid_check=lambda pid: int(pid) == 111,
        terminate=lambda pid: True, clock=clock, sleep=wait)
    watchdog._restarts = 1

    assert watchdog.run(max_cycles=5) == 0
    assert popen.calls == []


def test_watchdog_spec_round_trips_launcher_fields(tmp_path):
    spec = _spec(tmp_path, stale_seconds=42, max_restarts=7)
    payload = spec.to_dict()
    again = WatchdogSpec.from_mapping(payload)
    assert again.argv == spec.argv
    assert again.stale_seconds == 42
    assert again.max_restarts == 7
    assert again.state_path == spec.state_path


def test_pid_alive_checks_exit_code_not_just_handle():
    import os
    assert pid_alive(os.getpid()) is True
    assert pid_alive(99_999_999) is False


def _run_watchdog_module(*args: str) -> subprocess.CompletedProcess[str]:
    source_root = Path(__file__).resolve().parents[2] / "src"
    return subprocess.run(
        [sys.executable, "-m", "adapters.ctf.ctf_router.watchdog", *args],
        cwd=source_root, capture_output=True, text=True, timeout=20,
        check=False)


def test_watchdog_module_cli_loads_spec_and_enters_supervision(tmp_path):
    status_path = tmp_path / "router_status.json"
    state_path = tmp_path / "watchdog_state.json"
    stop_path = tmp_path / "watchdog.stop"
    spec_path = tmp_path / "watchdog.json"
    stop_path.write_text("stop", encoding="utf-8")
    spec_path.write_text(json.dumps({
        "argv": ["unused-router-command"],
        "cwd": str(tmp_path),
        "status_path": str(status_path),
        "state_path": str(state_path),
        "log_path": str(tmp_path / "router.log"),
        "stop_path": str(stop_path),
    }), encoding="utf-8")

    completed = _run_watchdog_module("--spec", str(spec_path))

    assert completed.returncode == 0, completed.stderr
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["last_action"] == "stop_requested"


def test_watchdog_module_cli_rejects_missing_spec():
    completed = _run_watchdog_module()
    assert completed.returncode != 0
    assert "--spec" in completed.stderr


def test_watchdog_module_cli_rejects_unreadable_or_invalid_spec(tmp_path):
    missing = _run_watchdog_module("--spec", str(tmp_path / "missing.json"))
    assert missing.returncode != 0
    assert "cannot read watchdog spec file" in missing.stderr

    bad_spec_path = tmp_path / "bad.json"
    bad_spec_path.write_text(json.dumps({"argv": []}), encoding="utf-8")
    invalid = _run_watchdog_module("--spec", str(bad_spec_path))
    assert invalid.returncode != 0
    assert "watchdog spec has invalid fields" in invalid.stderr
