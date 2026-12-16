"""Offline tests for ctfy router wiring: medians, attachments.

Every platform here is in memory. No handler opens a socket, and no token is
real.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import Challenge, WorkerReport
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.supervisor import (
    MAX_WORKER_RESTARTS, RouterSupervisor,
)
from adapters.ctf.ctf_router.submission import (
    SubmissionRequest, SubmissionResult, SubmissionStatus,
)
from adapters.ctf.ctf_router.verifier import FlagVerifier
from adapters.ctf.ctf_router.worker import FakeWorker


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now


class FakePlatform:
    """In-memory platform; every call is recorded, none leaves the process."""

    def __init__(self, challenges, *, solve_time_s: float | None = None):
        self.challenges = {challenge.code: challenge for challenge in challenges}
        self.solve_time_s = solve_time_s
        self.solve_times: dict[str, float] = {}
        self.list_calls = 0
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []

    def list_challenges(self):
        self.list_calls += 1
        return list(self.challenges.values())

    def challenge_metadata(self, challenge_code: str):
        metadata = {"instance_id": "inst-1"}
        solve_time = self.solve_times.get(challenge_code)
        if solve_time is not None:
            metadata["solve_time_s"] = solve_time
        return metadata

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        current = self.challenges[challenge_code]
        address = f"nc 127.0.0.1 {10000 + len(self.start_calls)}"
        self.challenges[challenge_code] = replace(
            current, container_status="available", container_addr=address)
        return {"container_addr": [address]}

    def close(self, challenge_code: str):
        self.close_calls.append(challenge_code)
        current = self.challenges[challenge_code]
        self.challenges[challenge_code] = replace(
            current, container_status="stopped", container_addr=None)
        return {"closed": True}

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        """Apply one in-memory platform submission for the Router adapter."""
        self.submit_calls.append((challenge_code, flag))
        current = self.challenges[challenge_code]
        correct = min(current.flag_count, current.correct_flags + 1)
        self.challenges[challenge_code] = replace(
            current, correct_flags=correct)
        receipt = {"correct": True, "correct_flag_count": correct,
                   "total_flag_count": current.flag_count}
        if self.solve_time_s is not None:
            self.solve_times[challenge_code] = float(self.solve_time_s)
            receipt["solve_time_s"] = self.solve_time_s
        return receipt

    def submit_normalized(self, request: SubmissionRequest) -> SubmissionResult:
        receipt = self.submit(request.challenge_code, request.flag,
                              request.question_id)
        return SubmissionResult(
            SubmissionStatus.ACCEPTED,
            receipt={"status": "accepted", "accepted": True,
                     "correct_flags": receipt["correct_flag_count"],
                     "flag_count": receipt["total_flag_count"]})


class MedianPlatform(FakePlatform):
    def __init__(self, challenges, *, median=100, solve_time_s=None):
        super().__init__(challenges, solve_time_s=solve_time_s)
        self.median = median
        self.median_calls: list[str] = []

    def median_solve_seconds(self, challenge_code: str):
        self.median_calls.append(challenge_code)
        return self.median


class AttachmentPlatform(FakePlatform):
    def __init__(self, challenges, *, files=("a.zip", "b.zip"), error=None):
        super().__init__(challenges)
        self.files = tuple(files)
        self.error = error
        self.download_calls: list[tuple[str, Path, str | None]] = []

    def download_attachments(self, challenge_code: str, dest_dir,
                             instance_id: str | None = None):
        self.download_calls.append(
            (challenge_code, Path(dest_dir), instance_id))
        if self.error is not None:
            raise self.error
        root = Path(dest_dir) / "attachments"
        root.mkdir(parents=True, exist_ok=True)
        return [str(root / name) for name in self.files]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("BENCHMARK_BASE_URL", "CTFY_PLATFORM_URL", "BENCHMARK_TOKEN",
                 "CTFY_TOKEN", "CTFY_COMPETITION_ID", "TEST_TOKEN",
                 "CTF_ROUTER_WORKER_COMMAND"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctfy-router.sqlite3")
    yield router_board
    router_board.close()


def seed(board, codes):
    board.upsert_challenges([
        Challenge(code=code, difficulty="easy", points=100) for code in codes])


def _idle(_task, _index):
    return None


def _flag_report(flag: str):
    return [{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": flag, "question_id": "q1",
                   "evidence_ref": "notes.md"}],
    }]


def make_supervisor(board, platform, worker, tmp_path) -> RouterSupervisor:
    scheduler = Scheduler(board, lease_limit=1, worker_slots=1)
    return RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform), worker,
        clock=FakeClock(), sleep=lambda _seconds: None, active_slots=1,
        max_workers=1, work_root=tmp_path / "work")


# ---------------------------------------------------------------------------
# median target and median_result
# ---------------------------------------------------------------------------
def test_median_target_is_scored_without_capping_the_run(board, tmp_path):
    seed(board, ["C1"])
    platform = MedianPlatform(board.list_challenges(), median=100)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()

    assert platform.median_calls == ["C1"]
    assert supervisor._target_seconds == {"C1": 80}
    assert [task.budget_seconds for task in worker.starts] == [0]
    events = board.events(kind="median_target")
    assert events[-1]["payload"] == {
        "challenge_code": "C1", "median_solve_seconds": 100.0,
        "target_seconds": 80}


def test_median_target_never_goes_below_thirty_seconds(board, tmp_path):
    seed(board, ["C1"])
    platform = MedianPlatform(board.list_challenges(), median=10)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()

    assert supervisor._target_seconds == {"C1": 30}
    assert worker.starts[0].budget_seconds == 0


@pytest.mark.parametrize("solve_time_s,beat,metric", [
    (70, True, "beat_median"),
    (90, False, "missed_median"),
])
def test_platform_solve_time_is_compared_with_the_median_target(
        board, tmp_path, solve_time_s, beat, metric):
    seed(board, ["C1"])
    platform = MedianPlatform(board.list_challenges(), median=100,
                              solve_time_s=solve_time_s)
    worker = FakeWorker(_flag_report("flag{median1}"))
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()   # set the target and start the worker
    supervisor.tick()   # worker reports candidate; Router submits it
    assert platform.submit_calls == [("C1", "flag{median1}")]

    supervisor.tick()   # sync records the platform median result

    assert board.get_challenge("C1").status == "solved"
    events = board.events(kind="median_result")
    assert len(events) == 1
    assert events[0]["payload"] == {
        "challenge_code": "C1", "solve_time_s": float(solve_time_s),
        "target_seconds": 80, "beat_median": beat}
    assert supervisor.metrics[metric] == 1
    other = "missed_median" if beat else "beat_median"
    assert supervisor.metrics[other] == 0


@pytest.mark.parametrize("platform_factory", [
    lambda challenges: FakePlatform(challenges, solve_time_s=70),
    lambda challenges: MedianPlatform(challenges, median=None,
                                      solve_time_s=70),
])
def test_missing_median_data_skips_targets_and_counters(
        board, tmp_path, platform_factory):
    seed(board, ["C1"])
    platform = platform_factory(board.list_challenges())
    worker = FakeWorker(_flag_report("flag{nomedian}"))
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()
    supervisor.tick()
    assert platform.submit_calls == [("C1", "flag{nomedian}")]

    supervisor.tick()

    assert supervisor._target_seconds == {}
    assert worker.starts[0].budget_seconds == 0
    assert board.get_challenge("C1").status == "solved"
    assert board.events(kind="median_result") == []
    assert supervisor.metrics["beat_median"] == 0
    assert supervisor.metrics["missed_median"] == 0


def test_platform_solve_without_solve_time_is_not_counted(board, tmp_path):
    seed(board, ["C1"])
    platform = MedianPlatform(board.list_challenges(), median=100,
                              solve_time_s=None)
    worker = FakeWorker(_flag_report("flag{nosolvetime}"))
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()
    supervisor.tick()
    assert platform.submit_calls == [("C1", "flag{nosolvetime}")]

    supervisor.tick()

    assert supervisor._target_seconds == {"C1": 80}
    assert board.get_challenge("C1").status == "solved"
    assert board.events(kind="median_result") == []
    assert supervisor.metrics["beat_median"] == 0
    assert supervisor.metrics["missed_median"] == 0


# ---------------------------------------------------------------------------
# attachments
# ---------------------------------------------------------------------------
def test_fill_slots_downloads_attachments_once_before_the_worker(
        board, tmp_path):
    seed(board, ["C1"])
    platform = AttachmentPlatform(board.list_challenges(),
                                  files=("a.zip", "nested/b.bin"))
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()

    assert len(platform.download_calls) == 1
    code, dest_dir, instance_id = platform.download_calls[0]
    assert code == "C1"
    assert dest_dir == tmp_path / "work" / "C1"
    assert instance_id == "inst-1"
    assert worker.starts
    events = board.events(kind="attachments_downloaded")
    assert events[-1]["payload"] == {"challenge_code": "C1", "files": 2}


def test_repeated_worker_failures_park_instead_of_restarting_forever(
        board, tmp_path):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    error_report = WorkerReport(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        status="error", output_summary="crash"
    )
    worker = FakeWorker([error_report])
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    for _ in range(8):
        supervisor.tick()

    solve_starts = [task for task in worker.starts if task.mode == "solve"]
    assert len(solve_starts) <= MAX_WORKER_RESTARTS
    assert board.events(kind="worker_restart_limit")
    assert board.get_challenge("C1").status == "parked"
    assert supervisor.metrics["restart_limits"] == 1


def test_attachment_failure_is_reported_but_does_not_block_the_worker(
        board, tmp_path):
    seed(board, ["C1"])
    platform = AttachmentPlatform(
        board.list_challenges(), error=RuntimeError("download exploded"))
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()

    assert len(platform.download_calls) == 1
    assert worker.starts
    assert board.events(kind="attachments_downloaded") == []
    failed = board.events(kind="attachment_download_failed")
    assert failed
    assert failed[-1]["payload"]["challenge_code"] == "C1"
    assert "download exploded" in failed[-1]["payload"]["reason"]
