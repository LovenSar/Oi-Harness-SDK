from __future__ import annotations

import base64
import io
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    BoardError, Challenge, Fact, FlagCandidate, Intent, LeaseConflictError,
    WorkerReport,
)
from adapters.ctf.ctf_router.platform import (
    ERROR_AUTH, ERROR_CAPACITY, ERROR_DUPLICATE, ERROR_INVALID_STATE,
    ERROR_NETWORK, ERROR_PAUSED, ERROR_RATE_LIMIT, ERROR_TASK_FINISHED,
    ERROR_UNKNOWN, PlatformClient, PlatformError, classify_error,
)
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.submission import (
    CallbackSubmissionAdapter, QuestionBaselineState, ReconciliationResult,
    ReconciliationStatus, SubmissionBaseline, SubmissionCoordinator,
    SubmissionRequest, SubmissionResult, SubmissionStatus,
)
from adapters.ctf.ctf_router.supervisor import (
    SCOUT_RETRY_SECONDS, RouterSupervisor,
)
from adapters.ctf.ctf_router.verifier import FlagVerifier
from adapters.ctf.ctf_router.worker import (
    CommandWorker, CommandWorkerHandle, DEFAULT_PARENT_ID, FakeWorker,
    FakeWorkerHandle, WorkerTask, WorkerTerminationError, _prepare_work_dir,
    _synthesize_receipt,
)
import adapters.ctf.ctf_router.worker as worker_module
from oi_core.tasks.protocol import (
    SUBTASK_CONTRACT_VERSION, SubtaskGrant, SubtaskLimits, SubtaskReceipt,
    SubtaskUsage,
)


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakePlatform:
    """In-memory benchmark platform with explicit call recording."""

    def __init__(self, challenges, *, token: str = "token-should-not-leak"):
        self.challenges = {challenge.code: challenge for challenge in challenges}
        self.token = token
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []
        self.start_errors: dict[str, Exception] = {}
        self.submit_script: list[object] = []
        self.list_error: Exception | None = None
        self.metadata: dict[str, dict] = {}
        # When true a duplicate receipt also advances the platform count,
        # modelling "this flag was accepted by an earlier submission".
        self.duplicate_advances = False

    def list_challenges(self):
        if self.list_error is not None:
            raise self.list_error
        return list(self.challenges.values())

    def challenge_metadata(self, challenge_code: str):
        return dict(self.metadata.get(challenge_code, {}))

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        error = self.start_errors.pop(challenge_code, None)
        if error is not None:
            raise error
        current = self.challenges[challenge_code]
        addr = f"nc 127.0.0.1 {10000 + len(self.start_calls)}"
        self.challenges[challenge_code] = replace(
            current, container_status="available", container_addr=addr)
        return {"unique_code": challenge_code, "container_addr": [addr]}

    def close(self, challenge_code: str):
        self.close_calls.append(challenge_code)
        current = self.challenges[challenge_code]
        self.challenges[challenge_code] = replace(
            current, container_status="stopped", container_addr=None)
        return {"unique_code": challenge_code, "closed": True}

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        self.submit_calls.append((challenge_code, flag))
        outcome = self.submit_script.pop(0) if self.submit_script else True
        if isinstance(outcome, Exception):
            if (self.duplicate_advances
                    and isinstance(outcome, PlatformError)
                    and outcome.category == "duplicate"):
                current = self.challenges[challenge_code]
                self.challenges[challenge_code] = replace(
                    current, correct_flags=min(
                        current.flag_count, current.correct_flags + 1))
            raise outcome
        current = self.challenges[challenge_code]
        if outcome is True:
            correct = min(current.flag_count, current.correct_flags + 1)
            self.challenges[challenge_code] = replace(
                current, correct_flags=correct)
            return {"correct": True, "correct_flag_count": correct,
                    "total_flag_count": current.flag_count}
        return {"correct": False, "correct_flag_count": current.correct_flags,
                "total_flag_count": current.flag_count}


class NativeFakePlatform(FakePlatform):
    """Fake platform with the same normalized adapter contract as the Router."""

    def submit_normalized(self, request: SubmissionRequest) -> SubmissionResult:
        try:
            response = self.submit(request.challenge_code, request.flag,
                                   request.question_id)
        except PlatformError as exc:
            status = (SubmissionStatus.DUPLICATE
                      if exc.category == ERROR_DUPLICATE else
                      SubmissionStatus.AUTH_ERROR if exc.category == ERROR_AUTH else
                      SubmissionStatus.TASK_FINISHED
                      if exc.category == ERROR_TASK_FINISHED else
                      SubmissionStatus.RETRYABLE if exc.retryable else
                      SubmissionStatus.UNKNOWN)
            return SubmissionResult(status, exc.category)
        accepted = bool(response.get("correct"))
        return SubmissionResult(
            SubmissionStatus.ACCEPTED if accepted else SubmissionStatus.WRONG,
            receipt={"status": "accepted" if accepted else "wrong",
                     "accepted": accepted,
                     "correct_flags": response.get("correct_flag_count", 0),
                     "flag_count": response.get("total_flag_count", 0)})


def _idle(_task, _index):
    return None


def make_supervisor(board, platform, worker, clock, *,
                    active_slots: int = 3, workers: int = 5,
                    work_root=None, **kwargs) -> RouterSupervisor:
    scheduler = Scheduler(board, lease_limit=active_slots, worker_slots=workers)
    native = (platform if callable(getattr(platform, "submit_normalized", None))
              else None)
    coordinator = SubmissionCoordinator(
        board, native, platform=platform, clock=clock)
    verifier = FlagVerifier(board, platform, coordinator=coordinator)
    return RouterSupervisor(
        board, scheduler, platform, verifier, worker, clock=clock,
        sleep=lambda _seconds: None, active_slots=active_slots,
        max_workers=workers,
        work_root=work_root if work_root is not None else "work", **kwargs)


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def seed(board, codes, *, difficulty="easy", points=100, flag_count=1,
         container_addr=None, description=""):
    board.upsert_challenges([
        Challenge(code=code, difficulty=difficulty, points=points,
                  flag_count=flag_count, container_addr=container_addr,
                  description=description)
        for code in codes])


class _AdviceSentinel:
    def __init__(self):
        self.calls = 0

    def advise(self, _brief):
        self.calls += 1
        return SimpleNamespace(
            model="test", thought="", reasoning="", content="",
            decisions=[], duration_seconds=0.0, usage={})


def _install_due_model_sentinels(supervisor, monkeypatch):
    commander = _AdviceSentinel()
    reviewer = _AdviceSentinel()
    supervisor.commander = commander
    supervisor.commander_interval = 0
    supervisor.reviewer = reviewer
    supervisor.reviewer_interval = 0
    supervisor._reviewer_job = replace(
        supervisor._reviewer_job, interval_seconds=0, next_run_at=0)
    flush_calls = []
    monkeypatch.setattr(
        supervisor, "_flush_worker_work", lambda: flush_calls.append(True))
    return commander, reviewer, flush_calls


def test_event_writes_and_sink_recursively_redact_untrusted_text(
        board, monkeypatch):
    env_secret = "DUMMY_EVENT_ENV_CREDENTIAL_123"
    bearer_secret = "DUMMY_BEARER_TOKEN_VALUE"
    assignment_secret = "DUMMY_ASSIGNMENT_KEY_VALUE"
    query_secret = "DUMMY_QUERY_TOKEN_VALUE"
    url_auth_secret = "DUMMY_URL_AUTH_PASSWORD"
    header_secret = "DUMMY_HEADER_SECRET"
    jwt_secret = "DUMMY_JWT_SIGNATURE_VALUE"
    private_secret = "DUMMY_PRIVATE_KEY_BODY"
    flag_secret = "DUMMY_FLAG_SECRET"
    monkeypatch.setenv("DUMMY_ROUTER_API_KEY", env_secret)
    long_text = "ordinary-payload-" * 200
    payload = {
        "worker_summary": f"Worker summary includes {env_secret} and flag{{{flag_secret}}}",
        "commander": {
            "reasoning": f"reasoning Bearer {bearer_secret}",
            "thought": f"thought api_key={assignment_secret}",
            "content": f"content eyJhbGciOiJub25lIn0.eyJzdWIiOiJ0ZXN0In0.{jwt_secret}",
        },
        "operator_message": f"operator note OPENAI_API_KEY={assignment_secret}",
        "email_body": f"email Authorization: Bearer {bearer_secret}",
        "platform_error": {
            "reason": f"upstream error at https://example.test/path?token={query_secret}"
        },
        "sensitive_header": f"Authorization: {header_secret}\nX-Trace: visible",
        "url_auth": f"https://test-user:{url_auth_secret}@example.test/path",
        "model_key": "sk-DUMMY_MODEL_KEY_SHAPE_123456789",
        "control_text": "before\u0001after",
        "private_key_text": (
            "-----BEGIN PRIVATE KEY-----\n"
            f"{private_secret}\n"
            "-----END PRIVATE KEY-----"),
        "receipt": {"status": "correct", "accepted": True,
                    "correct_flags": 2, "flag_count": 3},
        "normal_payload": long_text,
        "tuple_payload": (1, True, None, f"Bearer {bearer_secret}"),
    }
    raw_markers = [
        env_secret, bearer_secret, assignment_secret, query_secret,
        url_auth_secret, header_secret, jwt_secret, private_secret,
        flag_secret, "sk-DUMMY_MODEL_KEY_SHAPE_123456789",
    ]

    board.emit_event("direct_redaction", payload)
    direct = board.events(kind="direct_redaction")[-1]["payload"]
    sink_calls = []
    supervisor = object.__new__(RouterSupervisor)
    supervisor.board = board
    supervisor._event_sink = lambda kind, data: sink_calls.append((kind, data))
    supervisor._emit("sink_redaction", payload)
    sink_event = board.events(kind="sink_redaction")[-1]["payload"]
    sink_payload = sink_calls[-1][1]

    for sanitized in (direct, sink_event, sink_payload):
        rendered = json.dumps(sanitized, ensure_ascii=False)
        assert all(marker not in rendered for marker in raw_markers)
        assert sanitized["receipt"] == {
            "status": "correct", "accepted": True,
            "correct_flags": 2, "flag_count": 3}
        assert sanitized["normal_payload"] == long_text
        assert sanitized["tuple_payload"][:3] == [1, True, None]
        assert "\u0001" not in sanitized["control_text"]
    assert sink_calls[-1][0] == "sink_redaction"


def test_event_redaction_covers_encoded_explicit_and_registered_secrets(
        tmp_path, monkeypatch):
    registered_secret = "🔑DUMMY_REGISTERED_EVENT_SECRET"
    explicit_secret = "DUMMY_CUSTOM_EVENT_CREDENTIAL"
    monkeypatch.setenv("DUMMY_ROUTER_API_KEY", registered_secret)
    registered_standard = base64.b64encode(
        registered_secret.encode()).decode()
    registered_urlsafe = base64.urlsafe_b64encode(
        registered_secret.encode()).decode().rstrip("=")
    explicit_unpadded = base64.b64encode(
        explicit_secret.encode()).decode().rstrip("=")
    basic_payload = base64.b64encode(
        b"dummy-basic-user:dummy-basic-pass").decode()
    url_userinfo = base64.b64encode("\u083f:x".encode()).decode()
    escaped_url_userinfo = quote(url_userinfo, safe="")
    assert "/" in url_userinfo and "%2F" in escaped_url_userinfo
    assert registered_standard != registered_urlsafe

    board = RouterBoard(
        tmp_path / "encoded-events.sqlite3",
        redaction_secrets=(explicit_secret,))
    sink_calls = []
    supervisor = object.__new__(RouterSupervisor)
    supervisor.board = board
    supervisor._event_sink = lambda kind, data: sink_calls.append((kind, data))
    supervisor._redaction_secrets = (explicit_secret,)
    payload = {
        "nested": [{
            "registered": registered_secret,
            "encodings": [registered_standard, registered_urlsafe,
                          explicit_secret, explicit_unpadded],
            "auth": (
                f"Authorization: Basic {basic_payload}",
                f"Basic {basic_payload.rstrip('=')}",
                f"https://{escaped_url_userinfo}@example.test/path",
                True, 7, 2.5, None),
        }],
        "receipt": {"status": "correct", "accepted": True,
                    "correct_flags": 2, "flag_count": 3},
        "ordinary": "visible ordinary text",
    }
    raw_markers = (
        registered_secret, registered_standard, registered_urlsafe,
        explicit_secret, explicit_unpadded, basic_payload,
        basic_payload.rstrip("="), url_userinfo, escaped_url_userinfo,
    )

    board.emit_event("encoded_direct", payload)
    direct = board.events(kind="encoded_direct")[-1]["payload"]
    supervisor._emit("encoded_sink", payload)
    stored = board.events(kind="encoded_sink")[-1]["payload"]
    sink_payload = sink_calls[-1][1]

    for sanitized in (direct, stored, sink_payload):
        rendered = json.dumps(sanitized, ensure_ascii=False)
        assert all(marker not in rendered for marker in raw_markers)
        assert sanitized["receipt"] == {
            "status": "correct", "accepted": True,
            "correct_flags": 2, "flag_count": 3}
        assert sanitized["ordinary"] == "visible ordinary text"
        auth = sanitized["nested"][0]["auth"]
        assert auth[2].startswith("https://[REDACTED]@example.test/")
        assert auth[3:7] == [True, 7, 2.5, None]
    assert sink_calls[-1][0] == "encoded_sink"
    board.close()


# ---------------------------------------------------------------------------
# scheduling limits
# ---------------------------------------------------------------------------
def test_reserve_workers_scout_remaining_flags_on_a_leased_challenge(board, tmp_path):
    seed(board, ["C1"], flag_count=3)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock)
    board.acquire_lease("C1", "worker-1")
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "work" / "C1", budget_seconds=300)
    supervisor._handles["worker-1"] = worker.start(task)

    started = supervisor._fill_scouts()

    scout_starts = [item for item in worker.starts if item.mode == "scout"]
    assert started == 3
    assert {item.worker_id for item in scout_starts} == {
        "worker-2", "worker-3", "worker-4"}
    assert all(item.challenge_code == "C1" for item in scout_starts)
    assert supervisor._fill_scouts() == 0
    for worker_id in ("worker-2", "worker-3", "worker-4"):
        supervisor._stop_handle(worker_id, "test", release_lease=False)
    clock.advance(SCOUT_RETRY_SECONDS + 1)
    assert supervisor._fill_scouts() == 0

    current = board.get_challenge("C1")
    board.upsert_challenges([replace(current, correct_flags=1)])
    assert supervisor._fill_scouts() == 2
    supervisor.fill_slots()
    assert len(supervisor._scouts) == 2


def test_every_reserve_worker_scouts_a_distinct_open_challenge(board):
    codes = [f"C{index}" for index in range(1, 6)]
    seed(board, codes)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 active_slots=3, workers=5)

    started = supervisor._fill_scouts()

    scouts = [task for task in worker.starts if task.mode == "scout"]
    assert started == 5
    assert len(scouts) == 5
    assert len({task.worker_id for task in scouts}) == 5
    assert {task.challenge_code for task in scouts} == set(codes)


def test_parked_challenge_absorbs_idle_workers_with_different_angles(board):
    seed(board, ["P1"])
    board.set_challenge_status("P1", "parked", reason="start_failed:rate_limit")
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 active_slots=1, workers=3)

    started = supervisor._fill_scouts()

    scouts = [task for task in worker.starts if task.mode == "scout"]
    assert started == 3
    assert all(task.challenge_code == "P1" for task in scouts)
    assert len({task.hypothesis for task in scouts}) == 3


def test_scouts_prefer_offline_challenges_during_a_capacity_pause(board):
    seed(board, ["W1", "R1"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["W1"] = {
        "category": "web", "description": "connect to the web service"}
    platform.metadata["R1"] = {
        "category": "reverse",
        "description": "offline binary attachment",
        "attachments": ["r1.zip"]}
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 active_slots=1, workers=1)
    supervisor._capacity_until = clock.now + 100

    assert supervisor._fill_scouts() == 1
    assert worker.starts[0].challenge_code == "R1"


def test_capacity_pause_prioritizes_multiflag_and_pending_value(board):
    seed(board, ["M1", "S1", "G1"], flag_count=3)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 active_slots=1, workers=3)
    board.acquire_lease("M1", "worker-1")
    supervisor._submission_recovery.add("S1")
    supervisor._capacity_until = clock.now + 100

    assert supervisor._fill_scouts() == 2
    scouts = [task for task in worker.starts if task.mode == "scout"]
    assert [task.challenge_code for task in scouts] == ["M1", "S1"]


def test_scout_rotates_to_uncovered_challenges_after_pair_cooldown(board):
    seed(board, ["C1", "C2", "C3", "C4"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 active_slots=1, workers=3)

    assert supervisor._fill_scouts() == 3
    initial = [task for task in worker.starts if task.mode == "scout"]
    assert {task.challenge_code for task in initial} == {"C1", "C2", "C3"}
    assert supervisor._fill_scouts() == 0

    supervisor._stop_handle("worker-1", "test", release_lease=False)
    clock.advance(SCOUT_RETRY_SECONDS + 1)
    assert supervisor._fill_scouts() == 1
    assert worker.starts[-1].challenge_code == "C4"
    assert worker.starts[-1].worker_id == "worker-1"

    supervisor._stop_handle("worker-1", "test", release_lease=False)
    clock.advance(SCOUT_RETRY_SECONDS + 1)
    assert supervisor._fill_scouts() == 0
    scouts = [task for task in worker.starts if task.mode == "scout"]
    assert len(scouts) == 4
    assert len({(task.challenge_code, task.worker_id) for task in scouts}) == 4


def test_new_scout_facts_allow_only_bounded_followup_angles(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 active_slots=1, workers=1)

    assert supervisor._fill_scouts() == 1
    first_handle = supervisor._handles["worker-1"]
    first_angle = first_handle.task.hypothesis
    supervisor._stop_handle("worker-1", "test", release_lease=False)
    clock.advance(SCOUT_RETRY_SECONDS + 1)
    assert supervisor._fill_scouts() == 0

    supervisor._ingest_report(first_handle, WorkerReport(
        worker_id="worker-1", challenge_code="C1",
        intent_id=first_handle.task.intent_id, status="progress",
        facts=(Fact(fact_id="scout-fact-1", challenge_code="C1",
                    kind="observation", statement="new service path",
                    evidence_ref="report.md", source_worker="worker-1"),)))
    clock.advance(SCOUT_RETRY_SECONDS + 1)
    assert supervisor._fill_scouts() == 1
    assert worker.starts[-1].hypothesis != first_angle

    supervisor._stop_handle("worker-1", "test", release_lease=False)
    clock.advance(SCOUT_RETRY_SECONDS + 1)
    assert supervisor._fill_scouts() == 0


def test_reserve_workers_stay_idle_without_uncovered_targets(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 active_slots=1, workers=3)

    assert supervisor._fill_scouts() == 1
    assert supervisor._fill_scouts() == 0
    assert supervisor._free_worker_ids() == ["worker-2", "worker-3"]


def test_handoff_immediately_reclaims_a_reserved_scout(board):
    seed(board, ["C1", "P1"])
    board.set_challenge_status("P1", "parked", reason="test")
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 active_slots=1, workers=3)

    supervisor.tick()
    assert set(supervisor._scouts) == {"worker-2", "worker-3"}

    assert supervisor.handoff("C1", reason="test_handoff") is True
    assert worker.starts[-1].challenge_code == "C1"
    assert worker.starts[-1].worker_id == "worker-2"
    assert any(event["kind"] == "worker_stopped"
               and event["payload"]["worker_id"] == "worker-2"
               and event["payload"]["reason"] == "reclaimed_for_handoff"
               for event in board.events())


def test_relative_kb_dir_is_anchored_at_the_repo_root(
        board, tmp_path, monkeypatch):
    from adapters.ctf.ctf_router import supervisor as supervisor_module

    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())
    monkeypatch.setattr(supervisor_module, "_REPO_ROOT", tmp_path)
    monkeypatch.setenv("CTFY_KB_DIR", "knowledge")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    supervisor._archive_solved_case("C1")

    card = tmp_path / "knowledge" / "ctf_cases" / "C1.md"
    assert card.is_file()
    assert "C1" in card.read_text(encoding="utf-8")


def test_three_active_slots_and_the_fourth_waits(board):
    codes = [f"C{index}" for index in range(6)]
    seed(board, codes)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()
    supervisor.tick()

    assert len(board.active_leases()) == 3
    assert len(platform.start_calls) == 3
    solve_starts = [task for task in worker.starts if task.mode == "solve"]
    assert len(solve_starts) == 3
    started = {task.challenge_code for task in solve_starts}
    assert len(started) == 3
    waiting = set(codes) - started
    assert waiting
    assert not (waiting & set(platform.start_calls))

    solved_code = sorted(started)[0]
    board.set_challenge_status(solved_code, "solved", reason="test")
    supervisor.tick()

    assert solved_code in platform.close_calls
    assert len(platform.start_calls) == 4
    assert platform.start_calls[-1] in waiting
    assert len(board.active_leases()) == 3


def test_run_stops_after_max_ticks_and_audits_its_lifecycle(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 workers=1, active_slots=1)

    result = supervisor.run(max_ticks=2)

    assert result["ticks"] == 2
    assert platform.start_calls == ["C1"]
    kinds = {event["kind"] for event in board.events()}
    assert {"router_started", "router_stopped"} <= kinds


def test_one_worker_and_one_lease_per_challenge(board):
    seed(board, ["C1", "C2", "C3", "C4"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())
    supervisor.tick()

    codes = [task.challenge_code for task in worker.starts
             if task.mode == "solve"]
    assert len(codes) == len(set(codes)) == 3
    leased = [lease.challenge_code for lease in board.active_leases()]
    assert len(leased) == len(set(leased)) == 3
    with pytest.raises(LeaseConflictError):
        board.acquire_lease(codes[0], "intruder")


def test_start_failure_releases_the_lease_and_does_not_stop_the_task(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    platform.start_errors["C1"] = PlatformError(
        "max active challenge instances reached (3)",
        category=ERROR_CAPACITY, status_code=409)
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock, workers=1,
                                 active_slots=1)

    supervisor.tick()

    assert platform.start_calls == ["C1"]
    assert board.active_leases() == []
    assert board.get_challenge("C1").status == "open"
    assert not any(task.mode == "solve" for task in worker.starts)
    start_failures = [event for event in board.events(kind="platform_start_failed")]
    assert start_failures and start_failures[-1]["payload"]["category"] == "capacity"
    assert any(event["kind"] == "lease_released" for event in board.events())
    assert supervisor._halted_reason == ""

    supervisor.tick()
    assert platform.start_calls == ["C1"]  # capacity backoff, not a terminal state


def test_forbidden_start_skips_the_challenge_without_halting_the_fleet(board):
    seed(board, ["C1", "C2"])
    platform = FakePlatform(board.list_challenges())
    platform.start_errors["C1"] = PlatformError(
        "http_403: Forbidden", category=ERROR_AUTH, status_code=403)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 workers=5, active_slots=2)

    supervisor.tick()
    supervisor.tick()

    assert supervisor._halted_reason == ""
    assert "C2" in platform.start_calls
    assert any(task.challenge_code == "C2" for task in worker.starts
               if task.mode == "solve")
    assert supervisor._start_retry_at.get("C1")


def test_capacity_error_clamps_slots_to_the_platform_limit(board):
    seed(board, [f"C{index}" for index in range(1, 6)])
    platform = FakePlatform(board.list_challenges())
    platform.start_errors["C1"] = PlatformError(
        "max active challenge instances reached (2)",
        category=ERROR_CAPACITY, status_code=409)
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 workers=5, active_slots=3)

    supervisor.tick()

    assert supervisor.active_slots == 2
    assert supervisor.scheduler.lease_limit == 2
    assert board.lease_limit == 2
    assert board.active_leases() == []
    probed = [event for event in board.events(kind="capacity_probed")]
    assert probed and probed[-1]["payload"]["active_slots"] == 2

    clock.advance(11)
    supervisor.tick()

    assert len(board.active_leases()) == 2
    assert len(platform.start_calls) == 3  # one failed probe plus two starts
    assert len([task for task in worker.starts if task.mode == "solve"]) == 2


def test_router_submission_retries_after_backoff_without_a_platform_slot(board):
    seed(board, ["C1"])
    clock = FakeClock()
    calls = []

    def submit(_request):
        calls.append("submit")
        return (SubmissionResult(SubmissionStatus.RETRYABLE, "platform_busy")
                if len(calls) == 1 else
                SubmissionResult(SubmissionStatus.ACCEPTED,
                                 receipt={"status": "accepted",
                                          "accepted": True,
                                          "correct_flags": 1,
                                          "flag_count": 1}))

    adapter = CallbackSubmissionAdapter(submit)
    coordinator = SubmissionCoordinator(
        board, adapter, clock=clock, retry_base_seconds=5,
        max_backoff_seconds=10)
    first = coordinator.submit_candidate("C1", "q1", "flag{candidate}")
    assert first.status == "retryable"
    assert calls == ["submit"]

    waiting = coordinator.recover()[0]
    assert waiting.status == "retryable"
    assert waiting.error_category == "platform_busy"
    assert calls == ["submit"]

    clock.advance(5)
    result = coordinator.recover()[0]
    assert result.accepted
    assert calls == ["submit", "submit"]
    assert board.active_leases() == []


def test_competition_pause_waits_without_parking_challenges(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock)

    supervisor._handle_platform_error("start", PlatformError(
        "competition_paused: Forbidden", category=ERROR_PAUSED,
        status_code=403, retryable=True), code="C1")

    assert supervisor._start_failures == {}
    assert supervisor._capacity_until - clock.now == 60.0
    assert board.get_challenge("C1").status == "open"
    assert any(event["kind"] == "competition_paused"
               for event in board.events())


def test_repeated_platform_busy_escalates_the_global_backoff(board):
    codes = [f"B{index}" for index in range(1, 6)]
    seed(board, codes)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 active_slots=3, workers=5)
    error = PlatformError(
        "platform_busy: Service Unavailable", category=ERROR_CAPACITY,
        status_code=503, retryable=True)

    supervisor._handle_platform_error("start", error, code="B1")
    assert supervisor._capacity_until - clock.now == 10.0
    supervisor._handle_platform_error("start", error, code="B2")
    assert supervisor._capacity_until - clock.now == 20.0

    # The capacity backoff blocks instance starts but not read-only scouts.
    supervisor.tick()
    assert platform.start_calls == []
    assert len([task for task in worker.starts if task.mode == "scout"]) == 5


def test_explicit_five_worker_pool_scans_with_two_active_slots(board):
    codes = [f"E{index:02d}" for index in range(1, 9)]
    seed(board, codes)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    scheduler = Scheduler(board, lease_limit=2, worker_slots=5)
    supervisor = RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform), worker,
        clock=FakeClock(), sleep=lambda _seconds: None,
        active_slots=2, max_workers=5, work_root="work")

    supervisor.tick()

    assert len(board.active_leases()) == 2
    solve = [task for task in worker.starts if task.mode == "solve"]
    scouts = [task for task in worker.starts if task.mode == "scout"]
    assert len(solve) == 2
    assert len(scouts) == 3
    assert len(worker.starts) == 5
    assert len(supervisor.worker_ids) == 5


def test_sync_closes_a_running_container_without_a_lease(board):
    challenge = Challenge(code="C1", difficulty="easy", points=100,
                          flag_count=1, container_status="available",
                          container_addr="nc 127.0.0.1 10001")
    board.upsert_challenges([challenge])
    platform = FakePlatform([challenge])
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.sync_challenges()

    assert platform.close_calls == ["C1"]
    assert board.get_challenge("C1").container_status == "stopped"
    assert supervisor.metrics["orphans_reaped"] == 1
    assert any(event["kind"] == "orphan_reaped" for event in board.events())


def test_sync_reaps_an_instance_held_only_by_a_scout(board, tmp_path):
    challenge = Challenge(code="C1", difficulty="easy", points=100,
                          flag_count=1, container_status="available",
                          container_addr="nc 127.0.0.1 10001")
    board.upsert_challenges([challenge])
    platform = FakePlatform([challenge])
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(board, platform, worker, FakeClock())
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="scout:C1",
        work_dir=tmp_path / "scout", budget_seconds=60, mode="scout")
    supervisor._handles["worker-1"] = worker.start(task)
    supervisor._scouts["worker-1"] = "C1"

    supervisor.sync_challenges()

    assert platform.close_calls == ["C1"]
    assert board.get_challenge("C1").container_status == "stopped"


def test_close_finished_recloses_a_new_instance_after_an_old_close(board):
    seed(board, ["C1"])
    current = board.get_challenge("C1")
    board.upsert_challenges([replace(
        current, container_status="available",
        container_addr="nc 127.0.0.1 10002")])
    board.set_challenge_status("C1", "solved")
    board.emit_event("platform_close", {
        "challenge_code": "C1", "ok": True, "status": "solved"})
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    assert supervisor.close_finished() == 1

    assert platform.close_calls == ["C1"]
    assert board.get_challenge("C1").container_status == "stopped"


def test_only_an_explicit_task_finished_stops_the_router(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    platform.list_error = PlatformError(
        "task task_1 already finished", category=ERROR_TASK_FINISHED,
        status_code=409)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    assert supervisor._halted_reason == "task_finished"
    assert any(event["kind"] == "task_finished" for event in board.events())
    assert worker.starts == []


@pytest.mark.parametrize("keep_alive", [False, True])
def test_fill_slots_start_task_finished_skips_local_candidates(
        board, keep_alive):
    board.upsert_challenges([
        Challenge(code="C1", difficulty="easy", points=100, flag_count=1),
        Challenge(code="C2", difficulty="easy", points=1, flag_count=1),
    ])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["C2"] = {"is_qa_only": True}
    platform.start_errors["C1"] = PlatformError(
        "task task_1 already finished", category=ERROR_TASK_FINISHED,
        status_code=409)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), active_slots=1, workers=2,
        keep_alive=keep_alive)
    assert supervisor._local_candidate_codes() == {"C2"}

    assert supervisor.fill_slots() == 0

    assert platform.start_calls == ["C1"]
    assert worker.starts == []
    assert supervisor._handles == {}
    assert not any(handle.alive for handle in supervisor._handles.values())
    assert supervisor._scouts == {}
    assert board.active_leases() == []
    assert supervisor._task_finished is keep_alive
    assert supervisor._halted_reason == (
        "" if keep_alive else "task_finished")


@pytest.mark.parametrize("keep_alive", [False, True])
def test_recover_start_task_finished_stops_remaining_leases(
        board, keep_alive):
    seed(board, ["C1", "C2"])
    board.acquire_lease("C1", "worker-1", ttl_seconds=600)
    board.acquire_lease("C2", "worker-2", ttl_seconds=600)
    platform = FakePlatform(board.list_challenges())
    platform.start_errors["C1"] = PlatformError(
        "task task_1 already finished", category=ERROR_TASK_FINISHED,
        status_code=409)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), active_slots=2, workers=2,
        keep_alive=keep_alive)

    supervisor._recover()

    assert platform.start_calls == ["C1"]
    assert worker.starts == []
    assert supervisor._handles == {}
    assert board.active_leases() == []
    assert supervisor._task_finished is keep_alive
    assert supervisor._halted_reason == (
        "" if keep_alive else "task_finished")


@pytest.mark.parametrize("keep_alive", [False, True])
def test_reap_orphans_close_task_finished_stops_remaining_closes(
        board, keep_alive, monkeypatch):
    seed(board, ["C1", "C2"], container_addr="nc 127.0.0.1 10001")
    for code in ("C1", "C2"):
        current = board.get_challenge(code)
        board.upsert_challenges([replace(
            current, container_status="available")])
    platform = FakePlatform(board.list_challenges())
    close_calls = []

    def fail_close(code):
        close_calls.append(code)
        raise PlatformError(
            "task task_1 already finished", category=ERROR_TASK_FINISHED,
            status_code=409)

    monkeypatch.setattr(platform, "close", fail_close)
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), keep_alive=keep_alive)

    assert supervisor._reap_orphans(platform.list_challenges()) == 0

    assert close_calls == ["C1"]
    assert supervisor._task_finished is keep_alive
    assert supervisor._halted_reason == (
        "" if keep_alive else "task_finished")


def test_orphan_close_task_finished_waits_for_a_later_successful_sync(
        board, monkeypatch):
    seed(board, ["C1", "C2"], container_addr="nc 127.0.0.1 10001")
    for code in ("C1", "C2"):
        current = board.get_challenge(code)
        board.upsert_challenges([replace(
            current, container_status="available")])
    platform = FakePlatform(board.list_challenges())
    close_calls = []

    def finish_task_on_close(code):
        close_calls.append(code)
        raise PlatformError(
            "task task_1 already finished", category=ERROR_TASK_FINISHED,
            status_code=409)

    monkeypatch.setattr(platform, "close", finish_task_on_close)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), keep_alive=True)

    summary = supervisor.tick()

    assert summary["halted"] == "task_finished"
    assert supervisor._task_finished is True
    assert supervisor._sync_ok is False
    assert close_calls == ["C1"]
    assert platform.start_calls == []
    assert worker.starts == []


@pytest.mark.parametrize("keep_alive", [False, True])
def test_close_finished_task_finished_stops_remaining_closes(
        board, keep_alive, monkeypatch, tmp_path):
    seed(board, ["C1", "C2"], container_addr="nc 127.0.0.1 10001")
    for code in ("C1", "C2"):
        current = board.get_challenge(code)
        board.upsert_challenges([replace(
            current, container_status="available")])
        board.set_challenge_status(code, "solved")
    platform = FakePlatform(board.list_challenges())
    close_calls = []

    def fail_close(code):
        close_calls.append(code)
        raise PlatformError(
            "task task_1 already finished", category=ERROR_TASK_FINISHED,
            status_code=409)

    monkeypatch.setattr(platform, "close", fail_close)
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(),
        work_root=tmp_path, keep_alive=keep_alive)

    assert supervisor.close_finished() == 0

    assert close_calls == ["C1"]
    assert supervisor._task_finished is keep_alive
    assert supervisor._halted_reason == (
        "" if keep_alive else "task_finished")


def test_handoff_clears_the_previous_workers_context_usage(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())
    supervisor.tick()
    supervisor._context_tokens["C1"] = 999_999

    assert supervisor.handoff("C1", reason="test_handoff") is True
    assert supervisor._context_tokens["C1"] == 0


def test_explicit_handoff_starts_fresh_and_archives_runtime_state(
        board, tmp_path):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), work_root=tmp_path)
    supervisor.tick()

    prior_fact = Fact(
        fact_id="fact-C1-prior-service", challenge_code="C1",
        kind="observation", statement="The prior probe received a response.",
        evidence_ref="probe.txt", source_worker="worker-1")
    board.add_fact(prior_fact)
    supervisor._reports["C1"] = [WorkerReport(
        worker_id="worker-1", challenge_code="C1",
        intent_id=worker.starts[0].intent_id, status="progress",
        facts=(prior_fact,), output_summary="The prior probe received a response.")]

    work = worker.starts[0].work_dir
    work.mkdir(parents=True, exist_ok=True)
    (work / "runtime_state.json").write_text(
        json.dumps({"challenge": "old"}), encoding="utf-8")
    with closing(sqlite3.connect(work / "runtime.sqlite3")) as runtime_db:
        runtime_db.execute("CREATE TABLE prior_runtime (value TEXT)")
        runtime_db.execute(
            "INSERT INTO prior_runtime VALUES (?)", ("old-session",))
        runtime_db.commit()

    assert supervisor.handoff("C1", reason="explicit_handoff") is True

    task = worker.starts[-1]
    assert task.fresh is True
    assert task.resume is False
    assert "The prior probe received a response." in json.dumps(task.dossier)
    _prepare_work_dir(task.work_dir, task)

    history = work / "history" / task.intent_id
    assert not (work / "runtime_state.json").exists()
    assert not (work / "runtime.sqlite3").exists()
    assert json.loads((history / "runtime_state.json").read_text(
        encoding="utf-8"))["challenge"] == "old"
    with closing(sqlite3.connect(history / "runtime.sqlite3")) as archived_db:
        assert archived_db.execute(
            "SELECT value FROM prior_runtime").fetchone() == ("old-session",)


def test_keep_alive_router_resumes_after_task_finished(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    platform.list_error = PlatformError(
        "task task_1 already finished", category=ERROR_TASK_FINISHED,
        status_code=409)
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 keep_alive=True)

    supervisor.tick()

    assert supervisor._halted_reason == ""
    assert supervisor._task_finished is True
    assert any(event["kind"] == "task_finished" for event in board.events())

    platform.list_error = None
    supervisor.tick()

    assert supervisor._task_finished is False
    assert any(event["kind"] == "task_resumed" for event in board.events())
    assert len(board.active_leases()) == 1


@pytest.mark.parametrize("trigger", ["sync", "verify"])
def test_tick_stops_at_task_finished_and_releases_active_work(
        board, tmp_path, monkeypatch, trigger):
    seed(board, ["C1", "C2"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    status_path = tmp_path / f"{trigger}-task-finished-status.json"
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), active_slots=2, workers=2,
        status_path=status_path, work_root=tmp_path / "work")
    supervisor.tick()
    assert len(board.active_leases()) == 2
    active_handles = list(supervisor._handles.values())
    commander, reviewer, flush_calls = _install_due_model_sentinels(
        supervisor, monkeypatch)

    remaining = FlagCandidate("flag{remaining}", "q2", "notes.md")
    if trigger == "sync":
        platform.list_error = PlatformError(
            "task task_1 already finished", category=ERROR_TASK_FINISHED,
            status_code=409)
        supervisor._pending["C1"] = [remaining]
    else:
        platform.submit_script.append(PlatformError(
            "task finished", category=ERROR_TASK_FINISHED, status_code=409))
        supervisor._pending["C1"] = [
            FlagCandidate("flag{first}", "q1", "notes.md"), remaining]
    supervisor._artifacts["C1"] = {"notes.md"}

    summary = supervisor.tick()

    assert summary["halted"] == "task_finished"
    assert commander.calls == reviewer.calls == 0
    assert flush_calls == []
    assert all(handle.stopped for handle in active_handles)
    assert board.active_leases() == []
    assert supervisor._pending["C1"] == [remaining]
    assert platform.submit_calls == (
        [] if trigger == "sync" else [("C1", "flag{first}")])
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["phase"] == "tick_done"
    assert board.events(kind="task_finished")

    starts_before = list(platform.start_calls)
    platform.list_error = None
    again = supervisor.tick()
    assert again["halted"] == "task_finished"
    assert platform.start_calls == starts_before
    assert commander.calls == reviewer.calls == 0
    assert flush_calls == []


def test_first_tick_task_finished_releases_persisted_worker_lease_without_recover(
        board, tmp_path, monkeypatch):
    seed(board, ["C1", "C2"])
    worker_lease = board.acquire_lease(
        "C1", "worker-persisted", ttl_seconds=600)
    submission_lease = board.acquire_lease(
        "C2", "submission:temporary", ttl_seconds=600)
    platform = NativeFakePlatform(board.list_challenges())
    platform.list_error = PlatformError(
        "task task_1 already finished", category=ERROR_TASK_FINISHED,
        status_code=409)
    worker = FakeWorker(_idle)
    status_path = tmp_path / "persisted-lease-task-finished-status.json"
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), keep_alive=False,
        status_path=status_path)
    commander, reviewer, flush_calls = _install_due_model_sentinels(
        supervisor, monkeypatch)

    assert supervisor._handles == {}
    summary = supervisor.tick()

    active_ids = {lease.lease_id for lease in board.active_leases()}
    assert summary["halted"] == "task_finished"
    assert supervisor._halted_reason == "task_finished"
    assert status_path.exists()
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert status["phase"] == "tick_done"
    assert worker_lease.lease_id not in active_ids
    assert active_ids == {submission_lease.lease_id}
    assert worker.starts == []
    assert platform.start_calls == []
    assert platform.close_calls == []
    assert platform.submit_calls == []
    assert commander.calls == reviewer.calls == 0
    assert flush_calls == []


def test_shutdown_releases_persisted_worker_lease_without_handle(
        board, monkeypatch):
    seed(board, ["C1", "C2"])
    clock = FakeClock(time.time())
    worker_lease = board.acquire_lease(
        "C1", "worker-persisted", ttl_seconds=600, now=clock())
    submission_lease = board.acquire_lease(
        "C2", "submission:temporary", ttl_seconds=600, now=clock())
    platform = FakePlatform(board.list_challenges())
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), clock)
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.teardown_vpn_tunnels",
        lambda *_args, **_kwargs: None)
    original_close = platform.close
    submission_close_failed = False

    def close_once_for_submission(code):
        nonlocal submission_close_failed
        if code == "C2" and not submission_close_failed:
            submission_close_failed = True
            platform.close_calls.append(code)
            raise PlatformError(
                "temporary close failed", category=ERROR_NETWORK,
                retryable=True)
        return original_close(code)

    platform.close = close_once_for_submission

    assert supervisor._handles == {}
    assert not supervisor._end_temporary_submission_instance(
        "C2", submission_lease, reason="test_temporary_close")
    assert supervisor._pending_submission_closes == {
        submission_lease.lease_id: "C2"}
    supervisor.shutdown(close_containers=True)

    active_ids = {lease.lease_id for lease in board.active_leases()}
    assert worker_lease.lease_id not in active_ids
    assert submission_lease.lease_id not in active_ids
    assert active_ids == set()
    assert platform.close_calls.count("C2") == 2
    assert platform.close_calls.count("C1") == 1
    assert supervisor._pending_submission_closes == {}
    assert board.get_challenge("C2").container_status == "stopped"


def test_shutdown_keeps_submission_lease_pending_when_close_retry_fails(
        board, monkeypatch):
    seed(board, ["C1"])
    clock = FakeClock(time.time())
    lease = board.acquire_lease(
        "C1", "submission:temporary", ttl_seconds=1, now=clock())
    platform = FakePlatform(board.list_challenges())

    def close_always_fails(code):
        platform.close_calls.append(code)
        raise PlatformError(
            "temporary close failed", category=ERROR_NETWORK,
            retryable=True)

    platform.close = close_always_fails
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), clock)
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.teardown_vpn_tunnels",
        lambda *_args, **_kwargs: None)

    assert not supervisor._end_temporary_submission_instance(
        "C1", lease, reason="test_temporary_close")
    renewed = next(item for item in board.active_leases()
                   if item.lease_id == lease.lease_id)
    assert renewed.expires_at > lease.expires_at
    assert supervisor._pending_submission_closes == {lease.lease_id: "C1"}

    clock.advance(5)
    supervisor.shutdown(close_containers=True)

    retained = next(item for item in board.active_leases()
                    if item.lease_id == lease.lease_id)
    assert retained.expires_at > renewed.expires_at
    assert supervisor._pending_submission_closes == {lease.lease_id: "C1"}
    assert platform.close_calls == ["C1", "C1"]


@pytest.mark.parametrize("owner_state", ["current", "alive", "unknown", "dead", "missing"])
def test_shutdown_respects_submission_lease_owner(board, monkeypatch, owner_state):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(time.time()))
    owner = {}
    if owner_state == "current":
        owner = dict(
            process_owner_id=supervisor._router_process_owner,
            process_pid=supervisor._router_process_pid,
            process_token=supervisor._router_process_token)
    elif owner_state != "missing":
        owner = dict(process_owner_id="other-router", process_pid=12345,
                     process_token="other-process-birth")
    lease = board.acquire_lease(
        "C1", "submission:temporary", ttl_seconds=600, **owner)
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.process_is_alive",
        lambda _pid, _token: {"alive": True, "unknown": None}.get(owner_state, False))
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.teardown_vpn_tunnels",
        lambda *_args, **_kwargs: None)

    supervisor.shutdown(close_containers=True)

    should_close = owner_state in {"current", "dead"}
    assert platform.close_calls == (["C1"] if should_close else [])
    assert [item.lease_id for item in board.active_leases()] == (
        [] if should_close else [lease.lease_id])


@pytest.mark.parametrize("open_challenge", [True, False])
def test_keep_alive_task_finished_only_resumes_after_successful_open_sync(
        board, tmp_path, monkeypatch, open_challenge):
    seed(board, ["C1", "C2"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    status_path = tmp_path / "keep-alive-status.json"
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), active_slots=2, workers=2,
        keep_alive=True, status_path=status_path,
        work_root=tmp_path / "keep-alive-work")
    supervisor.tick()
    active_handles = list(supervisor._handles.values())
    commander, reviewer, flush_calls = _install_due_model_sentinels(
        supervisor, monkeypatch)
    platform.list_error = PlatformError(
        "task task_1 already finished", category=ERROR_TASK_FINISHED,
        status_code=409)

    stopped = supervisor.tick()

    assert stopped["halted"] == "task_finished"
    assert supervisor._task_finished is True
    assert all(handle.stopped for handle in active_handles)
    assert board.active_leases() == []
    assert commander.calls == reviewer.calls == 0
    assert flush_calls == []

    platform.list_error = None
    starts_before = len(worker.starts)
    if not open_challenge:
        board.set_challenge_status("C1", "solved", reason="test_complete")
        board.set_challenge_status("C2", "closed", reason="test_complete")

    resumed = supervisor.tick()

    assert json.loads(status_path.read_text(encoding="utf-8"))["phase"] == "tick_done"
    if open_challenge:
        assert resumed["halted"] == ""
        assert supervisor._task_finished is False
        assert len(worker.starts) > starts_before
        assert any(event["kind"] == "task_resumed"
                   for event in board.events())
        assert reviewer.calls == 1
        assert flush_calls == [True]
    else:
        assert resumed["halted"] == "task_finished"
        assert supervisor._task_finished is True
        assert len(worker.starts) == starts_before
        assert commander.calls == reviewer.calls == 0
        assert flush_calls == []


# ---------------------------------------------------------------------------
# flag evidence gate
# ---------------------------------------------------------------------------
def test_worker_task_carries_challenge_metadata_without_a_platform_token(board):
    seed(board, ["C1"], description="find the flag on the login page")
    platform = FakePlatform(board.list_challenges())
    platform.metadata["C1"] = {
        "name": "Login", "category": "web",
        "questions": [{"id": "q1", "prompt": "flag?"}],
        "attachments": ["app.zip"],
    }
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    task = worker.starts[0]
    assert task.challenge is not None
    assert task.challenge["code"] == "C1"
    assert task.challenge["description"] == "find the flag on the login page"
    assert task.challenge["flag_count"] == 1
    assert task.challenge["questions"] == [{"id": "q1", "prompt": "flag?"}]
    assert task.challenge["attachments"] == ["app.zip"]
    assert platform.token not in json.dumps(task.to_dict())
    assert "BENCHMARK_TOKEN" not in json.dumps(task.to_dict())


def test_status_snapshot_exposes_router_and_workers(board, tmp_path):
    seed(board, ["C1", "C2"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["C1"] = {
        "name": "Login", "category": "web",
        "description": "login portal",
        "prerequisites": ["C0"],
    }
    worker = FakeWorker(_idle)
    status_path = tmp_path / "router_status.json"
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 status_path=status_path)

    supervisor.tick()

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["active_slots"] == 3
    assert payload["max_workers"] == 5
    assert payload["active_leases"] == 2
    assert len(payload["workers"]) == 5
    assert payload["workers"][0]["state"] == "running"
    assert payload["workers"][-1]["state"] == "reserve"
    assert {item["code"] for item in payload["challenges"]} == {"C1", "C2"}
    assert payload["dependencies"] == [{"challenge": "C1", "requires": ["C0"]}]
    c1 = next(item for item in payload["challenges"] if item["code"] == "C1")
    assert c1["prerequisites"] == ["C0"]
    worker_c1 = next(item for item in payload["workers"]
                     if item.get("challenge_code") == "C1")
    assert worker_c1["summary"]["name"] == "Login"
    assert worker_c1["summary"]["scenario"] == "login portal"
    assert "BENCHMARK_TOKEN" not in json.dumps(payload)


def test_stopped_workers_keep_terminal_snapshot_and_restore_after_restart(
        board, tmp_path):
    seed(board, ["C1", "C2"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False, context_tokens=321)
    status_path = tmp_path / "terminal-router-status.json"
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), active_slots=2, workers=2,
        status_path=status_path, work_root=tmp_path / "work")
    supervisor.tick()
    active = supervisor.status_snapshot()["workers"]
    assert [item["state"] for item in active] == ["running", "running"]
    assert all(item["work_dir"] for item in active)

    platform.list_error = PlatformError(
        "task finished", category=ERROR_TASK_FINISHED, status_code=409)
    supervisor.tick()

    payload = json.loads(status_path.read_text(encoding="utf-8"))
    assert payload["active_workers"] == 0
    assert len(payload["workers"]) == 2
    for item in payload["workers"]:
        assert item["state"] == "stopped"
        assert item["stop_reason"] == "task_finished"
        assert item["mode"] in {"scout", "solve"}
        assert item["challenge_code"]
        assert item["intent_id"]
        assert item["work_dir"]
        assert item["alive"] is False
        assert item["pid"] is None
        assert item["context_tokens"] == 321
        assert item["summary"]["challenge_code"] == item["challenge_code"]

    before = dict(supervisor.status_snapshot()["workers"][0])
    supervisor._stop_handle("worker-1", "duplicate_stop", release_lease=False)
    assert supervisor.status_snapshot()["workers"][0] == before

    restarted = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), active_slots=2,
        workers=2, status_path=status_path, work_root=tmp_path / "work")
    restored = restarted.status_snapshot()["workers"]
    assert [item["worker_id"] for item in restored] == ["worker-1", "worker-2"]
    assert all(item["state"] == "stopped" for item in restored)
    assert all(item["work_dir"] for item in restored)
    assert all(item["pid"] is None and item["alive"] is False
               for item in restored)


def test_terminal_snapshot_survives_a_retained_lease(board, tmp_path):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False, context_tokens=88)
    clock = FakeClock()
    supervisor = make_supervisor(
        board, platform, worker, clock, active_slots=1, workers=1,
        work_root=tmp_path / "work")
    supervisor.tick()
    clock.advance(7.5)

    supervisor._stop_handle(
        "worker-1", "lease_missing", release_lease=False)

    assert len(board.active_leases()) == 1
    snapshot = supervisor.status_snapshot()
    row = snapshot["workers"][0]
    assert row["state"] == "stopped"
    assert row["stop_reason"] == "lease_missing"
    assert row["alive"] is False and row["pid"] is None
    assert row["challenge_code"] == "C1"
    assert row["work_dir"]
    assert row["elapsed_seconds"] == 7.5
    assert row["context_tokens"] == 88
    assert row["summary"]["lease_id"] == snapshot["leases"][0]["lease_id"]
    assert row["summary"]["attempts"] == 0
    assert "tool_calls" in row["summary"]


def test_stopped_scout_without_a_lease_keeps_the_full_summary(
        board, tmp_path):
    seed(board, ["C1"], description="login portal")
    supervisor = make_supervisor(
        board, NativeFakePlatform(board.list_challenges()),
        FakeWorker(_idle, auto_stop=False),
        FakeClock(), active_slots=1, workers=1,
        work_root=tmp_path / "work")
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1",
        intent_id="scout:C1", work_dir=tmp_path / "work" / "scout",
        mode="scout", hypothesis="compare login responses",
        challenge={"name": "Login", "category": "web"})

    assert supervisor._start_handle(task) is not None
    supervisor._clock.advance(9.0)
    supervisor._stop_handle(
        "worker-1", "reclaimed_for_active_slot", release_lease=False)

    row = supervisor.status_snapshot()["workers"][0]
    assert row["state"] == "stopped"
    assert row["mode"] == "scout"
    assert row["elapsed_seconds"] == 9.0
    assert row["work_seconds"] == 9.0
    assert row["summary"]["name"] == "Login"
    assert row["summary"]["category"] == "web"
    assert row["summary"]["lease_id"] == ""
    assert row["summary"]["attempts"] == 0
    assert row["summary"]["tool_calls"] == 0
    assert row["summary"]["tools"] == []
    assert row["summary"]["commands"] == []
    assert row["summary"]["facts"] == []
    assert row["summary"]["last_summary"] == ""


def test_corrupt_terminal_status_rows_do_not_break_startup(
        board, tmp_path):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    status_path = tmp_path / "corrupt-status.json"

    status_path.write_text(json.dumps({
        "schema": 1, "db": "bad\x00path", "workers": [{
            "worker_id": "worker-1", "state": "stopped",
            "work_dir": str(tmp_path / "work")}],
    }), encoding="utf-8")
    make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), workers=1,
        status_path=status_path, work_root=tmp_path / "work")

    status_path.write_text(json.dumps({
        "schema": 1, "db": str(board.path), "max_workers": 1,
        "workers": [{
            "worker_id": "worker-1", "state": "stopped",
            "mode": "solve", "work_dir": str(tmp_path / "work"),
            "elapsed_seconds": 10**400, "context_tokens": 4,
            "summary": {"oversized": "x" * 70000}}],
    }), encoding="utf-8")
    degraded = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), workers=1,
        status_path=status_path, work_root=tmp_path / "work")
    restored = degraded.status_snapshot()["workers"][0]
    assert restored["state"] == "stopped"
    assert restored["work_dir"] == str(tmp_path / "work")
    assert restored["elapsed_seconds"] == 0.0
    assert restored["context_tokens"] == 4
    assert len(json.dumps(
        restored["summary"], ensure_ascii=False).encode("utf-8")) <= 32768

    status_path.write_text(json.dumps({
        "schema": 1, "db": str(board.path), "workers": [{
            "worker_id": "worker-1", "state": "stopped",
            "mode": "solve", "work_dir": str(tmp_path / "work"),
            "elapsed_seconds": 10**400, "context_tokens": True,
            "stopped_at": 10**400, "summary": {}}],
    }), encoding="utf-8")
    safe = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), workers=1,
        status_path=status_path, work_root=tmp_path / "work")
    restored = safe.status_snapshot()["workers"][0]
    assert restored["state"] == "stopped"
    assert restored["elapsed_seconds"] == 0.0
    assert restored["context_tokens"] == 0
    assert restored["stopped_at"] is None


def test_terminal_event_recovers_when_status_json_is_still_running(
        board, tmp_path):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    status_path = tmp_path / "stale-running-status.json"
    supervisor = make_supervisor(
        board, platform,
        FakeWorker(_idle, auto_stop=False, context_tokens=654),
        FakeClock(), active_slots=1, workers=1,
        status_path=status_path, work_root=tmp_path / "work")
    supervisor.tick()
    stale = json.loads(status_path.read_text(encoding="utf-8"))
    assert stale["workers"][0]["state"] == "running"

    supervisor._stop_handle(
        "worker-1", "task_finished", release_lease=False)

    stale = json.loads(status_path.read_text(encoding="utf-8"))
    assert stale["workers"][0]["state"] == "running"
    event = board.events(kind="worker_stopped")[-1]["payload"]
    assert event["work_dir"]
    assert event["context_tokens"] == 654

    restarted = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(),
        active_slots=1, workers=1, status_path=status_path,
        work_root=tmp_path / "work")
    row = restarted.status_snapshot()["workers"][0]
    assert row["state"] == "stopped"
    assert row["work_dir"] == event["work_dir"]
    assert row["mode"] == event["mode"]
    assert row["intent_id"] == event["intent_id"]
    assert row["context_tokens"] == 654
    assert row["alive"] is False
    assert row["pid"] is None


def test_terminal_snapshot_is_published_before_handle_cleanup(
        board, tmp_path):
    seed(board, ["C1"])
    supervisor = make_supervisor(
        board, NativeFakePlatform(board.list_challenges()),
        FakeWorker(_idle, auto_stop=False), FakeClock(),
        active_slots=1, workers=1, work_root=tmp_path / "work")
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1",
        intent_id="scout:worker-1:C1", work_dir=tmp_path / "work" / "scout",
        mode="scout")
    handle = supervisor._start_handle(task)
    observed = []
    original_stop = handle.stop

    def probe_status(reason=""):
        observed.append(supervisor.status_snapshot()["workers"][0])
        original_stop(reason)

    handle.stop = probe_status
    supervisor._stop_handle(
        "worker-1", "reclaimed_for_active_slot", release_lease=False)

    assert observed
    assert observed[0]["state"] == "stopped"
    assert observed[0]["work_dir"] == str(task.work_dir)
    assert observed[0]["stop_reason"] == "reclaimed_for_active_slot"


def test_unleased_worker_elapsed_does_not_accumulate_across_runs(
        board, tmp_path):
    seed(board, ["C1"])
    clock = FakeClock()
    supervisor = make_supervisor(
        board, NativeFakePlatform(board.list_challenges()),
        FakeWorker(_idle, auto_stop=False), clock,
        active_slots=1, workers=1, work_root=tmp_path / "work")
    first_task = WorkerTask(
        worker_id="worker-1", challenge_code="C1",
        intent_id="scout:worker-1:first",
        work_dir=tmp_path / "work" / "first", mode="scout")
    second_task = WorkerTask(
        worker_id="worker-1", challenge_code="C1",
        intent_id="scout:worker-1:second",
        work_dir=tmp_path / "work" / "second", mode="scout")

    supervisor._start_handle(first_task)
    clock.advance(5.0)
    supervisor._stop_handle(
        "worker-1", "worker_exited", release_lease=False)
    first = supervisor.status_snapshot()["workers"][0]
    assert first["elapsed_seconds"] == 5.0
    assert first["work_seconds"] == 5.0

    clock.advance(10.0)
    supervisor._start_handle(second_task)
    clock.advance(7.0)
    supervisor._stop_handle(
        "worker-1", "worker_exited", release_lease=False)
    second = supervisor.status_snapshot()["workers"][0]
    assert second["work_dir"] == str(second_task.work_dir)
    assert second["elapsed_seconds"] == 7.0
    assert second["work_seconds"] == 12.0
    assert board.worker_work_seconds()["worker-1"] == 12.0


def test_oversized_terminal_summary_and_commands_are_bounded(
        board, tmp_path):
    seed(board, ["C1"])
    status_path = tmp_path / "bound-status.json"
    supervisor = make_supervisor(
        board, NativeFakePlatform(board.list_challenges()),
        FakeWorker(_idle, auto_stop=False, context_tokens=77),
        FakeClock(), active_slots=1, workers=1,
        status_path=status_path, work_root=tmp_path / "work")
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1",
        intent_id="solve:worker-1:C1", work_dir=tmp_path / "work" / "solve")
    handle = supervisor._start_handle(task)
    supervisor._ingest_report(
        handle, WorkerReport(
            worker_id="worker-1", challenge_code="C1",
            intent_id=task.intent_id, status="progress",
            commands=("command " + "x" * 100_000,),
            output_summary="summary " + "y" * 100_000,
            context_tokens=77))
    supervisor._stop_handle(
        "worker-1", "task_finished", release_lease=False)

    row = supervisor.status_snapshot()["workers"][0]
    assert len(json.dumps(
        row["summary"], ensure_ascii=False).encode("utf-8")) <= 32768
    assert row["summary"]["commands"] == ["command " + "x" * 1016]
    assert len(row["summary"]["last_summary"]) == 800
    event = board.events(kind="worker_stopped")[-1]["payload"]
    assert len(json.dumps(
        event, ensure_ascii=False).encode("utf-8")) <= 65536

    status = supervisor.status_snapshot()
    status["workers"][0]["summary"] = {
        "commands": ["z" * 100_000],
        "last_summary": "w" * 100_000,
    }
    status_path.write_text(
        json.dumps(status, ensure_ascii=False), encoding="utf-8")
    restarted = make_supervisor(
        board, NativeFakePlatform(board.list_challenges()),
        FakeWorker(_idle), FakeClock(), active_slots=1, workers=1,
        status_path=status_path, work_root=tmp_path / "work")
    restored = restarted.status_snapshot()["workers"][0]
    assert restored["state"] == "stopped"
    assert restored["work_dir"] == str(task.work_dir)
    assert restored["context_tokens"] == 77
    assert len(json.dumps(
        restored["summary"], ensure_ascii=False).encode("utf-8")) <= 32768


def test_duplicate_worker_ids_restore_first_slot_deterministically(
        board, tmp_path):
    seed(board, ["C1"])
    status_path = tmp_path / "duplicate-status.json"
    first_dir = tmp_path / "work" / "first"
    status_path.write_text(json.dumps({
        "schema": 1, "db": str(board.path), "max_workers": 2,
        "workers": [
            {"worker_id": "worker-1", "state": "stopped", "mode": "solve",
             "challenge_code": "C1", "intent_id": "first",
             "work_dir": str(first_dir), "elapsed_seconds": 3.0,
             "context_tokens": 11, "alive": False, "pid": None},
            {"worker_id": "worker-1", "state": "stopped", "mode": "scout",
             "challenge_code": "C1", "intent_id": "duplicate",
             "work_dir": str(tmp_path / "work" / "duplicate"),
             "elapsed_seconds": 99.0, "context_tokens": 99,
             "alive": False, "pid": None},
            {"worker_id": "worker-2", "state": "reserve"},
            {"worker_id": "worker-99", "state": "stopped", "mode": "solve",
             "work_dir": str(tmp_path / "work" / "invalid")},
        ],
    }), encoding="utf-8")

    supervisor = make_supervisor(
        board, NativeFakePlatform(board.list_challenges()),
        FakeWorker(_idle), FakeClock(), active_slots=1, workers=2,
        status_path=status_path, work_root=tmp_path / "work")
    rows = supervisor.status_snapshot()["workers"]

    assert [row["worker_id"] for row in rows] == ["worker-1", "worker-2"]
    assert rows[0]["intent_id"] == "first"
    assert rows[0]["work_dir"] == str(first_dir)
    assert rows[0]["elapsed_seconds"] == 3.0
    assert rows[0]["context_tokens"] == 11
    assert rows[1]["state"] == "reserve"


def test_worker_timeout_override_is_carried_in_the_task(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 worker_timeout_seconds=1800)

    supervisor.tick()

    task = worker.starts[0]
    assert task.timeout_seconds == 1800
    assert task.to_dict()["timeout_seconds"] == 1800


def test_flag_candidate_is_submitted_by_router_and_solves_the_challenge(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker([{
        "status": "progress",
        "facts": [{"fact_id": "f1", "kind": "confirmed",
                   "statement": "login page exists", "evidence_ref": "notes.md"}],
        "flags": [{"value": "flag{abc12345}", "question_id": "q1",
                   "evidence_ref": "notes.md"}],
        "artifacts": ["notes.md"],
        "commands": ["curl /login"],
        "context_tokens": 1234,
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start worker-1
    supervisor.tick()   # Router submits the candidate through its adapter
    assert platform.submit_calls == [("C1", "flag{abc12345}")]
    challenge = board.get_challenge("C1")
    assert challenge.correct_flags == 1
    assert challenge.status == "solved"
    supervisor.tick()   # close the completed instance

    assert platform.submit_calls == [("C1", "flag{abc12345}")]
    challenge = board.get_challenge("C1")
    assert challenge.correct_flags == 1
    assert challenge.status == "solved"
    assert "C1" in platform.close_calls
    assert [fact for fact in board.facts("C1")
            if fact.kind == "flag_correct"]
    assert supervisor.metrics["solved"] == 1
    assert supervisor.metrics["input_tokens"] == 1234


def test_a_recorded_candidate_never_marks_the_challenge_correct(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    candidate = FlagCandidate("flag{maybe-wrong}", "q1", "notes.md")
    worker = FakeWorker([{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": "flag{maybe-wrong}", "question_id": "q1",
                   "evidence_ref": "notes.md"}],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start worker-1
    supervisor.tick()   # record the candidate without a configured adapter

    challenge = board.get_challenge("C1")
    assert challenge.correct_flags == 0
    assert challenge.status != "solved"
    assert not [fact for fact in board.facts("C1")
                if fact.kind == "flag_correct"]
    assert platform.submit_calls == []
    recorded = [event for event in board.events(kind="flag_candidate_recorded")]
    assert recorded
    assert board.flag_attempt_status("C1", "q1", "flag{maybe-wrong}") == "recorded"

    # A repeated local candidate remains unconfirmed and does not create a
    # platform result or wrong-answer attempt.
    verifier = FlagVerifier(board, platform)
    for _ in range(2):
        result = verifier.submit(
            "C1", candidate, worker_artifacts=["notes.md"], worker_id="worker-1")
        assert result.status == "unconfirmed"
        assert "already" in result.reason
    assert board.get_challenge("C1").correct_flags == 0
    assert not [fact for fact in board.facts("C1")
                if fact.kind == "flag_correct"]
    assert platform.submit_calls == []


def test_router_acceptance_persists_fact_and_solves_challenge(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker([{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": "flag{was-accepted}", "question_id": "q1",
                   "evidence_ref": "notes.md"}],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start worker-1
    supervisor.tick()   # Router submits the candidate through the adapter

    challenge = board.get_challenge("C1")
    assert challenge.correct_flags == 1
    assert challenge.status == "solved"
    assert platform.submit_calls == [("C1", "flag{was-accepted}")]
    assert len([fact for fact in board.facts("C1")
                if fact.kind == "flag_correct"]) == 1
    assert board.events(kind="flag_verified")
    assert supervisor.metrics["solved"] == 1


def test_flag_without_evidence_never_reaches_the_platform(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker([{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": "flag{nosource}", "question_id": "q1",
                   "evidence_ref": "not-on-the-board"}],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start worker-1
    supervisor.tick()   # reject the candidate before it reaches the platform

    assert platform.submit_calls == []
    assert board.get_challenge("C1").correct_flags == 0
    assert board.get_challenge("C1").status != "solved"
    invalid = [event for event in board.events(kind="flag_invalid")]
    assert invalid
    assert invalid[-1]["payload"]["status"] == "invalid"
    assert "reason" not in invalid[-1]["payload"]


def test_exited_worker_is_polled_before_its_lease_is_reaped(board):
    """A process that exits between ticks must still deliver result.json."""

    class ExitedHandle:
        def __init__(self, task):
            self.task = task
            self.worker_id = task.worker_id
            self.challenge_code = task.challenge_code
            self._polled = False
            self.stopped = False

        @property
        def alive(self):
            return False

        @property
        def context_tokens(self):
            return 5

        def poll(self):
            if self._polled:
                return None
            self._polled = True
            return WorkerReport(
                worker_id=self.worker_id, challenge_code=self.challenge_code,
                intent_id=self.task.intent_id, status="progress",
                flags=(FlagCandidate("flag{lastwrite}", "q1", "notes.md"),),
                artifacts=("notes.md",))

        def stop(self, reason=""):
            self.stopped = True

        def kill(self):
            self.stopped = True

    class ExitedWorker:
        def __init__(self):
            self.handles = []

        def start(self, task):
            handle = ExitedHandle(task)
            self.handles.append(handle)
            return handle

    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = ExitedWorker()
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start; the handle already reports itself as dead
    supervisor.tick()   # reap must not swallow the final report

    assert worker.handles[0].stopped is True
    assert platform.submit_calls == []
    assert board.get_challenge("C1").status != "solved"
    assert board.flag_attempt_status("C1", "q1", "flag{lastwrite}") == "recorded"
    assert any(event["kind"] == "flag_candidate_recorded"
               for event in board.events())


def test_worker_reported_done_does_not_close_the_challenge(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())

    def script(task, index):
        if task.worker_id == "worker-1" and index == 0:
            return {"status": "solved", "output_summary": "I am done"}
        return None

    worker = FakeWorker(script)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start worker-1
    supervisor.tick()   # ingest the DONE claim; it is not a receipt

    challenge = board.get_challenge("C1")
    assert challenge.status != "solved"
    assert challenge.correct_flags == 0
    assert platform.close_calls == []
    claimed = [event for event in board.events(kind="worker_claimed_solved")]
    assert claimed and claimed[-1]["payload"]["flags"] == 0


# ---------------------------------------------------------------------------
# stagnation and handoff
# ---------------------------------------------------------------------------
def test_time_without_progress_keeps_the_same_worker(board):
    seed(board, ["C1"], container_addr="nc 10.0.0.7 31337")
    platform = FakePlatform(board.list_challenges())

    def script(task, index):
        if index == 0:
            return {
                "status": "progress",
                "facts": [{"fact_id": "f1", "kind": "confirmed",
                           "statement": "login page exists",
                           "evidence_ref": "notes.md"}],
                "artifacts": ["notes.md"],
            }
        return None

    worker = FakeWorker(script)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock)

    supervisor.tick()   # start worker-1
    supervisor.tick()   # ingest the fact
    old_handle = worker.handles[0]
    clock.advance(301)
    supervisor.tick()   # time alone must not hand off

    assert old_handle.stopped is False
    assert len(worker.starts) == 1
    assert platform.start_calls == ["C1"]
    assert supervisor.metrics["handoff"] == 0
    assert not any(event["kind"] == "handoff" for event in board.events())


def _command_state_payload(worker_id, worker_generation, sequence=1,
                           action="handoff"):
    return {
        "challenge_code": "C1",
        "worker_id": worker_id,
        "worker_generation": worker_generation,
        "command_state": {
            "command_sequence": sequence,
            "tool": "bash",
            "action": action,
            "reason": "repeated_command_after_review",
            "command_class": "exploration_bash",
            "weight": 3.25,
            "stall_score": 7.75,
            "threshold": 6.25,
            "consecutive_no_progress": 3,
            "repeat_count": 3,
            "next_check_in": 0,
            "command_digest": "a" * 64,
            "output_digest": "b" * 64,
            "progress_kind": "none",
        },
    }


def test_command_stagnation_handoff_ignores_late_worker_then_parks(board, tmp_path):
    from oi_core.orchestration import MailboxStore

    seed(board, ["C1"], container_addr="nc 127.0.0.1 31337")
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False)
    mailbox = MailboxStore(tmp_path / "command-state.sqlite3")
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), mailbox=mailbox)
    try:
        supervisor.tick()
        old_worker = supervisor._lease_for("C1").worker_id
        old_generation = supervisor._worker_generations[old_worker]
        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload(old_worker, old_generation))

        decisions = supervisor.decide()
        assert any(item.action == "handoff"
                   and item.reason == "command_stagnation_handoff"
                   for item in decisions)
        assert supervisor.metrics["handoff"] == 1
        current_worker = supervisor._lease_for("C1").worker_id
        assert current_worker != old_worker
        current_generation = supervisor._worker_generations[current_worker]

        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload(
                         old_worker, old_generation, sequence=99))
        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload(
                         current_worker, current_generation, action="park"))
        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload(current_worker, "A" * 32))
        stale_decisions = supervisor.decide()
        assert all(item.action == "continue" for item in stale_decisions)
        assert all(state["worker_id"] != old_worker
                   for state in supervisor._command_state_history)
        rejections = board.events(kind="router_command_state_rejected")
        assert any(event["payload"].get("worker_id") == old_worker
                   and event["payload"]["reason"] == "stale_generation"
                   for event in rejections)
        assert sum(event["payload"]["reason"] == "invalid_payload"
                   for event in rejections) == 2

        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload(current_worker,
                                                    current_generation))
        parked_decisions = supervisor.decide()
        assert any(item.action == "park"
                   and item.reason == "command_stagnation_already_handed_off"
                   for item in parked_decisions)
    finally:
        mailbox.close()


def test_restarted_worker_slot_rejects_previous_generation(board, tmp_path):
    from oi_core.orchestration import MailboxStore

    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False)
    mailbox = MailboxStore(tmp_path / "command-restart.sqlite3")
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), mailbox=mailbox)
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "work" / "C1", budget_seconds=300)

    try:
        board.acquire_lease("C1", "worker-1")
        first = supervisor._start_handle(task)
        assert first is not None
        first_generation = supervisor._worker_generations["worker-1"]
        assert first.task.worker_generation == first_generation
        assert worker.starts[0] is first.task
        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload("worker-1", first_generation))
        supervisor._drain_worker_messages()
        assert len(supervisor._command_state_history) == 1
        first_state = supervisor._command_state_history[0]

        supervisor._stop_handle("worker-1", "test_restart", release_lease=False)
        assert supervisor._command_state_history == []
        assert "worker-1" not in supervisor._worker_generations

        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload("worker-1", first_generation,
                                                    sequence=2))
        supervisor._drain_worker_messages()
        assert supervisor._command_state_history == []
        assert len(board.events(kind="router_command_state_rejected")) == 1

        restarted = supervisor._start_handle(task)
        assert restarted is not None and restarted is not first
        current_generation = supervisor._worker_generations["worker-1"]
        assert current_generation != first_generation
        assert restarted.task.worker_generation == current_generation
        assert worker.starts[1] is restarted.task
        assert supervisor._command_state_history == []

        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload("worker-1", current_generation,
                                                    action="continue"))
        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload("worker-1", first_generation,
                                                    sequence=3))
        supervisor._drain_worker_messages()
        history = supervisor._command_state_history
        assert [(state["worker_generation"], state["action"])
                for state in history] == [(current_generation, "continue")]
        challenge = board.get_challenge("C1")
        assert supervisor._signals(challenge).command_stalled is False
        history.append(first_state)
        assert supervisor._signals(challenge).command_stalled is False
        history.pop()
        rejections = board.events(kind="router_command_state_rejected")
        assert [event["payload"]["reason"] for event in rejections] == [
            "stale_generation", "stale_generation"]

        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload("worker-1", current_generation,
                                                    sequence=2))
        supervisor._drain_worker_messages()
        assert supervisor._signals(challenge).command_stalled is True
    finally:
        mailbox.close()


def test_command_stagnation_signal_clears_after_new_reported_fact(board, tmp_path):
    from oi_core.orchestration import MailboxStore

    seed(board, ["C1"], container_addr="nc 127.0.0.1 31337")
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False)
    mailbox = MailboxStore(tmp_path / "command-progress.sqlite3")
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), mailbox=mailbox)
    try:
        supervisor.tick()
        worker_id = supervisor._lease_for("C1").worker_id
        generation = supervisor._worker_generations[worker_id]
        mailbox.post("router", sender="C1", kind="command_state",
                     payload=_command_state_payload(worker_id, generation))
        supervisor._drain_worker_messages()
        challenge = board.get_challenge("C1")
        assert supervisor._signals(challenge).command_stalled is True

        handle = supervisor._handles[worker_id]
        fact = Fact(
            fact_id="command-progress-fact", challenge_code="C1",
            kind="observation", statement="A new response was observed.",
            evidence_ref="notes.md", source_worker=worker_id)
        supervisor._ingest_report(handle, WorkerReport(
            worker_id=worker_id, challenge_code="C1",
            intent_id=handle.task.intent_id, status="progress",
            facts=(fact,), output_summary="A new response was observed."))
        assert supervisor._signals(challenge).command_stalled is False
    finally:
        mailbox.close()


def test_pending_flag_and_duplicate_intent_precede_command_stagnation():
    from adapters.ctf.ctf_router.stagnation import (
        StagnationSignals, evaluate,
    )

    pending = evaluate(StagnationSignals(
        pending_flags=1, command_stalled=True))
    duplicate = evaluate(StagnationSignals(
        duplicate_intent=True, command_stalled=True))
    first_stall = evaluate(StagnationSignals(command_stalled=True))
    repeat_stall = evaluate(StagnationSignals(
        command_stalled=True, already_handoff=True))
    assert pending.action == "verify"
    assert duplicate.action == "handoff"
    assert duplicate.reason == "duplicate_intent"
    assert first_stall.action == "handoff"
    assert first_stall.reason == "command_stagnation_handoff"
    assert repeat_stall.action == "park"
    assert repeat_stall.reason == "command_stagnation_already_handed_off"


def test_replay_reopens_a_platform_solved_challenge(board, monkeypatch):
    monkeypatch.setenv("CTF_REPLAY_CODES", "C1")
    seed(board, ["C1"])
    remote = replace(board.get_challenge("C1"), correct_flags=1,
                     status="solved")
    board.upsert_challenges([remote])
    platform = FakePlatform([remote])
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    reopened = board.get_challenge("C1")
    assert reopened.status in {"open", "leased"}
    assert reopened.correct_flags == 0
    assert worker.starts and worker.starts[0].challenge_code == "C1"
    assert any(event["kind"] == "challenge_reopened_for_replay"
               for event in board.events())

    board.add_fact(Fact(
        fact_id="flag:C1:done", challenge_code="C1", kind="flag_correct",
        statement="FLAG{done}", evidence_ref="notes.md",
        source_worker="worker-1", confidence=1.0))
    supervisor._replay_done.update(supervisor._replay_completed())
    supervisor.sync_challenges()

    assert board.get_challenge("C1").status != "open"


def test_replay_claim_closes_a_checker_challenge(board, monkeypatch):
    monkeypatch.setenv("CTF_REPLAY_CODES", "C1")
    seed(board, ["C1"])
    remote = replace(board.get_challenge("C1"), correct_flags=1,
                     status="solved")
    board.upsert_challenges([remote])
    platform = FakePlatform([remote])
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())
    supervisor._claimed_solved.add("C1")

    supervisor.sync_challenges()

    assert board.get_challenge("C1").status == "solved"
    assert board.get_challenge("C1").correct_flags == 1
    assert not any(event["kind"] == "challenge_reopened_for_replay"
                   for event in board.events())


def test_vpn_failure_does_not_block_the_worker(board, tmp_path, monkeypatch):
    seed(board, ["C1"], container_addr="nc 127.0.0.1 12345")
    platform = FakePlatform(board.list_challenges())
    platform.vpn_config = lambda _code: "[Interface]\nAddress = 1.2.3.4/32\n[Peer]\nPublicKey = x\n"

    class Result:
        returncode = 1
        stdout = ""
        stderr = "Access is denied."

    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.subprocess.run",
        lambda *args, **kwargs: Result())
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 work_root=tmp_path)

    supervisor.tick()

    assert worker.starts
    assert any(event["kind"] == "vpn_setup_failed" for event in board.events())


def test_vpn_ready_event_is_emitted_after_a_successful_setup(board, tmp_path, monkeypatch):
    seed(board, ["C1"], container_addr="nc 127.0.0.1 12345")
    platform = FakePlatform(board.list_challenges())
    platform.vpn_config = lambda _code: "[Interface]\nAddress = 1.2.3.4/32\n[Peer]\nPublicKey = x\n"

    class Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.subprocess.run",
        lambda *args, **kwargs: Result())
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 work_root=tmp_path)

    supervisor.tick()

    assert any(event["kind"] == "vpn_ready" for event in board.events())
    assert list((tmp_path / "vpn").glob("vpn-C1-*.conf"))


def test_wireguard_endpoint_is_resolved_before_install(board, tmp_path,
                                                       monkeypatch):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 work_root=tmp_path)

    class Result:
        def __init__(self, stdout="", returncode=0, stderr=""):
            self.stdout = stdout
            self.returncode = returncode
            self.stderr = stderr

    def fake_run(argv, **_kwargs):
        if argv and argv[0] == "nslookup":
            return Result(
                "Server: 1.1.1.1\nAddress: 1.1.1.1\n\n"
                "Name: node1.tpctf.ctfy.run\nAddress: 5.6.7.8\n")
        return Result()

    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.subprocess.run", fake_run)
    config = ("[Interface]\nAddress = 172.16.1.254/32\n"
              "[Peer]\nPublicKey = key\n"
              "Endpoint = node1.tpctf.ctfy.run:41000\n"
              "AllowedIPs = 172.16.1.0/24\n")

    rewritten = supervisor._rewrite_wireguard_endpoint(config)

    assert "Endpoint = 5.6.7.8:41000" in rewritten
    assert "node1.tpctf.ctfy.run" not in rewritten


def test_vpn_resolution_rewrites_internal_hosts_to_tunnel_ips(
        board, tmp_path, monkeypatch):
    seed(board, ["C1"], container_addr="host.internal:8080")
    platform = FakePlatform(board.list_challenges())
    platform.metadata["C1"] = {
        "category": "web", "description": "connect to the web service"}
    platform.vpn_config = lambda _code: (
        "[Interface]\nAddress = 172.16.1.254/32\n"
        "DNS = 172.16.1.3\n[Peer]\nPublicKey = x\n")

    class Result:
        def __init__(self, stdout="", returncode=0, stderr=""):
            self.stdout = stdout
            self.returncode = returncode
            self.stderr = stderr

    def fake_run(argv, **_kwargs):
        if argv and argv[0] == "nslookup":
            return Result(
                "Server: 172.16.1.3\nAddress: 172.16.1.3\n\n"
                "Name: host.internal\nAddress: 172.16.1.2\n")
        return Result()

    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.subprocess.run", fake_run)
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 work_root=tmp_path)

    updated = supervisor._ensure_vpn(board.get_challenge("C1"))

    assert updated.container_addr == "172.16.1.2:8080"
    assert board.get_challenge("C1").container_addr == "172.16.1.2:8080"
    assert any(event["kind"] == "vpn_address_resolved"
               for event in board.events())

    # A platform listing restores the original host name. The cached
    # resolver result must be reapplied without another DNS probe.
    board.upsert_challenges([replace(
        board.get_challenge("C1"), container_addr="host.internal:8080")])
    refreshed = supervisor._ensure_vpn(board.get_challenge("C1"))
    assert refreshed.container_addr == "172.16.1.2:8080"


def test_journal_error_forces_the_next_local_worker_to_start_fresh(board, tmp_path):
    seed(board, ["LOC1"], description="offline binary attachment")
    platform = FakePlatform(board.list_challenges())
    platform.metadata["LOC1"] = {
        "category": "reverse", "description": "offline binary attachment",
        "attachments": ["loc1.zip"],
    }
    worker = FakeWorker([{
        "status": "error", "output_summary": "stop_reason=runtime_journal_invalid",
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 work_root=tmp_path)

    supervisor.tick()   # start worker 1
    supervisor.tick()   # ingest the journal error
    supervisor.tick()   # start worker 2

    assert len(worker.starts) >= 2
    assert worker.starts[0].fresh is True
    assert worker.starts[1].fresh is True
    assert worker.starts[1].resume is False


def test_local_worker_is_not_handed_off_for_stagnation(board):
    seed(board, ["LOC1"], description="offline binary attachment")
    platform = FakePlatform(board.list_challenges())
    platform.metadata["LOC1"] = {
        "category": "reverse", "description": "offline binary attachment",
        "attachments": ["loc1.zip"],
    }
    worker = FakeWorker(_idle, auto_stop=False)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock)

    supervisor.tick()
    assert len(worker.starts) == 1
    clock.advance(301)
    supervisor.tick()

    assert len(worker.starts) == 1
    assert supervisor.metrics["handoff"] == 0
    assert board.get_challenge("LOC1").status != "parked"
    assert not any(event["kind"] == "handoff" for event in board.events())


# ---------------------------------------------------------------------------
# restart recovery
# ---------------------------------------------------------------------------
def test_restart_recovers_leases_without_repeating_start(board, tmp_path):
    db_path = tmp_path / "restart.sqlite3"
    first = RouterBoard(db_path)
    try:
        seed(first, ["C1"])
        platform = FakePlatform(first.list_challenges())
        clock = FakeClock()
        worker = FakeWorker(_idle)
        supervisor = make_supervisor(first, platform, worker, clock)
        supervisor.tick()
        assert platform.start_calls == ["C1"]
        lease_id = first.active_leases()[0].lease_id
    finally:
        first.close()

    second = RouterBoard(db_path)
    try:
        platform = FakePlatform(second.list_challenges())
        worker = FakeWorker(_idle)
        supervisor = make_supervisor(second, platform, worker, FakeClock())
        supervisor.tick()

        assert platform.start_calls == []
        assert len(worker.starts) == 1
        assert worker.starts[0].resume is True
        assert worker.starts[0].fresh is False
        assert [lease.lease_id for lease in second.active_leases()] == [lease_id]
        assert supervisor.metrics["recovered"] == 1
    finally:
        second.close()


def test_restart_does_not_repeat_router_submit_or_close(board, tmp_path):
    db_path = tmp_path / "restart-solved.sqlite3"
    first = RouterBoard(db_path)
    try:
        seed(first, ["C1"])
        platform = NativeFakePlatform(first.list_challenges())
        worker = FakeWorker([{
            "status": "progress", "artifacts": ["notes.md"],
            "flags": [{"value": "flag{onceonly}", "question_id": "q1",
                       "evidence_ref": "notes.md"}],
        }])
        supervisor = make_supervisor(first, platform, worker, FakeClock())
        supervisor.tick()   # start worker-1
        supervisor.tick()   # Router submits and closes from its receipt
        assert platform.close_calls == ["C1"]
        assert first.get_challenge("C1").status == "solved"
        assert platform.submit_calls == [("C1", "flag{onceonly}")]
    finally:
        first.close()

    second = RouterBoard(db_path)
    try:
        platform = NativeFakePlatform(second.list_challenges())
        worker = FakeWorker(_idle)
        supervisor = make_supervisor(second, platform, worker, FakeClock())
        supervisor.tick()

        assert platform.submit_calls == []
        assert platform.close_calls == []
        assert second.get_challenge("C1").status == "solved"
    finally:
        second.close()


# ---------------------------------------------------------------------------
# event audit
# ---------------------------------------------------------------------------
def test_state_changes_are_audited_and_the_token_never_appears(
        board, tmp_path, monkeypatch):
    kb_root = tmp_path / "kb"
    monkeypatch.setenv("CTFY_KB_DIR", str(kb_root))
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    current_token = "DUMMY_CURRENT_PLATFORM_TOKEN"
    platform.token = current_token
    worker = FakeWorker([{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": "flag{audited}", "question_id": "q1",
                   "evidence_ref": "notes.md"}],
    }])
    status_path = tmp_path / "router_status.json"
    worker_root = tmp_path / "workers"
    supervisor = make_supervisor(
        board, platform, worker, FakeClock(), work_root=worker_root,
        status_path=status_path)
    supervisor.tick()   # start worker-1
    supervisor.tick()   # Router submits through the normalized adapter
    supervisor.tick()   # sync the accepted state and close the completed task

    events = board.events()
    assert [event["seq"] for event in events] == sorted(
        event["seq"] for event in events)
    assert all(isinstance(event["payload"], dict) for event in events)
    kinds = {event["kind"] for event in events}
    for expected in ("challenges_synced", "challenge_assigned", "lease_acquired",
                     "platform_started", "worker_started", "worker_report",
                     "flag_submission_candidate",
                     "flag_submission_attempt_started", "flag_submission_state",
                     "flag_verified", "worker_stopped",
                     "platform_close", "router_decision"):
        assert expected in kinds
    assigned = next(event for event in events
                    if event["kind"] == "challenge_assigned")["payload"]
    assert assigned["difficulty"]
    assert "points" in assigned and "flag_count" in assigned
    started = next(event for event in events
                   if event["kind"] == "worker_started")["payload"]
    assert started["mode"] == "solve"
    assert "hypothesis" in started and "technique" in started
    assert started["work_dir"]
    card = kb_root / "ctf_cases" / "C1.md"
    assert card.is_file()
    text = card.read_text(encoding="utf-8")
    assert "C1" in text
    assert "flag{audited}" not in text
    assert "[REDACTED]" in text or "Confirmed facts" in text
    assert current_token not in json.dumps(events)
    assert current_token not in status_path.read_text(encoding="utf-8")
    for metric in ("started", "closed", "solved", "handoff", "stagnated",
                   "duplicate_intent", "calls", "input_tokens",
                   "cache_read_tokens"):
        assert metric in supervisor.metrics


def test_case_archive_refreshes_after_a_new_report(board, tmp_path, monkeypatch):
    kb_root = tmp_path / "kb"
    monkeypatch.setenv("CTFY_KB_DIR", str(kb_root))
    seed(board, ["C1"])
    card = kb_root / "ctf_cases" / "C1.md"
    card.parent.mkdir(parents=True)
    card.write_text(
        "# C1\n\n- source: router auto-archive (0 reports)\n", encoding="utf-8")
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())
    supervisor._reports["C1"] = [WorkerReport(
        worker_id="w1", challenge_code="C1", intent_id="i1",
        status="solved", output_summary="solved over UDP")]

    supervisor._archive_solved_case("C1")

    text = card.read_text(encoding="utf-8")
    assert "router auto-archive (1 reports)" in text
    assert "solved over UDP" in text


# ---------------------------------------------------------------------------
# platform client
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status,code,message,category,retryable", [
    (409, "invalid_state", "max active challenge instances reached (3)",
     ERROR_CAPACITY, False),
    (409, "invalid_state", "task task_1 already finished",
     ERROR_TASK_FINISHED, False),
    (409, "invalid_state", "challenge is not running",
     ERROR_INVALID_STATE, False),
    (409, "duplicate", "already correctly submitted", ERROR_DUPLICATE, False),
    (404, "task_not_found", "unknown task", ERROR_AUTH, False),
    (403, "competition_paused", "Forbidden", ERROR_PAUSED, True),
    (429, "rate_limited", "slow down", ERROR_RATE_LIMIT, True),
    (503, "platform_busy", "Service Unavailable", ERROR_CAPACITY, True),
    (503, "internal_error", "unexpected", ERROR_UNKNOWN, True),
    (500, "internal_error", "unexpected", ERROR_UNKNOWN, True),
    (422, "validation_error", "flag too long", ERROR_UNKNOWN, False),
])
def test_platform_error_classification(status, code, message, category, retryable):
    assert classify_error(status, code, message) == (category, retryable)
    assert classify_error(None, "", "connection reset") == (ERROR_UNKNOWN, False)


def test_request_json_any_accepts_arrays_and_forwards_headers(monkeypatch):
    from adapters.ctf import http_support

    calls = []

    def fake_request(url, token, method, body, timeout, maximum, accept,
                     extra_headers=None):
        calls.append((url, token, method, accept, extra_headers))
        return b'[{"unique_code":"C1"}]'

    monkeypatch.setattr(http_support, "_request", fake_request)
    headers = {"BENCHMARK_TOKEN": "token"}
    value = http_support.request_json_any(
        "https://bench.test/openapi/v1/challenges", "token", headers=headers)
    raw = http_support.request_raw(
        "https://bench.test/openapi/v1/challenges", "token", headers=headers)

    assert value == [{"unique_code": "C1"}]
    assert raw == b'[{"unique_code":"C1"}]'
    assert len(calls) == 2
    assert all(call[3] == "application/json" for call in calls)
    assert all(call[4] == headers for call in calls)


def test_platform_network_failure_is_retryable(monkeypatch):
    import adapters.ctf.ctf_router.platform as platform_module

    calls = []

    def failing_request(*_args, **_kwargs):
        calls.append(1)
        raise OSError("connection refused")

    monkeypatch.setattr(platform_module, "request_json_any", failing_request)
    client = PlatformClient("https://bench.test", "token", retry_attempts=2,
                            sleep=lambda _seconds: None)
    with pytest.raises(PlatformError) as raised:
        client.list_challenges()
    assert raised.value.category == ERROR_NETWORK
    assert raised.value.retryable is True
    assert len(calls) == 2


def test_platform_client_uses_the_benchmark_header_and_redacts_the_token(monkeypatch):
    import adapters.ctf.ctf_router.platform as platform_module

    token = "secret-token-value"
    client = PlatformClient("https://bench.test", token)
    assert token not in repr(client)
    seen = []

    def failing_request(url, sent_token, method, body, timeout, maximum,
                        headers=None):
        seen.append((url, sent_token, headers))
        raise urllib.error.HTTPError(
            url, 409, "Conflict", {},
            io.BytesIO(b'{"code":"invalid_state",'
                       b'"message":"max active challenge instances reached (3)"}'))

    monkeypatch.setattr(platform_module, "request_json_any", failing_request)
    with pytest.raises(PlatformError) as raised:
        client.start("C1")

    assert raised.value.category == ERROR_CAPACITY
    assert token not in str(raised.value)
    assert seen[0][1] == token
    assert seen[0][2]["BENCHMARK_TOKEN"] == token


def test_platform_client_retries_rate_limits_and_parses_the_list(monkeypatch):
    import adapters.ctf.ctf_router.platform as platform_module

    calls = {"count": 0}
    sleeps = []

    def flaky_request(url, sent_token, method, body, timeout, maximum,
                      headers=None):
        calls["count"] += 1
        if calls["count"] == 1:
            raise urllib.error.HTTPError(
                url, 429, "Too Many Requests", {"Retry-After": "0"},
                io.BytesIO(b'{"code":"rate_limited"}'))
        return [{"unique_code": "C1", "difficulty": "easy",
                 "total_score": 100, "flag_count": 2,
                 "correct_flag_count": 1, "container_status": "available",
                 "container_addr": ["nc 10.0.0.7 31337"]}]

    monkeypatch.setattr(platform_module, "request_json_any", flaky_request)
    client = PlatformClient("https://bench.test", "token", retry_attempts=2,
                            sleep=lambda seconds: sleeps.append(seconds))

    challenges = client.list_challenges()

    assert calls["count"] == 2
    assert sleeps == []  # Retry-After: 0 means no observable delay
    assert challenges[0].code == "C1"
    assert challenges[0].flag_count == 2
    assert challenges[0].correct_flags == 1
    assert challenges[0].container_status == "available"
    assert challenges[0].container_addr == "nc 10.0.0.7 31337"
    assert client.challenge_metadata("C1")["flag_count"] == 2
    assert client.challenge_metadata("missing") == {}


# ---------------------------------------------------------------------------
# subprocess skeleton
# ---------------------------------------------------------------------------
def test_fresh_worker_archives_old_runtime_state(tmp_path):
    work = tmp_path / "C1"
    work.mkdir()
    (work / "runtime_state.json").write_text(
        '{"challenge": "old"}', encoding="utf-8")
    (work / "blackboard.json").write_text(
        '{"findings": ["old"]}', encoding="utf-8")
    (work / "runtime.sqlite3").write_text("old-journal", encoding="utf-8")
    (work / "runtime.sqlite3-wal").write_text("old-wal", encoding="utf-8")
    (work / "result.json").write_text("{}", encoding="utf-8")
    (work / "flags.json").write_text("[]", encoding="utf-8")
    task = WorkerTask(worker_id="worker-2", challenge_code="C1",
                      intent_id="intent-new", work_dir=work, fresh=True)

    _prepare_work_dir(work, task)

    assert not (work / "runtime_state.json").exists()
    assert not (work / "blackboard.json").exists()
    assert not (work / "runtime.sqlite3").exists()
    assert not (work / "runtime.sqlite3-wal").exists()
    history = work / "history" / "intent-new"
    assert json.loads((history / "runtime_state.json").read_text(
        encoding="utf-8"))["challenge"] == "old"
    assert json.loads((history / "blackboard.json").read_text(
        encoding="utf-8"))["findings"] == ["old"]
    assert (history / "runtime.sqlite3").read_text(
        encoding="utf-8") == "old-journal"
    assert (history / "runtime.sqlite3-wal").read_text(
        encoding="utf-8") == "old-wal"
    assert not (work / "result.json").exists()
    assert not (work / "flags.json").exists()
    assert (work / "task.json").exists()
    assert (work / "challenge.json").exists()


def test_resume_worker_keeps_runtime_state(tmp_path):
    work = tmp_path / "C1"
    work.mkdir()
    (work / "runtime_state.json").write_text(
        '{"challenge": "old"}', encoding="utf-8")
    (work / "blackboard.json").write_text(
        '{"findings": ["old"]}', encoding="utf-8")
    (work / "result.json").write_text("{}", encoding="utf-8")
    (work / "flags.json").write_text("[]", encoding="utf-8")
    task = WorkerTask(worker_id="worker-2", challenge_code="C1",
                      intent_id="intent-new", work_dir=work, fresh=False,
                      resume=True)

    _prepare_work_dir(work, task)

    assert (work / "runtime_state.json").exists()
    assert (work / "blackboard.json").exists()
    assert (work / "result.json").exists()
    assert (work / "flags.json").exists()
    assert not (work / "history").exists()


def test_command_worker_reads_structured_files(tmp_path):
    script = (
        "import json, pathlib\n"
        "work = pathlib.Path('.')\n"
        "(work / 'notes.md').write_text('evidence', encoding='utf-8')\n"
        "(work / 'flags.json').write_text(json.dumps([{"
        "'value': 'flag{fromprocess}', 'question_id': 'q1',"
        "'evidence_ref': 'notes.md'}]), encoding='utf-8')\n"
        "(work / 'result.json').write_text(json.dumps({"
        "'status': 'progress', 'context_tokens': 321,"
        "'facts': [{'fact_id': 'f1', 'kind': 'confirmed',"
        "'statement': 'process ran', 'evidence_ref': 'notes.md'}]}),"
        " encoding='utf-8')\n")
    executor = CommandWorker([sys.executable, "-c", script])
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "C1", budget_seconds=10,
        challenge={"code": "C1", "flag_count": 1,
                   "description": "demo", "questions": [{"id": "q1"}]})

    handle = executor.start(task)
    challenge_file = json.loads(
        (tmp_path / "C1" / "challenge.json").read_text(encoding="utf-8"))
    assert challenge_file["description"] == "demo"
    assert challenge_file["questions"] == [{"id": "q1"}]
    task_file = json.loads(
        (tmp_path / "C1" / "task.json").read_text(encoding="utf-8"))
    assert task_file["challenge"]["flag_count"] == 1
    reports = []
    deadline = time.time() + 15
    while time.time() < deadline:
        report = handle.poll()
        if report is not None:
            reports.append(report)
        elif not handle.alive:
            # A None poll after exit means the final structured report was
            # already returned. An incremental report must not end the loop.
            break
        time.sleep(0.02)

    assert reports
    final = reports[-1]
    assert final.challenge_code == "C1"
    assert [flag.value for flag in final.flags] == ["flag{fromprocess}"]
    assert final.context_tokens == 321
    assert "notes.md" in final.artifacts
    assert [fact.fact_id for fact in final.facts] == ["f1"]


def test_command_worker_kill_checkpoints_runtime_wal(tmp_path):
    work = tmp_path / "C1"
    script = (
        "import sqlite3, time\n"
        "db = sqlite3.connect('runtime.sqlite3')\n"
        "db.execute('PRAGMA journal_mode=WAL')\n"
        "db.execute('PRAGMA wal_autocheckpoint=0')\n"
        "db.execute('CREATE TABLE audit(seq INTEGER PRIMARY KEY, payload BLOB NOT NULL)')\n"
        "db.executemany('INSERT INTO audit(payload) VALUES (?)', "
        "[(b'x' * 8192,) for _ in range(128)])\n"
        "db.commit()\n"
        "time.sleep(60)\n")
    executor = CommandWorker([sys.executable, "-c", script])
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=work, budget_seconds=0, timeout_seconds=0)
    handle = executor.start(task)
    database = work / "runtime.sqlite3"
    wal_path = Path(str(database) + "-wal")
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if wal_path.exists() and wal_path.stat().st_size > 0:
                break
            if handle.process.poll() is not None:
                break
            time.sleep(0.02)
        assert wal_path.exists() and wal_path.stat().st_size > 0
        handle.kill()
        assert handle.process.poll() is not None
        assert not wal_path.exists() or wal_path.stat().st_size == 0
        handle.poll()
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 128
            assert db.execute(
                "SELECT SUM(length(payload)) FROM audit").fetchone()[0] == 128 * 8192
            assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        if handle.process.poll() is None:
            handle.kill()
        handle._close_log()


def test_command_worker_termination_failures_preserve_retry_and_final_report(
        tmp_path, monkeypatch):
    class StubbornProcess:
        pid = 123
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(["worker"], timeout)
            return self.returncode

    clock = FakeClock()
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path, budget_seconds=0, timeout_seconds=1)
    process = StubbornProcess()
    log = io.StringIO()
    handle = CommandWorkerHandle(
        task, process, log_stream=log, clock=clock,
        timeout_seconds=1, kill_grace_seconds=0.01)
    taskkill_calls = []
    checkpoint_calls = []

    def timeout_taskkill(command, **kwargs):
        taskkill_calls.append(command)
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    def checkpoint(database):
        checkpoint_calls.append(database)
        return True

    monkeypatch.setattr(worker_module, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(worker_module.subprocess, "run", timeout_taskkill)
    monkeypatch.setattr(worker_module, "checkpoint_sqlite", checkpoint)

    with pytest.raises(WorkerTerminationError):
        handle.stop("stop attempt")
    assert handle._stopped is False
    assert handle.alive is True
    assert handle._reported is False
    assert log.closed is False

    with pytest.raises(WorkerTerminationError):
        handle.kill()
    assert handle.alive is True
    assert handle._reported is False
    assert log.closed is False

    clock.advance(2)
    with pytest.raises(WorkerTerminationError):
        handle.poll()
    assert handle.alive is True
    assert handle._reported is False
    assert log.closed is False

    process.returncode = 0
    handle.kill()
    assert checkpoint_calls == [tmp_path / "runtime.sqlite3"]
    report = handle.poll()
    assert report is not None
    assert handle._reported is True
    assert log.closed is True
    assert len(taskkill_calls) == 4


def test_fresh_worker_archives_checkpointed_real_runtime_wal(tmp_path):
    work = tmp_path / "C1"
    work.mkdir()
    script = (
        "import os, sqlite3\n"
        "db = sqlite3.connect('runtime.sqlite3')\n"
        "db.execute('PRAGMA journal_mode=WAL')\n"
        "db.execute('PRAGMA wal_autocheckpoint=0')\n"
        "db.execute('CREATE TABLE audit(seq INTEGER PRIMARY KEY, payload BLOB NOT NULL)')\n"
        "db.executemany('INSERT INTO audit(payload) VALUES (?)', "
        "[(b'y' * 8192,) for _ in range(128)])\n"
        "db.commit()\n"
        "os._exit(0)\n")
    process = subprocess.Popen([sys.executable, "-c", script], cwd=work)
    assert process.wait(timeout=15) == 0
    database = work / "runtime.sqlite3"
    wal_path = Path(str(database) + "-wal")
    assert wal_path.exists() and wal_path.stat().st_size > 0

    task = WorkerTask(
        worker_id="worker-2", challenge_code="C1", intent_id="intent-new",
        work_dir=work, fresh=True)
    _prepare_work_dir(work, task)

    history = work / "history" / "intent-new"
    archived = history / "runtime.sqlite3"
    archived_wal = history / "runtime.sqlite3-wal"
    assert archived.is_file()
    assert not archived_wal.exists() or archived_wal.stat().st_size == 0
    with closing(sqlite3.connect(archived)) as db:
        assert db.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 128
        assert db.execute(
            "SELECT SUM(length(payload)) FROM audit").fetchone()[0] == 128 * 8192
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_command_worker_only_passes_router_mode_and_isolates_five_sessions(
        tmp_path, monkeypatch):
    parent_session = "shared-parent-session"
    monkeypatch.setenv("LLM_SESSION_ID", parent_session)
    monkeypatch.setenv("BENCHMARK_TOKEN", "stale-parent-token")
    monkeypatch.setenv("CTFY_TOKEN", "stale-other-platform-token")
    monkeypatch.setenv("CORTEX_AGENT_URL", "https://stale.example")
    platform_env = {
        "CTF_ROUTER_MANAGED_SUBMISSION": "1",
        "CTF_PLATFORM_AUTHORIZED": "1",
        "CTF_PLATFORM_API_STYLE": "legacy",
        "CTF_PLATFORM_BASE_ENV": "BENCHMARK_BASE_URL",
        "CTF_PLATFORM_TOKEN_ENV": "BENCHMARK_TOKEN",
        "CTF_PLATFORM_DOC": "/docs/current-platform.md",
        "BENCHMARK_BASE_URL": "https://current.example",
        "BENCHMARK_TOKEN": "DUMMY_CURRENT_PLATFORM_TOKEN",
    }
    environments = []

    class FinishedProcess:
        pid = 1234

        def poll(self):
            return 0

    def fake_popen(_args, **kwargs):
        environments.append(kwargs["env"])
        return FinishedProcess()

    executor = CommandWorker(
        [sys.executable, "-c", "pass"], work_root=tmp_path,
        extra_env={"CTFY_TOKEN": "stale-extra-token"},
        platform_env=platform_env, popen_factory=fake_popen)
    handles = []
    for index in range(5):
        task = WorkerTask(
            worker_id=f"worker-{index + 1}",
            challenge_code=f"C{index + 1}",
            intent_id=f"intent-{index + 1}",
            work_dir=tmp_path / f"C{index + 1}", budget_seconds=10)
        handles.append(executor.start(task))
    for handle in handles:
        handle.poll()

    sessions = [environment["LLM_SESSION_ID"] for environment in environments]
    assert len(set(sessions)) == 5
    assert parent_session not in sessions
    assert all("ctf-worker-" in session for session in sessions)
    for environment in environments:
        assert environment["CTF_ROUTER_MANAGED_SUBMISSION"] == "1"
        assert "BENCHMARK_BASE_URL" not in environment
        assert "BENCHMARK_TOKEN" not in environment
        assert "CTF_PLATFORM_AUTHORIZED" not in environment
        assert "CTF_PLATFORM_DOC" not in environment
        assert "CTFY_TOKEN" not in environment
        assert "CORTEX_AGENT_URL" not in environment
    assert sessions[0] == executor._environment(executor.starts[0])["LLM_SESSION_ID"]
    for task in executor.starts:
        task_text = (Path(task.work_dir) / "task.json").read_text(
            encoding="utf-8")
        assert "DUMMY_CURRENT_PLATFORM_TOKEN" not in task_text


def test_command_worker_passes_generation_through_task_and_environment(
        tmp_path, monkeypatch):
    from unittest.mock import patch

    tools_dir = Path(__file__).resolve().parents[3] / "harness" / "tools"
    monkeypatch.syspath_prepend(str(tools_dir))
    import ctf_worker_main as worker_main

    generation_key = "CTF_WORKER_GENERATION"
    inherited_generation = "c" * 32
    monkeypatch.setenv(generation_key, inherited_generation)
    environments = []
    observed_generations = []

    class FinishedProcess:
        def poll(self):
            return 0

    def fake_popen(_args, **kwargs):
        environments.append(kwargs["env"])
        return FinishedProcess()

    def fake_run(_champion, _task, _timeout, *, work_dir, redact=None):
        observed_generations.append(os.environ.get(generation_key))
        return worker_main.RunOutcome({}, worker_main.ToolRecorder(), 0.0)

    monkeypatch.setattr(
        worker_main, "import_champion_agent",
        lambda _env, **_kwargs: None)
    monkeypatch.setattr(worker_main, "run_champion", fake_run)
    executor = CommandWorker(
        [sys.executable, "-c", "pass"], popen_factory=fake_popen)
    task = WorkerTask("worker-1", "C1", "intent-1", tmp_path, fresh=False)

    for generation in ("a" * 32, "b" * 32, ""):
        launch = replace(task, worker_generation=generation)
        handle = executor.start(launch)
        assert handle.task is launch
        handle.stop()
        task_data = json.loads((tmp_path / "task.json").read_text(encoding="utf-8"))
        assert task_data["worker_generation"] == generation
        assert environments[-1].get(generation_key) == (generation or None)

        with patch.dict(os.environ, {generation_key: inherited_generation}):
            assert worker_main.main(["--work-dir", str(tmp_path)]) == 0

    assert observed_generations == ["a" * 32, "b" * 32, None]
    sessions = {environment["LLM_SESSION_ID"] for environment in environments}
    assert len(sessions) == 3


def test_worker子进程仅保留托管标记且不接收私有配置与凭据(
        tmp_path, monkeypatch):
    token = "DUMMY_CUSTOM_PLATFORM_TOKEN"
    base = "https://custom.example"
    for key, value in {
            "CTF_ROUTER_SUBMISSION_COMMAND": "DUMMY_COMMAND",
            "CTF_ROUTER_STATUS": "DUMMY_STATUS_PATH",
            "CTF_ROUTER_DB": "DUMMY_DATABASE_PATH",
            "CTF_ROUTER_WORKER_COMMAND": "DUMMY_WORKER_COMMAND",
            "CTF_ROUTER_PRIVATE_MARKER": "DUMMY_PRIVATE_MARKER",
            "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_TOKEN_SLOT",
            "CTF_PLATFORM_BASE_ENV": "CUSTOM_BASE_SLOT",
            "CUSTOM_TOKEN_SLOT": token,
            "CUSTOM_BASE_SLOT": base,
    }.items():
        monkeypatch.setenv(key, value)
    code = (
        "import json, os\n"
        "print(json.dumps({"
        "'router_keys': sorted(key for key in os.environ "
        "if key.startswith('CTF_ROUTER_')) ,"
        "'router_values': {key: value for key, value in os.environ.items() "
        "if key.startswith('CTF_ROUTER_')},"
        "'platform_values': {key: value for key, value in os.environ.items() "
        "if key.startswith('CTF_PLATFORM_')},"
        "'custom_token_present': 'CUSTOM_TOKEN_SLOT' in os.environ,"
        "'custom_token_value': os.environ.get('CUSTOM_TOKEN_SLOT'),"
        "'custom_base_present': 'CUSTOM_BASE_SLOT' in os.environ,"
        "'custom_base_value': os.environ.get('CUSTOM_BASE_SLOT')}))")
    executor = CommandWorker(
        [sys.executable, "-c", code], work_root=tmp_path,
        extra_env={
            "APPDATA": os.environ.get("APPDATA", ""),
            "USERPROFILE": os.environ.get("USERPROFILE", ""),
        },
        platform_env={
            "CTF_ROUTER_MANAGED_SUBMISSION": "1",
            "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_TOKEN_SLOT",
            "CTF_PLATFORM_BASE_ENV": "CUSTOM_BASE_SLOT",
        })
    task = WorkerTask(
        worker_id="worker-log", challenge_code="C-log", intent_id="i-log",
        work_dir=tmp_path / "C-log", budget_seconds=10)
    handle = executor.start(task)
    report = None
    deadline = time.time() + 15
    while time.time() < deadline and report is None:
        report = handle.poll()
        if report is None:
            time.sleep(0.02)

    assert report is not None
    log = (Path(task.work_dir) / "worker.log").read_text(encoding="utf-8")
    task_text = (Path(task.work_dir) / "task.json").read_text(encoding="utf-8")
    observed = json.loads(log.strip())
    assert observed["router_keys"] == ["CTF_ROUTER_MANAGED_SUBMISSION"]
    assert observed["router_values"] == {
        "CTF_ROUTER_MANAGED_SUBMISSION": "1"}
    assert observed["platform_values"] == {
        "CTF_PLATFORM_TOKEN_ENV": "CUSTOM_TOKEN_SLOT",
        "CTF_PLATFORM_BASE_ENV": "CUSTOM_BASE_SLOT",
    }
    assert observed["custom_token_present"] is False
    assert observed["custom_token_value"] is None
    assert observed["custom_base_present"] is False
    assert observed["custom_base_value"] is None
    assert token not in log
    assert base not in log
    assert token not in task_text
    assert base not in task_text


def test_command_worker_does_not_create_a_console_window_on_windows(
        monkeypatch, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows console behavior")
    captured = {}

    class Process:
        pid = 1234

        def poll(self):
            return 0

    def fake_popen(*_args, **kwargs):
        captured.update(kwargs)
        return Process()

    executor = CommandWorker([sys.executable, "-c", "pass"],
                             popen_factory=fake_popen)
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "C1", budget_seconds=10)
    executor.start(task)

    assert captured["creationflags"] & subprocess.CREATE_NO_WINDOW


def test_command_worker_reports_a_flag_before_the_process_exits(tmp_path):
    script = (
        "import json, pathlib, time\n"
        "work = pathlib.Path('.')\n"
        "(work / 'notes.md').write_text('live evidence', encoding='utf-8')\n"
        "(work / 'flags.json').write_text(json.dumps([{"
        "'value': 'flag{live}', 'question_id': 'q1',"
        "'evidence_ref': 'notes.md'}]), encoding='utf-8')\n"
        "time.sleep(30)\n")
    executor = CommandWorker([sys.executable, "-c", script])
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "C1", budget_seconds=60,
        challenge={"code": "C1", "flag_count": 1,
                   "questions": [{"id": "q1"}]})

    handle = executor.start(task)
    report = None
    deadline = time.time() + 10
    while time.time() < deadline and report is None:
        report = handle.poll()
        if report is None:
            time.sleep(0.02)

    assert report is not None
    assert handle.alive
    assert [flag.value for flag in report.flags] == ["flag{live}"]
    handle.stop("platform accepted the flag")
    assert not handle.alive


def test_zero_budget_worker_is_not_killed_after_sixty_seconds(tmp_path):
    """无预算的 solve/scout worker 不限时；旧实现 max(60,0)=60 会每分钟杀一次。"""
    executor = CommandWorker([sys.executable, "-c", "import time; time.sleep(30)"])
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "C1", budget_seconds=0, timeout_seconds=0)

    handle = executor.start(task)
    try:
        assert handle._effective_timeout() == 0.0
        # 把时钟拨到 10 分钟之后，poll 也不得按 wall-clock 杀进程。
        handle._started_at = handle._clock() - 600.0
        assert handle.poll() is None
        assert handle.alive
    finally:
        handle.stop("test cleanup")


def test_positive_budget_keeps_the_ninety_second_floor(tmp_path):
    executor = CommandWorker([sys.executable, "-c", "import time; time.sleep(30)"])
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "C1", budget_seconds=10, timeout_seconds=0)

    handle = executor.start(task)
    try:
        assert handle._effective_timeout() == 60.0
    finally:
        handle.stop("test cleanup")


def test_idle_workers_scout_hard_and_multiflag_when_simple_queue_is_empty(board):
    seed(board, [f"H{index}" for index in range(5)], difficulty="hard",
         flag_count=3)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 active_slots=2, workers=5)

    supervisor.tick()

    assert len(board.active_leases()) == 1
    scouts = [task for task in worker.starts if task.mode == "scout"]
    assert len(scouts) == 4
    assert len({task.challenge_code for task in scouts}) == 4
    assert all(task.challenge["flag_count"] == 3 for task in scouts)


def test_slow_instance_start_does_not_block_the_router_tick(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    original_start = platform.start
    gate = threading.Event()

    def slow_start(challenge_code):
        gate.wait(5)
        return original_start(challenge_code)

    platform.start = slow_start
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    try:
        started = time.monotonic()
        supervisor.tick()
        elapsed = time.monotonic() - started

        assert elapsed < 1.0
        assert len(board.active_leases()) == 1
        assert worker.starts == []
    finally:
        gate.set()

    for _ in range(100):
        supervisor.tick()
        if worker.starts:
            break
        time.sleep(0.02)

    assert len(platform.start_calls) == 1
    assert worker.starts[0].challenge_code == "C1"
    assert supervisor.status_snapshot()["provisioning"] == []


def test_local_reverse_attachment_runs_without_a_platform_lease(board):
    seed(board, ["REV1"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["REV1"] = {
        "category": "reverse", "description": "offline ELF attachment; find the flag in the binary",
        "attachments": ["rev1.zip"],
    }
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    assert board.active_leases() == []
    assert platform.start_calls == []
    assert worker.starts[0].mode == "local"
    assert worker.starts[0].container_addr is None
    status = supervisor.status_snapshot()
    challenge = next(item for item in status["challenges"]
                     if item["code"] == "REV1")
    assert challenge["scheduling"]["mode"] == "local"
    assert challenge["scheduling"]["preemptible"] is True


def test_qa_only_challenge_runs_without_starting_an_instance(board):
    seed(board, ["QA1"], flag_count=3, description=(
        "This sample is question-and-answer only: there is no instance to "
        "start and nothing to download."))
    platform = FakePlatform(board.list_challenges())
    platform.metadata["QA1"] = {
        "category": "misc", "is_qa_only": True,
        "description": "there is no instance to start",
    }
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    assert board.active_leases() == []
    assert platform.start_calls == []
    assert worker.starts[0].mode == "local"
    challenge = board.get_challenge("QA1")
    assert supervisor._local_first_reason(challenge) == "qa_only_no_instance"


def test_qa_submission_does_not_need_a_platform_slot(board):
    seed(board, ["QA1", "C1", "C2", "C3"])
    platform = NativeFakePlatform(board.list_challenges())
    for code in ("C1", "C2", "C3"):
        board.acquire_lease(code, "worker-1", ttl_seconds=600)

    result = FlagVerifier(board, platform).submit(
        "QA1", FlagCandidate("flag{qa}", "flag", "notes.md"),
        worker_artifacts=["notes.md"])

    assert result.accepted
    assert len(board.active_leases()) == 3
    assert platform.submit_calls == [("QA1", "flag{qa}")]
    assert platform.start_calls == []


def test_remote_pwn_keeps_a_lease_and_starts_a_container(board):
    seed(board, ["PWN1"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["PWN1"] = {
        "category": "pwn", "description": "connect to the service on port 1337",
    }
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    assert len(board.active_leases()) == 1
    assert platform.start_calls == ["PWN1"]
    assert worker.starts[0].mode == "solve"


def test_a_local_flag_candidate_is_submitted_by_router_without_instance(board):
    seed(board, ["REV1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.metadata["REV1"] = {
        "category": "reverse",
        "description": "offline binary attachment; recover the flag locally",
        "attachments": ["rev1.zip"],
    }
    worker = FakeWorker([{
        "status": "progress",
        "flags": [{"value": "flag{local123}", "question_id": "flag",
                   "evidence_ref": "notes.md"}],
        "artifacts": ["notes.md"],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # local worker starts with no lease
    assert board.active_leases() == []
    assert platform.start_calls == []

    supervisor.tick()   # Router sends the candidate through its adapter

    assert platform.start_calls == []
    assert platform.submit_calls == [("REV1", "flag{local123}")]
    assert board.flag_attempt_status(
        "REV1", "flag", "flag{local123}") == "correct"
    assert board.get_challenge("REV1").status == "solved"
    assert board.active_leases() == []


def test_local_candidate_does_not_preempt_an_interactive_solver(board, tmp_path):
    seed(board, ["WEB1", "REV1"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False)
    lease = board.acquire_lease("WEB1", "worker-1")
    task = WorkerTask(
        worker_id="worker-1", challenge_code="WEB1", intent_id="intent-web",
        work_dir=tmp_path / "work" / "WEB1", budget_seconds=300)
    handle = worker.start(task)
    current = board.get_challenge("WEB1")
    board.upsert_challenges([replace(
        current, container_status="available",
        container_addr="nc 127.0.0.1 10001")])

    result = FlagVerifier(board, platform).submit(
        "REV1", FlagCandidate("flag{offline}", "flag", "notes.md"),
        worker_artifacts=["notes.md"])

    assert result.accepted
    assert handle.stopped is False
    assert platform.close_calls == []
    assert platform.start_calls == []
    assert board.get_challenge("WEB1").status == "leased"
    assert {item.challenge_code for item in board.active_leases()} == {"WEB1"}


def test_local_worker_can_promote_to_a_live_slot_from_its_evidence(board):
    seed(board, ["REV1"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["REV1"] = {
        "category": "reverse",
        "description": "offline binary attachment; inspect the file first",
        "attachments": ["rev1.zip"],
    }
    worker = FakeWorker([{
        "status": "stuck",
        "facts": [{"fact_id": "f1", "kind": "ruled_out",
                   "statement": "static strings are encrypted",
                   "evidence_ref": "notes.md"}],
        "artifacts": ["notes.md"],
        "next_hypothesis": "connect to the remote service on port 1337",
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # local worker
    assert worker.starts[0].mode == "local"
    supervisor.tick()   # evidence says a live service is required

    assert any(event["kind"] == "local_promoted"
               for event in board.events())
    assert supervisor.status_snapshot()["challenges"][0]["scheduling"]["mode"] \
        == "interactive"

    supervisor.tick()
    assert platform.start_calls == ["REV1"]
    assert any(task.mode == "solve" for task in worker.starts)


def test_platform_listing_does_not_downgrade_a_verified_flag_count(board):
    seed(board, ["C1"])
    board.upsert_challenges([Challenge(
        code="C1", difficulty="easy", points=100, flag_count=1,
        correct_flags=1, container_status="stopped", container_addr=None)])
    board.set_challenge_status("C1", "solved", reason="platform_receipt")

    board.upsert_challenges([Challenge(
        code="C1", difficulty="easy", points=100, flag_count=1,
        correct_flags=0, container_status="stopped", container_addr=None)])

    current = board.get_challenge("C1")
    assert current.correct_flags == 1
    assert current.status == "solved"


def test_board_replays_verified_receipts_after_a_lagging_listing(board):
    seed(board, ["C1"])
    board.emit_event("flag_verified", {
        "challenge_code": "C1", "question_id": "flag",
        "correct_flags": 1, "flag_count": 1, "solved": True,
        "receipt": {"correct": True, "challenge_fully_solved": True},
    })
    board.upsert_challenges([Challenge(
        code="C1", difficulty="easy", points=100, flag_count=1,
        correct_flags=0, container_status="stopped", container_addr=None)])

    assert board.reconcile_verified_flags() == 1
    current = board.get_challenge("C1")
    assert current.correct_flags == 1
    assert current.status == "solved"
    assert board.reconcile_verified_flags() == 0


def test_verifier_skips_repeated_and_excess_rejected_flags(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.submit_script = [False, False, False]
    verifier = FlagVerifier(board, platform)

    def attempt(value):
        return verifier.submit(
            "C1", FlagCandidate(value, "flag", "notes.md"),
            worker_artifacts=["notes.md"])

    assert attempt("flag{one}").status == "wrong"
    repeated = attempt("flag{one}")
    assert repeated.status == "wrong"
    assert repeated.reason.endswith("already attempted (wrong)")
    assert len(platform.submit_calls) == 1
    assert attempt("flag{two}").status == "wrong"
    assert attempt("flag{three}").status == "wrong"
    exhausted = attempt("flag{four}")
    assert exhausted.status == "invalid"
    assert exhausted.reason == "flag attempt budget exhausted"
    assert len(platform.submit_calls) == 3
    assert board.rejected_flag_count("C1", "flag") == 3


def test_rejected_flag_claims_stop_the_worker_restart_loop(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.submit_script = [False]
    worker = FakeWorker([{
        "status": "solved",
        "flags": [{"value": "flag{wrong}", "question_id": "flag",
                   "evidence_ref": "notes.md"}],
        "artifacts": ["notes.md"],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    for _ in range(6):
        supervisor.tick()

    assert platform.submit_calls == [("C1", "flag{wrong}")]
    skipped = board.events(kind="flag_attempt_skipped")
    assert any(event["payload"]["reason"] == "already_wrong"
               for event in skipped)
    assert board.events(kind="worker_restart_limit")
    solve_starts = [task for task in worker.starts if task.mode == "solve"]
    assert len(solve_starts) <= 4
    assert board.get_challenge("C1").status == "parked"


def test_preemption_protects_local_work_with_pending_evidence(board):
    seed(board, ["REV1"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["REV1"] = {
        "category": "reverse",
        "description": "offline binary attachment",
        "attachments": ["rev1.zip"],
    }
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock,
                                 active_slots=1, workers=5)

    supervisor.tick()
    assert worker.starts[0].mode == "local"
    assert supervisor._preemptible_local_worker() is None

    clock.advance(31)
    assert supervisor._preemptible_local_worker() == "worker-1"

    supervisor._pending["REV1"] = [object()]
    assert supervisor._preemptible_local_worker() is None


def test_repeated_start_failures_back_off_and_park(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())

    def always_fail(_code):
        raise PlatformError("Challenge failed to start on the worker node",
                            category=ERROR_INVALID_STATE)

    platform.start = always_fail
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock, workers=1,
                                 active_slots=1)

    for _ in range(3):
        supervisor.tick()
        clock.advance(31)

    assert board.get_challenge("C1").status == "parked"
    assert len([event for event in board.events(kind="platform_start_failed")]) == 3


def test_one_start_failure_does_not_block_other_challenges(board):
    seed(board, ["C1", "C2"])
    platform = FakePlatform(board.list_challenges())

    def start(code):
        if code == "C1":
            raise PlatformError("Challenge failed to start on the worker node",
                                category=ERROR_INVALID_STATE)
        return FakePlatform.start(platform, code)

    platform.start = start
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock, workers=5,
                                 active_slots=2)

    supervisor.tick()
    clock.advance(5)
    supervisor.tick()

    leased = {lease.challenge_code for lease in board.active_leases()}
    assert "C2" in leased
    assert "C1" not in leased
    assert platform.start_calls == ["C2"]
    assert any(event["payload"].get("challenge_code") == "C1"
               for event in board.events(kind="platform_start_failed"))


def test_router_assigns_a_category_specific_mission_to_the_worker(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    platform.metadata["C1"] = {
        "category": "web", "description": "login portal with a hidden admin route",
    }
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()

    task = worker.starts[0]
    assert task.technique == "web-surface"
    assert "web surface" in task.hypothesis.lower()
    assert task.to_dict()["technique"] == "web-surface"


def test_idle_router_resumes_a_parked_challenge_with_a_new_lens(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock)
    old_intent = None
    supervisor._park("C1", "worker_restart_limit")
    supervisor._last_reaudit_tick = -100
    clock.advance(100)

    supervisor.tick()
    supervisor.tick()

    assert any(event["kind"] == "challenge_resumed" for event in board.events())
    assert board.get_challenge("C1").status != "parked"
    assert worker.starts
    assert "web" not in worker.starts[0].technique.lower()


def test_parked_retry_respects_the_cooldown(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    supervisor = make_supervisor(board, platform, worker, clock)
    supervisor._park("C1", "worker_restart_limit")
    supervisor._last_reaudit_tick = -100

    supervisor.tick()

    assert not any(event["kind"] == "challenge_resumed" for event in board.events())
    assert board.get_challenge("C1").status == "parked"


def test_flag_submission_does_not_acquire_a_lease_for_non_local_challenge(board):
    seed(board, ["S1"])
    platform = NativeFakePlatform(board.list_challenges())

    result = FlagVerifier(board, platform).submit(
        "S1", FlagCandidate("flag{local-only}", "flag", "notes.md"),
        worker_artifacts=["notes.md"])

    assert result.accepted
    assert board.active_leases() == []
    assert platform.start_calls == []
    assert platform.submit_calls == [("S1", "flag{local-only}")]


def test_scout_flag_is_submitted_by_router_without_temporary_instance(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    worker = FakeWorker([{
        "status": "progress",
        "flags": [{"value": "flag{scout}", "question_id": "flag",
                   "evidence_ref": "notes.md"}],
        "artifacts": ["notes.md"],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock(),
                                 active_slots=1, workers=1)

    assert supervisor._fill_scouts() == 1
    assert worker.starts[0].mode == "scout"
    supervisor.poll_workers()

    assert "C1" in supervisor._submission_recovery
    results = supervisor.verify()

    assert any(result.accepted for result in results)
    assert platform.start_calls == []
    assert platform.submit_calls == [("C1", "flag{scout}")]
    assert board.active_leases() == []


def test_终态同步发生在提交认领后时不启动临时实例或提交(
        board, tmp_path):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.submission_instance_ready = lambda _code: False
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(),
        work_root=tmp_path / "terminal-race-work")
    supervisor._pending["C1"] = [FlagCandidate(
        "flag{terminal-race}", "flag", "notes.md")]
    supervisor._artifacts["C1"] = {"notes.md"}
    prepare = supervisor._prepare_submission_instance

    def sync_terminal_after_claim(request):
        board.set_challenge_status(
            request.challenge_code, "solved", reason="platform_sync")
        return prepare(request)

    supervisor._prepare_submission_instance = sync_terminal_after_claim
    results = supervisor.verify()
    row = board.flag_submission_for_fingerprint(
        results[0].request_fingerprint)

    assert len(results) == 1
    assert results[0].status == "unattributed"
    assert row["status"] == "unattributed"
    assert row["error_category"] == "terminal_challenge"
    assert row["attempt_count"] == 0
    assert board.get_challenge("C1").correct_flags == 0
    assert platform.start_calls == []
    assert platform.submit_calls == []
    assert platform.close_calls == []
    assert board.active_leases() == []
    assert supervisor._halted_reason == ""
    assert supervisor._task_finished is False


def test_terminal_submission_does_not_stop_another_challenge_in_same_verify(
        board, tmp_path):
    seed(board, ["C1", "C2"])
    platform = NativeFakePlatform(board.list_challenges())
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(),
        work_root=tmp_path / "terminal-and-normal-work")
    supervisor._pending["C1"] = [FlagCandidate(
        "flag{terminal-race}", "flag", "notes.md")]
    supervisor._pending["C2"] = [FlagCandidate(
        "flag{normal}", "flag", "notes.md")]
    supervisor._artifacts["C1"] = {"notes.md"}
    supervisor._artifacts["C2"] = {"notes.md"}
    prepare = supervisor._prepare_submission_instance

    def solve_first_after_claim(request):
        if request.challenge_code == "C1":
            board.set_challenge_status(
                "C1", "solved", reason="concurrent_platform_sync")
        return prepare(request)

    supervisor._prepare_submission_instance = solve_first_after_claim
    results = supervisor.verify()

    assert [result.status for result in results] == ["unattributed", "correct"]
    assert platform.start_calls == []
    assert platform.submit_calls == [("C2", "flag{normal}")]
    assert supervisor._halted_reason == ""
    assert supervisor._task_finished is False


def test_认领临时租约后发现终态时先释放且不调用平台(
        board, monkeypatch):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), active_slots=1)
    acquire = board.acquire_lease

    def acquire_then_sync_solved(*args, **kwargs):
        lease = acquire(*args, **kwargs)
        board.set_challenge_status(
            "C1", "solved", reason="concurrent_platform_sync")
        return lease

    monkeypatch.setattr(board, "acquire_lease", acquire_then_sync_solved)
    lease, ready = supervisor._begin_temporary_submission_instance("C1")

    assert lease is None and ready is False
    assert board.get_challenge("C1").status == "solved"
    assert board.active_leases() == []
    assert platform.start_calls == []
    assert platform.submit_calls == []


def test_恢复时不回收其他存活Owner的终态题租约(board, monkeypatch):
    seed(board, ["C1"])
    lease = board.acquire_lease(
        "C1", "submission:live-router:lease", ttl_seconds=600,
        process_owner_id="live-router", process_pid=12345,
        process_token="live-process-token")
    with board._write() as db:
        db.execute("UPDATE challenges SET status='closed' WHERE code='C1'")
    platform = FakePlatform(board.list_challenges())
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock())
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.process_is_alive",
        lambda _pid, _token: True)

    supervisor._recover()

    assert [active.lease_id for active in board.active_leases()] == [lease.lease_id]
    assert platform.close_calls == []
    assert supervisor._pending_submission_closes == {}


def test_terminal_challenge_after_submission_start_still_closes_instance(
        board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.submission_instance_ready = lambda _code: True
    clock = FakeClock()
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), clock, active_slots=1)

    def start_then_solve(code):
        platform.start_calls.append(code)
        board.set_challenge_status(code, "solved", reason="start_race")
        return {"unique_code": code}

    platform.start = start_then_solve
    lease, ready = supervisor._begin_temporary_submission_instance("C1")

    assert lease is None and ready is False
    assert platform.start_calls == ["C1"]
    assert platform.close_calls == ["C1"]
    assert board.active_leases() == []
    assert supervisor._pending_submission_closes == {}


def test_terminal_close_failure_keeps_lease_and_retries_during_capacity_backoff(
        board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.submission_instance_ready = lambda _code: True
    original_close = platform.close

    def fail_first_close(code):
        if not platform.close_calls:
            platform.close_calls.append(code)
            raise RuntimeError("DUMMY_CLOSE_DETAIL: instance not running")
        return original_close(code)

    def start_then_solve(code):
        platform.start_calls.append(code)
        board.set_challenge_status(code, "solved", reason="start_race")
        return {"unique_code": code}

    platform.start = start_then_solve
    platform.close = fail_first_close
    clock = FakeClock()
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), clock, active_slots=1)

    lease, ready = supervisor._begin_temporary_submission_instance("C1")
    active = board.active_leases()

    assert lease is None and ready is False
    assert len(active) == 1
    retained = active[0]
    assert retained.lease_id in supervisor._pending_submission_closes
    assert retained.expires_at > clock()
    failure = board.events(kind="submission_instance_close_failed")[-1]
    assert failure["payload"]["error_category"] == "close_failed"
    assert "DUMMY_CLOSE_DETAIL" not in json.dumps(failure)

    supervisor._capacity_until = clock() + 100
    supervisor._recover()

    assert board.active_leases() == []
    assert platform.close_calls == ["C1", "C1"]
    assert supervisor._pending_submission_closes == {}


def test_ctfy_submission_queues_when_full_then_uses_and_releases_temp_lease(
        board, tmp_path):
    class InstancePlatform(NativeFakePlatform):
        def __init__(self, challenges):
            super().__init__(challenges)
            self.ready = set()
            self.board = None
            self.start_saw_claim = []

        def submission_instance_ready(self, code):
            return code in self.ready

        def start(self, code):
            self.start_saw_claim.append(any(
                event["kind"] == "flag_submission_attempt_started"
                for event in self.board.events()))
            self.ready.add(code)
            return super().start(code)

        def close(self, code):
            self.ready.discard(code)
            return super().close(code)

    seed(board, ["C1", "C2"])
    board.lease_limit = 1
    solver_lease = board.acquire_lease("C1", "solver-1", ttl_seconds=600)
    platform = InstancePlatform(board.list_challenges())
    platform.board = board
    clock = FakeClock()
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), clock,
        active_slots=1, workers=1, work_root=tmp_path / "work")
    candidate = FlagCandidate(
        "flag{temporary}", "flag", "notes.md", source_call_id="scout-1")
    supervisor._pending["C2"] = [candidate]
    supervisor._artifacts["C2"] = {"notes.md"}

    waiting = supervisor.verify()
    pending = board.pending_flag_submissions({"C2"})

    assert waiting[0].status == "retryable"
    assert pending[0]["status"] == "retryable" and pending[0]["attempt_count"] == 0
    assert platform.start_calls == [] and platform.submit_calls == []
    assert "C2" not in supervisor._pending

    board.release_lease(solver_lease.lease_id)
    clock.advance(5)
    completed = supervisor.verify()

    assert any(result.accepted for result in completed)
    assert platform.start_calls == ["C2"]
    assert platform.submit_calls == [("C2", "flag{temporary}")]
    assert platform.close_calls == ["C2"]
    assert platform.start_saw_claim == [True]
    assert board.active_leases() == []
    assert board.flag_submission(pending[0]["submission_id"])["attempt_count"] == 1


def test_recovery_closes_dead_owner_submission_lease_without_worker_restore(
        board, monkeypatch):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    lease = board.acquire_lease(
        "C1", "submission:stale:lease", ttl_seconds=600,
        process_owner_id="stale-router", process_pid=999999,
        process_token="stale-process-token")
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.process_is_alive",
        lambda _pid, _token: False)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor._recover()

    assert worker.starts == []
    assert platform.close_calls == ["C1"]
    assert board.active_leases() == []
    assert any(event["kind"] == "submission_lease_recovered"
               for event in board.events())


def test_close_failure_retains_submission_lease_and_retries(board, tmp_path):
    class CloseFailsOnce(NativeFakePlatform):
        def __init__(self, challenges):
            super().__init__(challenges)
            self.ready = set()
            self.fail_close = True

        def submission_instance_ready(self, code):
            return code in self.ready

        def start(self, code):
            self.ready.add(code)
            return super().start(code)

        def close(self, code):
            if self.fail_close:
                self.close_calls.append(code)
                self.fail_close = False
                raise PlatformError("temporary close failed", category=ERROR_NETWORK,
                                    retryable=True)
            self.ready.discard(code)
            return super().close(code)

    seed(board, ["C1"])
    platform = CloseFailsOnce(board.list_challenges())
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock(), active_slots=1,
        workers=1, work_root=tmp_path / "close-retry-work")
    supervisor._pending["C1"] = [FlagCandidate(
        "flag{close-retry}", "flag", "notes.md")]
    supervisor._artifacts["C1"] = {"notes.md"}

    results = supervisor.verify()

    assert any(result.accepted for result in results)
    assert len(board.active_leases()) == 1
    assert len(supervisor._pending_submission_closes) == 1
    supervisor._recover()

    assert board.active_leases() == []
    assert platform.close_calls == ["C1", "C1"]
    assert supervisor._pending_submission_closes == {}


def test_network_error_with_not_running_text_keeps_temporary_lease(
        board, tmp_path):
    class NetworkNotRunningOnce(NativeFakePlatform):
        def close(self, code):
            if not self.close_calls:
                self.close_calls.append(code)
                raise PlatformError(
                    "upstream service not running", category=ERROR_NETWORK,
                    status_code=503, retryable=True)
            return super().close(code)

    seed(board, ["C1"])
    current = board.get_challenge("C1")
    board.upsert_challenges([replace(
        current, container_status="available", container_addr="127.0.0.1:10001")])
    platform = NetworkNotRunningOnce(board.list_challenges())
    clock = FakeClock()
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), clock, active_slots=1,
        workers=1, work_root=tmp_path / "network-close-work")
    lease = board.acquire_lease(
        "C1", "submission:temporary", ttl_seconds=30, now=clock())

    closed = supervisor._end_temporary_submission_instance(
        "C1", lease, reason="test_temporary_close")

    assert closed is False
    assert [item.lease_id for item in board.active_leases()] == [lease.lease_id]
    assert supervisor._pending_submission_closes == {lease.lease_id: "C1"}
    assert board.get_challenge("C1").container_status == "available"
    assert any(event["kind"] == "submission_instance_close_failed"
               for event in board.events())

    supervisor._recover()

    assert board.active_leases() == []
    assert supervisor._pending_submission_closes == {}
    assert platform.close_calls == ["C1", "C1"]
    assert board.get_challenge("C1").container_status == "stopped"


def test_task_finished_stops_remaining_and_future_verification(board):
    seed(board, ["C1"])
    platform = NativeFakePlatform(board.list_challenges())
    platform.submit_script.append(PlatformError(
        "task finished", category=ERROR_TASK_FINISHED, status_code=409))
    supervisor = make_supervisor(
        board, platform, FakeWorker(_idle), FakeClock())
    remaining = FlagCandidate("flag{second}", "flag", "notes.md")
    supervisor._pending["C1"] = [
        FlagCandidate("flag{first}", "flag", "notes.md"), remaining]
    supervisor._artifacts["C1"] = {"notes.md"}

    results = supervisor.verify()
    again = supervisor.verify()

    assert len(results) == 1 and results[0].status == "task_finished"
    assert supervisor._pending["C1"] == [remaining]
    assert again == []
    assert len(platform.submit_calls) == 1
    assert supervisor._halted_reason == "task_finished"


def test_router_process_lease_fails_closed_for_live_or_unknown_owner(
        board, monkeypatch):
    seed(board, ["C1"])
    board.claim_router_process_lease(
        "prior-router", 12345, "prior-process-token", now=time.time(),
        lease_seconds=30)
    monkeypatch.setattr(
        "adapters.ctf.ctf_router.supervisor.process_is_alive",
        lambda _pid, _token: None)

    with pytest.raises(BoardError):
        make_supervisor(
            board, FakePlatform(board.list_challenges()), FakeWorker(_idle),
            FakeClock())


def test_a_ready_instance_without_an_address_can_still_record_a_candidate(board):
    """Local-only challenges expose no address; that must not block a flag."""

    class AddrlessPlatform(FakePlatform):
        def start(self, challenge_code):
            self.start_calls.append(challenge_code)
            current = self.challenges[challenge_code]
            self.challenges[challenge_code] = replace(
                current, container_status="available", container_addr=None)
            return {"unique_code": challenge_code, "container_addr": []}

    seed(board, ["C1"])
    platform = AddrlessPlatform(board.list_challenges())
    worker = FakeWorker([{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": "flag{local}", "question_id": "q1",
                   "evidence_ref": "notes.md"}],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()
    supervisor.tick()

    assert platform.submit_calls == []
    assert board.flag_attempt_status("C1", "q1", "flag{local}") == "recorded"
    assert board.get_challenge("C1").status != "solved"
    assert any(event["kind"] == "flag_candidate_recorded"
               for event in board.events())


def test_an_exited_solver_is_replaced_and_leaves_no_zombie(board):
    """A finished worker must be reaped, not left visible as running."""
    seed(board, ["C1"], container_addr="nc 127.0.0.1 12345")
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker([{
        "status": "progress", "artifacts": ["notes.md"],
        "flags": [{"value": "flag{later}", "question_id": "q1",
                   "evidence_ref": "notes.md"}],
    }])
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()   # start the worker
    supervisor.tick()   # ingest the flag and reap the exited handle

    assert worker.handles[0].stopped is True
    assert "worker-1" in supervisor._handles
    assert supervisor._handles["worker-1"] is not worker.handles[0]
    assert all(bool(getattr(handle, "alive", False))
               for handle in supervisor._handles.values())
    assert platform.submit_calls == []
    assert board.flag_attempt_status("C1", "q1", "flag{later}") == "recorded"
    status = supervisor.status_snapshot()
    card = next(item for item in status["workers"]
                if item["worker_id"] == "worker-1")
    assert card["state"] != "exited"


def test_recovery_gives_the_lease_worker_its_own_intent(board):
    seed(board, ["C1"])
    board.upsert_challenges([replace(
        board.get_challenge("C1"), container_status="available")])
    board.create_intent(Intent(
        intent_id="", challenge_code="C1", worker_id="worker-1",
        hypothesis="old attempt", technique="web-surface",
        signature="web-surface:C1:1"))
    board.acquire_lease("C1", "worker-2", ttl_seconds=600)
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor._recover()

    assert len(worker.starts) == 1
    task = worker.starts[0]
    assert task.worker_id == "worker-2"
    intents = board.intents("C1")
    assert intents[-1].worker_id == "worker-2"
    assert intents[0].status == "superseded"


def test_supervisor_tick_recovers_unknown_submission_without_a_lease(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle)
    clock = FakeClock()
    adapter = CallbackSubmissionAdapter(
        lambda _request: SubmissionResult(
            SubmissionStatus.UNKNOWN, "timeout"),
        lambda _request, _baseline: ReconciliationResult(
            ReconciliationStatus.ACCEPTED,
            receipt={"status": "accepted", "accepted": True,
                     "correct_flags": 1, "flag_count": 1},
            question_state=QuestionBaselineState.PRESENT))
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.ABSENT, 0)
    coordinator = SubmissionCoordinator(
        board, adapter, clock=clock, unknown_reconcile_seconds=0)
    verifier = FlagVerifier(board, platform, coordinator=coordinator)
    first = verifier.submit(
        "C1", FlagCandidate("flag{recover}", "flag", "notes.md"),
        worker_artifacts=["notes.md"])
    assert first.status == "unknown"
    supervisor = RouterSupervisor(
        board, Scheduler(board, lease_limit=3, worker_slots=5), platform,
        verifier, worker, clock=clock, sleep=lambda _seconds: None,
        active_slots=3, max_workers=5)

    results = supervisor.verify()

    assert any(result.accepted for result in results)
    assert worker.starts == []
    assert board.active_leases() == []
    assert board.get_challenge("C1").status == "solved"


def test_a_live_solver_blocks_a_second_assignment_to_its_challenge(board):
    seed(board, ["C1"])
    platform = FakePlatform(board.list_challenges())
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(board, platform, worker, FakeClock())

    supervisor.tick()
    assert len(worker.starts) == 1
    lease = board.active_leases()[0]
    board.release_lease(lease.lease_id, reason="test_expiry")

    supervisor.fill_slots()

    assert len(worker.starts) == 1


def test_an_unchanged_continue_is_recorded_once(board):
    seed(board, ["C1"])
    supervisor = make_supervisor(
        board, FakePlatform([]), FakeWorker(_idle), FakeClock())
    board.acquire_lease("C1", "worker-1")

    supervisor.decide()
    supervisor.decide()
    supervisor.decide()

    decisions = board.events(kind="router_decision")
    assert len(decisions) == 1
    assert decisions[0]["payload"]["action"] == "continue"
    assert decisions[0]["payload"]["reason"] == "within_budget"


def test_a_changed_decision_is_recorded_again(board, tmp_path):
    seed(board, ["C1"])
    supervisor = make_supervisor(
        board, FakePlatform([]), FakeWorker(_idle), FakeClock(),
        work_root=tmp_path)
    board.acquire_lease("C1", "worker-1")
    supervisor.decide()

    supervisor._context_tokens["C1"] = 170_000
    supervisor.decide()

    decisions = board.events(kind="router_decision")
    assert [(item["payload"]["action"], item["payload"]["reason"])
            for item in decisions] == [
        ("continue", "within_budget"),
        ("continue", "context_pressure_compress")]


def test_worker_work_time_pauses_while_stopped_and_resumes(board, tmp_path):
    seed(board, ["C1"])
    clock = FakeClock()
    worker = FakeWorker(_idle, auto_stop=False)
    supervisor = make_supervisor(
        board, FakePlatform([]), worker, clock, work_root=tmp_path)
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path / "work" / "C1", budget_seconds=300)

    assert supervisor.status_snapshot()["workers"][0]["work_seconds"] == 0.0
    supervisor._start_handle(task)
    clock.advance(5)
    assert supervisor.status_snapshot()["workers"][0]["work_seconds"] == 5.0

    supervisor._stop_handle("worker-1", "test_pause", release_lease=False)
    clock.advance(10)
    assert supervisor.status_snapshot()["workers"][0]["work_seconds"] == 5.0

    supervisor._start_handle(task)
    clock.advance(3)
    assert supervisor.status_snapshot()["workers"][0]["work_seconds"] == 8.0
    assert board.worker_work_seconds()["worker-1"] == 5.0


def test_worker_work_seconds_survive_a_new_board_instance(tmp_path):
    path = tmp_path / "board.sqlite3"
    first = RouterBoard(path)
    first.set_worker_work_seconds("worker-1", 42.5)
    first.close()

    reopened = RouterBoard(path)
    try:
        assert reopened.worker_work_seconds() == {"worker-1": 42.5}
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# out-of-process grant / receipt (subtask contract v1)
# ---------------------------------------------------------------------------
def _grant_task_for(supervisor, board, tmp_path, *, mode="scout",
                    budget_seconds=120, worker_id="worker-1"):
    challenge = board.get_challenge("C1")
    intent = Intent(intent_id="intent-1", challenge_code="C1",
                    worker_id=worker_id, hypothesis="h", technique="t",
                    signature=f"{mode}:{worker_id}")
    return supervisor._worker_task(challenge, worker_id, intent, fresh=True,
                                   mode=mode, budget_seconds=budget_seconds)


def _receipt_payload(*, child_id="worker-1", run_id="run-1",
                     domain_status="progress", tool_uses=4,
                     input_tokens=1200):
    return SubtaskReceipt(
        contract_version=SUBTASK_CONTRACT_VERSION, child_id=child_id,
        parent_id=DEFAULT_PARENT_ID, run_id=run_id, outcome="completed",
        usage=SubtaskUsage(tool_uses=tool_uses, input_tokens=input_tokens,
                           usage_complete=True),
        domain="ctf", domain_status=domain_status).to_dict()


def test_worker_task_writes_a_grant_with_the_wall_clock_budget(board, tmp_path):
    seed(board, ["C1"])
    clock = FakeClock()
    supervisor = make_supervisor(board, FakePlatform(board.list_challenges()),
                                 FakeWorker(_idle), clock)

    task = _grant_task_for(supervisor, board, tmp_path)
    grant = SubtaskGrant.from_dict(task.to_dict()["grant"])

    assert grant.child_id == "worker-1"
    assert grant.parent_id == DEFAULT_PARENT_ID
    assert grant.depth == 1
    assert grant.limits.max_seconds == 120
    assert grant.limits.deadline_epoch == clock.now + 120


def test_solve_grant_has_no_wall_clock_limit(board, tmp_path):
    seed(board, ["C1"])
    supervisor = make_supervisor(board, FakePlatform(board.list_challenges()),
                                 FakeWorker(_idle), FakeClock())

    task = _grant_task_for(supervisor, board, tmp_path, mode="solve",
                           budget_seconds=None)
    grant = SubtaskGrant.from_dict(task.to_dict()["grant"])

    assert grant.limits.max_seconds is None
    assert grant.limits.deadline_epoch is None


def test_validated_receipt_usage_wins_over_legacy_counters(board, tmp_path):
    seed(board, ["C1"])
    supervisor = make_supervisor(board, FakePlatform(board.list_challenges()),
                                 FakeWorker(_idle), FakeClock())
    task = WorkerTask(worker_id="worker-1", challenge_code="C1",
                      intent_id="intent-1", work_dir=tmp_path)
    handle = FakeWorkerHandle(task, [])
    report = WorkerReport(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        status="progress", commands=("a",), context_tokens=99,
        receipt=_receipt_payload(tool_uses=4, input_tokens=1200))

    supervisor._ingest_report(handle, report)

    budget = board.get_budget("C1")
    assert budget.used_tool_calls == 4
    assert budget.used_input_tokens == 1200


def test_mismatched_receipt_falls_back_to_legacy_fields(board, tmp_path):
    seed(board, ["C1"])
    supervisor = make_supervisor(board, FakePlatform(board.list_challenges()),
                                 FakeWorker(_idle), FakeClock())
    task = WorkerTask(worker_id="worker-1", challenge_code="C1",
                      intent_id="intent-1", work_dir=tmp_path)
    handle = FakeWorkerHandle(task, [])
    report = WorkerReport(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        status="progress", commands=("a", "b"), context_tokens=77,
        receipt=_receipt_payload(domain_status="solved"))

    supervisor._ingest_report(handle, report)

    budget = board.get_budget("C1")
    assert budget.used_tool_calls == 2
    assert budget.used_input_tokens == 77
    rejected = board.events(kind="worker_receipt_rejected")
    assert rejected
    assert "domain_status" in rejected[0]["payload"]["reason"]


def test_receipt_usage_ids_follow_the_run_not_the_report_list(board, tmp_path):
    seed(board, ["C1"])
    supervisor = make_supervisor(board, FakePlatform(board.list_challenges()),
                                 FakeWorker(_idle), FakeClock())
    task = WorkerTask(worker_id="worker-1", challenge_code="C1",
                      intent_id="intent-1", work_dir=tmp_path)
    handle = FakeWorkerHandle(task, [])
    report = WorkerReport(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        status="progress", commands=("a",), context_tokens=10,
        receipt=_receipt_payload(tool_uses=2, input_tokens=100))

    supervisor._ingest_report(handle, report)
    supervisor._ingest_report(handle, replace(report, elapsed_seconds=5.0))

    ids = [event["payload"]["usage_id"]
           for event in board.events(kind="budget_usage")]
    assert ids == ["report:run-1:0", "report:run-1:1"]
    assert board.get_budget("C1").used_tool_calls == 4


def test_worker_synthesizes_a_timed_out_receipt(tmp_path):
    task = WorkerTask(
        worker_id="worker-1", challenge_code="C1", intent_id="intent-1",
        work_dir=tmp_path,
        grant=SubtaskGrant(
            contract_version=SUBTASK_CONTRACT_VERSION, child_id="worker-1",
            parent_id=DEFAULT_PARENT_ID, depth=1, limits=SubtaskLimits(
                max_seconds=30)).to_dict())

    payload = _synthesize_receipt(task, status="error", commands=("a", "b"),
                                  elapsed=1.5, summary="", timed_out=True)
    receipt = SubtaskReceipt.from_dict(payload)

    assert receipt.outcome == "timed_out"
    assert receipt.child_id == "worker-1"
    assert receipt.parent_id == DEFAULT_PARENT_ID
    assert receipt.domain == "ctf"
    assert receipt.domain_status == "error"
    assert receipt.usage.tool_uses == 2
    assert receipt.usage.duration_ms == 1500
    # The worker does not observe cumulative model usage; None is not zero.
    assert receipt.usage.input_tokens is None
    assert receipt.usage.usage_complete is False
