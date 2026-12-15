from __future__ import annotations

import json
import subprocess
import threading
import time
from io import StringIO
from pathlib import Path

import pytest

from harness.tools.web_chat import worker_smoke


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
