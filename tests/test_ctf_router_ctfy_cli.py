"""Offline tests for ctfy router wiring: CLI selection, medians, attachments.

Every platform here is in memory. No handler opens a socket, and no token is
real.
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agent_runtime.domains.ctf_router import __main__ as cli
from agent_runtime.domains.ctf_router.__main__ import (
    _resolve_api_style, build_parser, main as cli_main,
)
from agent_runtime.domains.ctf_router.board import RouterBoard
from agent_runtime.domains.ctf_router.contracts import Challenge, WorkerReport
from agent_runtime.domains.ctf_router.ctfy import CtfyPlatformClient
from agent_runtime.domains.ctf_router.platform import PlatformClient
from agent_runtime.domains.ctf_router.scheduler import Scheduler
from agent_runtime.domains.ctf_router.supervisor import (
    MAX_WORKER_RESTARTS, RouterSupervisor,
)
from agent_runtime.domains.ctf_router.verifier import FlagVerifier
from agent_runtime.domains.ctf_router.worker import FakeWorker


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
        self.list_calls = 0
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []

    def list_challenges(self):
        self.list_calls += 1
        return list(self.challenges.values())

    def challenge_metadata(self, challenge_code: str):
        return {"instance_id": "inst-1"}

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
        self.submit_calls.append((challenge_code, flag))
        current = self.challenges[challenge_code]
        correct = min(current.flag_count, current.correct_flags + 1)
        self.challenges[challenge_code] = replace(
            current, correct_flags=correct)
        receipt = {"correct": True, "correct_flag_count": correct,
                   "total_flag_count": current.flag_count}
        if self.solve_time_s is not None:
            receipt["solve_time_s"] = self.solve_time_s
        return receipt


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


class ReadOnlyPlatform:
    """A list-only client; start, close, and submit are hard failures."""

    base_url = "https://ctfy.io"

    def __init__(self, challenges=()):
        self.challenges = list(challenges)
        self.list_calls = 0
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []

    def list_challenges(self):
        self.list_calls += 1
        return list(self.challenges)

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        raise AssertionError("list-remote must not start an instance")

    def close(self, challenge_code: str):
        self.close_calls.append(challenge_code)
        raise AssertionError("list-remote must not close an instance")

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        self.submit_calls.append((challenge_code, flag))
        raise AssertionError("list-remote must not submit a flag")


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


def parse(argv):
    return build_parser().parse_args(argv)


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
# CLI API style and credentials
# ---------------------------------------------------------------------------
def test_auto_style_prefers_ctfy_for_a_ctfy_host_or_competition_id():
    assert _resolve_api_style(
        parse(["--platform-base", "https://ctfy.io"])) == "ctfy"
    assert _resolve_api_style(
        parse(["--platform-base", "https://play.ctfy.io"])) == "ctfy"
    assert _resolve_api_style(
        parse(["--platform-base", "https://bench.example",
               "--competition-id", "comp-1"])) == "ctfy"
    assert _resolve_api_style(
        parse(["--platform-base", "https://bench.example"])) == "legacy"
    assert _resolve_api_style(
        parse(["--api-style", "legacy", "--platform-base", "https://ctfy.io",
               "--competition-id", "comp-1"])) == "legacy"


def test_build_platform_returns_the_selected_client_without_the_token():
    legacy = cli._build_platform(
        parse(["--platform-base", "https://bench.example"]),
        "fake-token-value")
    ctfy = cli._build_platform(
        parse(["--platform-base", "https://ctfy.io",
               "--competition-id", "comp-1"]),
        "fake-token-value")

    assert isinstance(legacy, PlatformClient)
    assert isinstance(ctfy, CtfyPlatformClient)
    assert legacy.base_url == "https://bench.example"
    assert ctfy.competition_id == "comp-1"
    assert "fake-token-value" not in repr(legacy)
    assert "fake-token-value" not in repr(ctfy)


@pytest.mark.parametrize("argv", [
    ["--api-style", "ctfy", "--platform-base", "https://ctfy.io"],
    ["--platform-base", "https://play.ctfy.io"],
])
def test_ctfy_mode_without_a_competition_id_exits_two(argv, capsys):
    exit_code = cli_main(argv + ["--list-remote"])

    assert exit_code == 2
    summary = json.loads(capsys.readouterr().out)
    assert "competition" in summary["error"]
    assert summary["api_style"] == "ctfy"


def test_only_filter_limits_the_challenge_list():
    class Inner:
        base_url = "https://ctfy.example"

        def list_challenges(self):
            return [Challenge(code="A"), Challenge(code="B")]

    filtered = cli._OnlyChallenges(Inner(), {"A"})
    assert [challenge.code for challenge in filtered.list_challenges()] == ["A"]
    assert filtered.base_url == "https://ctfy.example"


def test_token_env_defaults_follow_the_resolved_api_style(
        monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("CTFY_TOKEN", "ctfy-fake-token")
    monkeypatch.setenv("BENCHMARK_TOKEN", "legacy-fake-token")
    monkeypatch.setenv("TEST_TOKEN", "explicit-fake-token")
    seen: list[str] = []

    def builder(_args, token):
        seen.append(token)
        return ReadOnlyPlatform()

    monkeypatch.setattr(cli, "_build_platform", builder)

    assert cli_main(["--list-remote", "--api-style", "ctfy",
                     "--competition-id", "comp-1",
                     "--platform-base", "https://ctfy.io",
                     "--db", str(tmp_path / "ctfy.sqlite3")]) == 0
    assert cli_main(["--list-remote", "--api-style", "legacy",
                     "--platform-base", "https://bench.example",
                     "--db", str(tmp_path / "legacy.sqlite3")]) == 0
    assert cli_main(["--list-remote", "--api-style", "legacy",
                     "--token-env", "TEST_TOKEN",
                     "--platform-base", "https://bench.example",
                     "--db", str(tmp_path / "explicit.sqlite3")]) == 0

    assert seen == ["ctfy-fake-token", "legacy-fake-token",
                    "explicit-fake-token"]
    output = capsys.readouterr().out
    for token in ("ctfy-fake-token", "legacy-fake-token", "explicit-fake-token"):
        assert token not in output


def test_competition_id_defaults_to_the_environment(
        monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp-env")
    monkeypatch.setenv("CTFY_TOKEN", "fake-token")
    seen: dict[str, str] = {}

    def builder(args, _token):
        seen["competition_id"] = args.competition_id
        seen["style"] = _resolve_api_style(args)
        return ReadOnlyPlatform()

    monkeypatch.setattr(cli, "_build_platform", builder)

    assert cli_main(["--list-remote", "--platform-base", "https://bench.example",
                     "--db", str(tmp_path / "env.sqlite3")]) == 0
    assert seen == {"competition_id": "comp-env", "style": "ctfy"}


def test_list_remote_lists_once_and_prints_the_expected_fields(
        monkeypatch, capsys, tmp_path):
    challenge = Challenge(
        code="C1", difficulty="medium", points=250, flag_count=2,
        correct_flags=1, container_status="available")
    platform = ReadOnlyPlatform([challenge])
    monkeypatch.setattr(cli, "_build_platform", lambda _args, _token: platform)
    monkeypatch.setenv("BENCHMARK_TOKEN", "fake-token")

    exit_code = cli_main([
        "--list-remote", "--api-style", "legacy",
        "--platform-base", "https://bench.example",
        "--db", str(tmp_path / "list.sqlite3")])

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "list-remote"
    assert summary["api_style"] == "legacy"
    assert summary["challenges"] == [{
        "id": "C1", "difficulty": "medium", "flag_count": 2, "solved": 1,
        "container_status": "available"}]
    assert platform.list_calls == 1
    assert platform.start_calls == []
    assert platform.close_calls == []
    assert platform.submit_calls == []


def test_list_remote_refuses_without_credentials(
        monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        cli, "_build_platform",
        lambda *_args, **_kwargs: pytest.fail("no client without credentials"))

    exit_code = cli_main([
        "--list-remote", "--api-style", "legacy",
        "--platform-base", "https://bench.example",
        "--db", str(tmp_path / "nocreds.sqlite3")])

    assert exit_code == 2
    summary = json.loads(capsys.readouterr().out)
    assert "token" in summary["error"]


def test_dry_run_stays_local_and_reports_the_resolved_style(
        monkeypatch, capsys, tmp_path):
    db_path = tmp_path / "dry.sqlite3"
    local = RouterBoard(db_path)
    try:
        seed(local, ["C1"])
    finally:
        local.close()
    monkeypatch.setattr(
        cli, "_build_platform",
        lambda *_args, **_kwargs: pytest.fail("dry-run must stay local"))
    monkeypatch.setenv("CTFY_TOKEN", "fake-token")

    exit_code = cli_main([
        "--dry-run", "--api-style", "ctfy", "--competition-id", "comp-1",
        "--db", str(db_path)])

    assert exit_code == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["mode"] == "dry-run"
    assert summary["api_style"] == "ctfy"
    assert summary["token_env"] == "CTFY_TOKEN"
    assert summary["next_candidates"] == ["C1"]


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
def test_accepted_solve_time_is_compared_with_the_median_target(
        board, tmp_path, solve_time_s, beat, metric):
    seed(board, ["C1"])
    platform = MedianPlatform(board.list_challenges(), median=100,
                              solve_time_s=solve_time_s)
    worker = FakeWorker(_flag_report("flag{median1}"))
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()   # set the target and start the worker
    supervisor.tick()   # ingest the flag and submit it

    assert platform.submit_calls == [("C1", "flag{median1}")]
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

    assert supervisor._target_seconds == {}
    assert worker.starts[0].budget_seconds == 0
    assert board.events(kind="median_result") == []
    assert supervisor.metrics["beat_median"] == 0
    assert supervisor.metrics["missed_median"] == 0


def test_receipt_without_solve_time_is_not_counted(board, tmp_path):
    seed(board, ["C1"])
    platform = MedianPlatform(board.list_challenges(), median=100,
                              solve_time_s=None)
    worker = FakeWorker(_flag_report("flag{nosolvetime}"))
    supervisor = make_supervisor(board, platform, worker, tmp_path)

    supervisor.tick()
    supervisor.tick()

    assert platform.submit_calls == [("C1", "flag{nosolvetime}")]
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
