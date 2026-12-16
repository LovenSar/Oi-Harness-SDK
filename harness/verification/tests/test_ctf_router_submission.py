from __future__ import annotations

from collections import deque
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import BoardError, Challenge, Fact, FlagCandidate
from adapters.ctf.ctf_router.submission import (
    CallbackSubmissionAdapter, ExternalCommandSubmissionAdapter,
    QuestionBaselineState,
    ReconciliationResult, ReconciliationStatus, SubmissionBaseline,
    SubmissionCoordinator, SubmissionRequest,
    SubmissionResult, SubmissionStatus, validate_submission_command_argv,
)
from adapters.ctf.ctf_router.verifier import (
    VERIFY_AUTH_ERROR, VERIFY_CORRECT, VERIFY_DUPLICATE, VERIFY_INVALID,
    VERIFY_RETRYABLE, VERIFY_RETRY_EXHAUSTED, VERIFY_TASK_FINISHED,
    VERIFY_UNKNOWN, VERIFY_UNCONFIRMED, VERIFY_WRONG, FlagVerifier,
)


class FakeClock:
    def __init__(self, now: float = 100.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class ScriptedAdapter:
    def __init__(self, results=(), reconciliations=()):
        self.results = deque(results)
        self.reconciliations = deque(reconciliations)
        self.submissions: list[SubmissionRequest] = []
        self.reconcile_calls: list[tuple[SubmissionRequest, int]] = []

    def submit(self, request: SubmissionRequest) -> SubmissionResult:
        self.submissions.append(request)
        value = self.results.popleft()
        if isinstance(value, BaseException):
            raise value
        return value

    def reconcile(self, request: SubmissionRequest,
                  baseline_correct_flags: int) -> ReconciliationResult:
        self.reconcile_calls.append((request, baseline_correct_flags))
        return self.reconciliations.popleft()


def _make_board(path: Path, *, flag_count: int = 1) -> RouterBoard:
    board = RouterBoard(path)
    board.upsert_challenges([Challenge(
        code="C1", flag_count=flag_count, correct_flags=0,
        container_status="available", status="open")])
    board.add_fact(Fact(
        fact_id="evidence:C1", challenge_code="C1", kind="observation",
        statement="answer appears in worker evidence", evidence_ref="evidence.txt",
        source_worker="worker-1"))
    return board


def _candidate(value: str = "flag{candidate}", question_id: str = "q1"):
    return FlagCandidate(value=value, question_id=question_id,
                         evidence_ref="evidence.txt", source_call_id="call-1")


def _stable_flag_fact(code: str, question_id: str, value: str) -> Fact:
    digest = hashlib.sha256(question_id.encode("utf-8")).hexdigest()[:10]
    return Fact(
        fact_id=f"flag:{code}:{digest}", challenge_code=code,
        kind="flag_correct", statement=value, evidence_ref="receipt",
        source_worker="router")


def _verifier(board, adapter, clock=None, **coordinator_options):
    options = {
        "unknown_reconcile_seconds": 10.0,
        "claim_lease_seconds": 5.0,
        "retry_base_seconds": 5.0,
    }
    options.update(coordinator_options)
    coordinator = SubmissionCoordinator(
        board, adapter, clock=clock or FakeClock(),
        **options)
    return FlagVerifier(board, object(), coordinator=coordinator)


def _baseline_protocol_adapter(kind, tmp_path, mode):
    actions = []
    if kind == "callback":
        def submit(_request):
            actions.append("submit")
            return SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")

        def reconcile(_request, _baseline):
            actions.append("reconcile")
            if mode == "accepted":
                return ReconciliationResult(
                    ReconciliationStatus.ACCEPTED,
                    receipt={"status": "accepted", "accepted": True,
                             "correct_flags": 1, "flag_count": 1},
                    question_state=QuestionBaselineState.PRESENT)
            return ReconciliationResult(
                ReconciliationStatus.NOT_ACCEPTED,
                question_state=QuestionBaselineState.ABSENT)

        def baseline(_request):
            actions.append("baseline")
            return SubmissionBaseline(QuestionBaselineState.ABSENT, 0)

        return (CallbackSubmissionAdapter(
            submit, reconcile=reconcile, baseline=baseline),
            lambda: list(actions))

    action_path = tmp_path / f"{mode}-actions.txt"
    script = (
        "import json,sys\n"
        "request=json.load(sys.stdin)\n"
        "with open(sys.argv[2], 'a', encoding='utf-8') as stream:\n"
        "    stream.write(request['action']+'\\n')\n"
        "mode=sys.argv[1]\n"
        "if request['action']=='baseline':\n"
        "    response={'protocol_version':1,'question_state':'absent',"
        "'correct_flags':0}\n"
        "elif request['action']=='submit':\n"
        "    response={'protocol_version':1,'status':'unknown',"
        "'error_category':'timeout'}\n"
        "elif mode=='accepted':\n"
        "    response={'protocol_version':1,'status':'accepted',"
        "'question_state':'present','receipt':{'accepted':True,"
        "'correct_flags':1,'flag_count':1}}\n"
        "else:\n"
        "    response={'protocol_version':1,'status':'not_accepted',"
        "'question_state':'absent'}\n"
        "print(json.dumps(response))\n")
    adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "-c", script, mode, str(action_path)], env={})
    return adapter, lambda: action_path.read_text(encoding="utf-8").splitlines()


def test_correct_and_duplicate_are_durable_idempotent_and_update_fact(tmp_path):
    board = _make_board(tmp_path / "correct.sqlite3")
    adapter = ScriptedAdapter([
        SubmissionResult(SubmissionStatus.ACCEPTED, receipt={
            "status": "correct", "accepted": True, "correct_flags": 1,
            "flag_count": 1}),
    ])
    verifier = _verifier(board, adapter)

    accepted = verifier.submit("C1", _candidate(), worker_id="worker-1")
    duplicate = verifier.submit("C1", _candidate(), worker_id="worker-1")

    assert accepted.status == VERIFY_CORRECT
    assert accepted.accepted and accepted.solved
    assert accepted.receipt["accepted"] is True
    assert duplicate.status == VERIFY_DUPLICATE and duplicate.accepted
    assert len(adapter.submissions) == 1
    assert board.get_challenge("C1").correct_flags == 1
    facts = [fact for fact in board.facts("C1") if fact.kind == "flag_correct"]
    assert len(facts) == 1 and facts[0].statement == "flag{candidate}"
    assert len(board.events(kind="flag_verified")) == 1
    assert board.flag_attempt_status("C1", "q1", "flag{candidate}") == "correct"
    board.close()


def test_duplicate_adapter_result_is_accepted_without_a_second_request(tmp_path):
    board = _make_board(tmp_path / "duplicate.sqlite3")
    adapter = ScriptedAdapter([SubmissionResult(
        SubmissionStatus.DUPLICATE,
        receipt={"status": "duplicate", "duplicate": True, "accepted": True})])
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate())
    repeated = verifier.submit("C1", _candidate())

    assert result.status == VERIFY_DUPLICATE and result.accepted
    assert repeated.accepted and len(adapter.submissions) == 1
    assert board.get_challenge("C1").correct_flags == 1
    assert board.flag_submission_attempts(result.submission_id)[0]["status"] == "accepted"
    board.close()


@pytest.mark.parametrize(
    "adapter_status,expected,rejected_count",
    [(SubmissionStatus.WRONG, VERIFY_WRONG, 1),
     (SubmissionStatus.INVALID, VERIFY_INVALID, 1)],
)
def test_wrong_and_invalid_are_terminal_and_count_as_rejections(
        tmp_path, adapter_status, expected, rejected_count):
    board = _make_board(tmp_path / f"{expected}.sqlite3")
    verifier = _verifier(board, ScriptedAdapter([
        SubmissionResult(adapter_status, error_category="wrong_answer")]))

    result = verifier.submit("C1", _candidate())

    assert result.status == expected
    assert board.rejected_flag_count("C1", "q1") == rejected_count
    assert board.flag_attempt_status("C1", "q1", "flag{candidate}") == expected
    assert len(board.flag_submission_attempts(result.submission_id)) == 1
    board.close()


@pytest.mark.parametrize(
    "error_category,expected",
    [("authentication", VERIFY_AUTH_ERROR),
     ("task_finished", VERIFY_TASK_FINISHED)],
)
def test_auth_and_task_finished_are_terminal_without_wrong_penalty(
        tmp_path, error_category, expected):
    board = _make_board(tmp_path / f"{expected}.sqlite3")
    status = (SubmissionStatus.AUTH_ERROR if expected == VERIFY_AUTH_ERROR
              else SubmissionStatus.TASK_FINISHED)
    verifier = _verifier(board, ScriptedAdapter([
        SubmissionResult(status, error_category=error_category)]))

    result = verifier.submit("C1", _candidate())

    assert result.status == expected and result.terminal
    assert board.rejected_flag_count("C1", "q1") == 0
    assert board.flag_submission_attempts(result.submission_id)[0]["error_category"] == error_category
    board.close()


@pytest.mark.parametrize("retry_after", [None, 10.0])
def test_retryable_platform_responses_back_off_then_retry_with_bounded_attempts(
        tmp_path, retry_after):
    board = _make_board(tmp_path / f"retry-{retry_after}.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter([
        SubmissionResult(SubmissionStatus.RETRYABLE, "rate_limited", retry_after),
        SubmissionResult(SubmissionStatus.ACCEPTED),
    ])
    verifier = _verifier(board, adapter, clock, max_attempts=2)

    first = verifier.submit("C1", _candidate())
    clock.advance(4)
    early = verifier.recover()
    assert first.status == VERIFY_RETRYABLE
    assert early[0].status == VERIFY_RETRYABLE
    assert early[0].error_category == "rate_limited"
    assert len(adapter.submissions) == 1
    clock.advance((retry_after or 5.0) - 4)
    recovered = verifier.recover()
    assert recovered[0].accepted
    assert len(adapter.submissions) == 2
    assert [row["attempt_number"] for row in
            board.flag_submission_attempts(first.submission_id)] == [1, 2]
    assert board.rejected_flag_count("C1", "q1") == 0
    board.close()


def test_retryable_attempt_limit_exhausts_without_marking_flag_wrong(tmp_path):
    board = _make_board(tmp_path / "retry-limit.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter([
        SubmissionResult(SubmissionStatus.RETRYABLE, "platform_busy"),
        SubmissionResult(SubmissionStatus.RETRYABLE, "platform_busy"),
    ])
    verifier = _verifier(board, adapter, clock, max_attempts=2,
                         retry_base_seconds=1.0)

    first = verifier.submit("C1", _candidate())
    clock.advance(1)
    second = verifier.recover()[0]

    assert first.status == VERIFY_RETRYABLE
    assert second.status == VERIFY_RETRY_EXHAUSTED
    assert verifier.recover() == []
    assert len(adapter.submissions) == 2
    assert board.rejected_flag_count("C1", "q1") == 0
    board.close()


def test_unknown_reconciles_accepted_without_resending(tmp_path):
    board = _make_board(tmp_path / "unknown-accepted.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter(
        [SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")],
        [ReconciliationResult(ReconciliationStatus.ACCEPTED,
                              receipt={"status": "accepted", "accepted": True,
                                       "correct_flags": 1, "flag_count": 1},
                              question_state=QuestionBaselineState.PRESENT)])
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.ABSENT, 0)
    verifier = _verifier(board, adapter, clock)

    first = verifier.submit("C1", _candidate())
    clock.advance(10)
    recovered = verifier.recover()[0]

    assert first.status == VERIFY_UNKNOWN
    assert recovered.status == VERIFY_CORRECT and recovered.accepted
    assert len(adapter.submissions) == 1
    assert len(adapter.reconcile_calls) == 1
    assert board.get_challenge("C1").correct_flags == 1
    board.close()


def test_unknown_not_accepted_waits_again_before_bounded_retry(tmp_path):
    board = _make_board(tmp_path / "unknown-not-accepted.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter(
        [SubmissionResult(SubmissionStatus.UNKNOWN, "connection_lost"),
         SubmissionResult(SubmissionStatus.ACCEPTED)],
        [ReconciliationResult(ReconciliationStatus.NOT_ACCEPTED)])
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.ABSENT, 0)
    verifier = _verifier(board, adapter, clock, max_attempts=2)

    first = verifier.submit("C1", _candidate())
    clock.advance(10)
    not_accepted = verifier.recover()[0]
    clock.advance(4)
    waiting = verifier.recover()[0]
    assert first.status == VERIFY_UNKNOWN
    assert not_accepted.status == VERIFY_RETRYABLE
    assert waiting.status == VERIFY_RETRYABLE
    assert len(adapter.submissions) == 1
    clock.advance(1)
    retried = verifier.recover()[0]
    assert retried.accepted and len(adapter.submissions) == 2
    assert [row["action"] for row in board.flag_submission_attempts(first.submission_id)] == [
        "submit", "reconcile", "submit"]
    board.close()


def test_unknown_reconciliation_remains_unknown_and_never_resends(tmp_path):
    board = _make_board(tmp_path / "unknown-stays.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter(
        [SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")],
        [ReconciliationResult(ReconciliationStatus.UNKNOWN),
         ReconciliationResult(ReconciliationStatus.UNKNOWN)])
    verifier = _verifier(board, adapter, clock)

    first = verifier.submit("C1", _candidate())
    clock.advance(10)
    second = verifier.recover()[0]
    assert second.status == VERIFY_UNKNOWN
    clock.advance(9)
    third = verifier.recover()[0]
    assert third.status == VERIFY_UNKNOWN
    assert len(adapter.submissions) == 1
    assert len(adapter.reconcile_calls) == 1
    clock.advance(1)
    verifier.recover()
    assert len(adapter.submissions) == 1
    assert len(adapter.reconcile_calls) == 2
    assert board.flag_submission_attempts(first.submission_id)[0]["action"] == "submit"
    board.close()


def test_shared_database_allows_only_one_in_flight_claim(tmp_path):
    path = tmp_path / "concurrent.sqlite3"
    board_a = _make_board(path)
    board_b = RouterBoard(path)
    entered = threading.Event()
    release = threading.Event()

    class BlockingAdapter(ScriptedAdapter):
        def submit(self, request):
            self.submissions.append(request)
            entered.set()
            assert release.wait(3)
            return SubmissionResult(SubmissionStatus.ACCEPTED)

    adapter_a = BlockingAdapter()
    adapter_b = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    clock = FakeClock()
    coordinator_a = SubmissionCoordinator(board_a, adapter_a, clock=clock)
    coordinator_b = SubmissionCoordinator(board_b, adapter_b, clock=clock)
    errors: list[BaseException] = []

    def first_submit():
        try:
            coordinator_a.submit_candidate(
                "C1", "q1", "flag{candidate}", evidence_ref="evidence.txt")
        except BaseException as exc:  # pragma: no cover - failure is surfaced below
            errors.append(exc)

    thread = threading.Thread(target=first_submit)
    thread.start()
    assert entered.wait(3)
    second = coordinator_b.submit_candidate(
        "C1", "q1", "flag{candidate}", evidence_ref="evidence.txt")
    release.set()
    thread.join(3)

    assert not errors and not thread.is_alive()
    assert second.status == "unknown"
    assert len(adapter_a.submissions) == 1
    assert not adapter_b.submissions
    row = board_a.flag_submission_for_fingerprint(
        adapter_a.submissions[0].request_fingerprint)
    started = board_a.events(kind="flag_submission_attempt_started")[-1]
    assert row and row["attempt_count"] == 1 and row["claim_owner"] == ""
    assert started["payload"]["claim_owner"].startswith("router-")
    assert len(board_a.flag_submission_attempts(row["submission_id"])) == 1
    board_b.close()
    board_a.close()


def test_expired_in_flight_recovers_by_reconcile_before_any_resend(tmp_path):
    board = _make_board(tmp_path / "crash.sqlite3")
    clock = FakeClock()
    fingerprint = "f" * 64
    row = board.create_flag_submission(
        "C1", "q1", "flag{candidate}", fingerprint,
        evidence_ref="evidence.txt", source_worker="worker-1",
        baseline_correct_flags=0, now=clock())
    claimed = board.claim_flag_submission(
        row["submission_id"], "old-router", now=clock(), lease_seconds=5,
        max_attempts=4, unknown_wait=0)
    assert claimed["claimed"] and claimed["action"] == "submit"
    assert board.update_flag_submission_baseline(
        row["submission_id"], claimed["claim_token"], claimed["attempt_id"],
        question_state="absent", correct_flags=0, now=clock())
    clock.advance(6)
    adapter = ScriptedAdapter(
        [], [ReconciliationResult(
            ReconciliationStatus.ACCEPTED,
            question_state=QuestionBaselineState.PRESENT)])
    verifier = _verifier(board, adapter, clock, unknown_reconcile_seconds=0)

    recovered = verifier.recover()[0]

    assert recovered.accepted
    assert not adapter.submissions
    assert len(adapter.reconcile_calls) == 1
    attempts = board.flag_submission_attempts(row["submission_id"])
    assert [attempt["status"] for attempt in attempts] == ["unknown", "accepted"]
    assert any(event["kind"] == "flag_submission_recovered_unknown"
               for event in board.events())
    board.close()


def test_submit_claim_refreshes_baseline_and_reconcile_keeps_it(tmp_path):
    board = _make_board(tmp_path / "fresh-baseline.sqlite3", flag_count=3)
    clock = FakeClock()
    row = board.create_flag_submission(
        "C1", "q2", "flag{candidate}", "b" * 64,
        baseline_correct_flags=0, now=clock())
    board.upsert_challenges([Challenge(
        code="C1", flag_count=3, correct_flags=1, status="open")])
    adapter = ScriptedAdapter(
        [SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")],
        [ReconciliationResult(ReconciliationStatus.UNKNOWN)])
    coordinator = SubmissionCoordinator(
        board, adapter, clock=clock, unknown_reconcile_seconds=0)

    first = coordinator.recover()[0]
    assert first.status == "unknown"
    saved = board.flag_submission(row["submission_id"])
    assert saved["baseline_correct_flags"] == 1
    board.upsert_challenges([Challenge(
        code="C1", flag_count=3, correct_flags=2, status="open")])

    coordinator.recover()

    assert adapter.reconcile_calls[0][1] == 1
    assert board.flag_submission(row["submission_id"])[
        "baseline_correct_flags"] == 1
    board.close()


def test_stable_question_fact_precheck_records_duplicate_without_transport(tmp_path):
    board = _make_board(tmp_path / "stable-duplicate.sqlite3")
    board.add_fact(_stable_flag_fact("C1", "q1", "flag{candidate}"))
    adapter = ScriptedAdapter()
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate())

    row = board.flag_submission_for_fingerprint(result.request_fingerprint)
    assert result.status == VERIFY_DUPLICATE and result.accepted
    assert row["status"] == "accepted" and row["result_status"] == "duplicate"
    assert row["attempt_count"] == 0 and adapter.submissions == []
    assert any(event["kind"] == "flag_submission_stable_fact_duplicate"
               for event in board.events())
    board.close()


def test_stable_question_fact_conflict_is_terminal_and_audited(tmp_path):
    board = _make_board(tmp_path / "stable-conflict.sqlite3")
    board.add_fact(_stable_flag_fact("C1", "q1", "flag{other}"))
    adapter = ScriptedAdapter()
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate())

    row = board.flag_submission_for_fingerprint(result.request_fingerprint)
    assert result.status == VERIFY_INVALID
    assert row["status"] == "invalid"
    assert row["error_category"] == "stable_fact_conflict"
    assert row["attempt_count"] == 0 and adapter.submissions == []
    assert board.flag_attempt_status("C1", "q1", "flag{candidate}") == "invalid"
    assert any(event["kind"] == "flag_submission_stable_fact_conflict"
               for event in board.events())
    board.close()


def test_single_flag_claim_is_exclusive_across_question_ids(tmp_path):
    board = _make_board(tmp_path / "single-flag-claim.sqlite3")
    first = board.create_flag_submission("C1", "q1", "flag{one}", "a" * 64)
    second = board.create_flag_submission("C1", "q2", "flag{two}", "b" * 64)
    gate = threading.Barrier(3)
    results = []

    def claim(row, owner):
        gate.wait()
        results.append(board.claim_flag_submission(
            row["submission_id"], owner, now=100, lease_seconds=30,
            max_attempts=4, unknown_wait=0))

    threads = [
        threading.Thread(target=claim, args=(first, "router-q1")),
        threading.Thread(target=claim, args=(second, "router-q2")),
    ]
    for thread in threads:
        thread.start()
    gate.wait()
    for thread in threads:
        thread.join()

    assert sum(bool(result["claimed"]) for result in results) == 1
    blocked = next(result for result in results if not result["claimed"])
    assert blocked["reason"] == "challenge_uncertain"
    started = board.events(kind="flag_submission_attempt_started")
    assert len(started) == 1
    assert started[0]["payload"]["question_id"] in {"q1", "q2"}
    board.close()


def test_single_flag_fact_identity_is_shared_across_question_ids(tmp_path):
    board = _make_board(tmp_path / "single-flag-facts.sqlite3")
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    verifier = _verifier(board, adapter)

    accepted = verifier.submit(
        "C1", _candidate("flag{same}", "q1"), worker_id="worker-1")
    duplicate = verifier.submit(
        "C1", _candidate("flag{same}", "q2"), worker_id="worker-2")
    duplicate_row = board.create_flag_submission(
        "C1", "q2", "flag{same}", "e" * 64)
    conflict_row = board.create_flag_submission(
        "C1", "q2", "flag{different}", "f" * 64)

    facts = [fact for fact in board.facts("C1")
             if fact.kind == "flag_correct"]
    expected_fact_id = _stable_flag_fact("C1", "flag", "flag{same}").fact_id
    assert accepted.status == VERIFY_CORRECT
    assert duplicate.status in {VERIFY_DUPLICATE, VERIFY_INVALID}
    assert duplicate.accepted is False or duplicate.status == VERIFY_DUPLICATE
    assert duplicate_row["status"] == "accepted"
    assert duplicate_row["result_status"] == "duplicate"
    assert conflict_row["status"] == "invalid"
    assert conflict_row["error_category"] == "stable_fact_conflict"
    assert len(adapter.submissions) == 1
    assert len(facts) == 1 and facts[0].fact_id == expected_fact_id
    assert board.flag_attempt_status("C1", "q4", "flag{same}") in {
        "correct", "duplicate"}
    assert any(event["payload"].get("question_id") == "q2"
               for event in board.events(kind="flag_submission_candidate"))
    assert duplicate_row["question_id"] == conflict_row["question_id"] == "q2"
    board.close()


def test_single_flag_rejection_budget_cannot_be_rotated_by_question_id(tmp_path):
    board = _make_board(tmp_path / "single-flag-budget.sqlite3")
    wrong = SubmissionResult(SubmissionStatus.WRONG, "wrong_answer")
    adapter = ScriptedAdapter([wrong, wrong, wrong])
    verifier = _verifier(board, adapter)

    results = [verifier.submit(
        "C1", _candidate(f"flag{{wrong-{index}}}", f"q{index}"))
        for index in range(1, 5)]

    assert [request.question_id for request in adapter.submissions] == [
        "q1", "q2", "q3"]
    assert len(adapter.submissions) == 3
    assert all(result.status == VERIFY_WRONG for result in results[:3])
    assert results[3].status == VERIFY_INVALID
    assert "budget exhausted" in results[3].reason
    assert board.rejected_flag_count("C1", "q4") == 3
    board.close()


def test_single_flag_reads_legacy_qid_facts_and_attempts(tmp_path):
    fact_board = _make_board(tmp_path / "legacy-qid-fact.sqlite3")
    fact_board.add_fact(_stable_flag_fact("C1", "q1", "flag{legacy}"))
    fact_adapter = ScriptedAdapter()
    fact_verifier = _verifier(fact_board, fact_adapter)
    duplicate = fact_verifier.submit(
        "C1", _candidate("flag{legacy}", "q2"))
    assert duplicate.status == VERIFY_DUPLICATE and duplicate.accepted
    assert fact_adapter.submissions == []
    assert len([fact for fact in fact_board.facts("C1")
                if fact.kind == "flag_correct"]) == 1
    fact_board.close()

    attempt_board = _make_board(tmp_path / "legacy-qid-attempts.sqlite3")
    for index in range(1, 4):
        attempt_board.record_flag_attempt(
            "C1", f"old-q{index}", f"flag{{legacy-wrong-{index}}}", "wrong")
    assert attempt_board.rejected_flag_count("C1", "new-qid") == 3
    attempt_adapter = ScriptedAdapter()
    attempt_verifier = _verifier(attempt_board, attempt_adapter)
    blocked = attempt_verifier.submit(
        "C1", _candidate("flag{legacy-fourth}", "new-qid"))
    assert blocked.status == VERIFY_INVALID
    assert "budget exhausted" in blocked.reason
    assert attempt_adapter.submissions == []
    attempt_board.close()


def test_recover_conflict_for_one_submission_does_not_block_another(tmp_path):
    board = _make_board(
        tmp_path / "recover-stable-conflict.sqlite3", flag_count=3)
    first = board.create_flag_submission("C1", "q1", "flag{one}", "1" * 64)
    second = board.create_flag_submission("C1", "q2", "flag{two}", "2" * 64)
    board.add_fact(_stable_flag_fact("C1", "q1", "flag{other}"))
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    verifier = _verifier(board, adapter)

    results = verifier.recover()

    assert len(results) == 1 and results[0].question_id == "q2"
    assert board.flag_submission(first["submission_id"])["error_category"] == "stable_fact_conflict"
    assert board.flag_submission(second["submission_id"])["status"] == "accepted"
    assert len(adapter.submissions) == 1
    board.close()


def test_multiflag_claim_facts_and_rejection_budget_stay_question_scoped(
        tmp_path):
    board = _make_board(tmp_path / "multiflag-question-scope.sqlite3",
                        flag_count=3)
    first = board.create_flag_submission("C1", "q1", "flag{one}", "c" * 64)
    second = board.create_flag_submission("C1", "q2", "flag{two}", "d" * 64)
    first_claim = board.claim_flag_submission(
        first["submission_id"], "router-q1", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    second_claim = board.claim_flag_submission(
        second["submission_id"], "router-q2", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    assert first_claim["claimed"] and second_claim["claimed"]

    board.finish_flag_submission(
        first["submission_id"], first_claim["claim_token"],
        first_claim["attempt_id"], status="accepted", result_status="correct",
        now=101)
    board.finish_flag_submission(
        second["submission_id"], second_claim["claim_token"],
        second_claim["attempt_id"], status="accepted", result_status="correct",
        now=102)
    facts = [fact for fact in board.facts("C1")
             if fact.kind == "flag_correct"]
    assert {fact.fact_id for fact in facts} == {
        _stable_flag_fact("C1", "q1", "flag{one}").fact_id,
        _stable_flag_fact("C1", "q2", "flag{two}").fact_id,
    }
    assert board.get_challenge("C1").correct_flags == 2

    for index in range(3):
        board.record_flag_attempt(
            "C1", "q1", f"flag{{q1-wrong-{index}}}", "wrong")
    board.record_flag_attempt("C1", "q2", "flag{q2-wrong}", "invalid")
    assert board.rejected_flag_count("C1", "q1") == 3
    assert board.rejected_flag_count("C1", "q2") == 1
    assert board.flag_attempt_status(
        "C1", "q2", "flag{q1-wrong-0}") == ""
    board.close()


def test_finish_concurrent_stable_fact_conflict_is_terminal_without_overwrite(tmp_path):
    board = _make_board(tmp_path / "finish-stable-conflict.sqlite3")
    row = board.create_flag_submission(
        "C1", "q1", "flag{candidate}", "3" * 64)
    claim = board.claim_flag_submission(
        row["submission_id"], "router-a", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    existing = _stable_flag_fact("C1", "q1", "flag{other}")
    board.add_fact(existing)

    finished = board.finish_flag_submission(
        row["submission_id"], claim["claim_token"], claim["attempt_id"],
        status="accepted", result_status="correct", now=101)

    assert finished["status"] == "invalid"
    assert finished["error_category"] == "stable_fact_conflict"
    assert [fact.statement for fact in board.facts("C1", ["flag_correct"])] == [
        "flag{other}"]
    assert board.flag_submission_attempts(row["submission_id"])[0]["status"] == "invalid"
    board.close()


def test_finish_rejects_stale_attempt_callbacks_and_clears_claim_fields(tmp_path):
    board = _make_board(tmp_path / "stale-callback.sqlite3")
    row = board.create_flag_submission(
        "C1", "q1", "flag{candidate}", "4" * 64)
    claim = board.claim_flag_submission(
        row["submission_id"], "router-owner", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    event = board.events(kind="flag_submission_attempt_started")[-1]
    assert event["payload"]["claim_owner"] == "router-owner"

    assert board.finish_flag_submission(
        row["submission_id"], claim["claim_token"], "wrong-attempt",
        status="accepted", result_status="correct", now=101) is None
    finished = board.finish_flag_submission(
        row["submission_id"], claim["claim_token"], claim["attempt_id"],
        status="wrong", result_status="wrong", now=102)
    stale = board.finish_flag_submission(
        row["submission_id"], claim["claim_token"], claim["attempt_id"],
        status="accepted", result_status="correct", now=103)
    saved = board.flag_submission(row["submission_id"])

    assert finished["status"] == "wrong" and stale is None
    assert saved["status"] == "wrong"
    assert saved["claim_token"] is None and saved["claim_owner"] == ""
    assert saved["lease_expires_at"] is None
    assert board.flag_submission_attempts(row["submission_id"])[0]["status"] == "wrong"
    assert board.facts("C1", ["flag_correct"]) == []
    board.close()


def test_missing_instance_retry_does_not_exhaust_attempt_limit(tmp_path):
    board = _make_board(tmp_path / "missing-instance-retry.sqlite3")
    adapter = ScriptedAdapter([SubmissionResult(
        SubmissionStatus.RETRYABLE, "submission_instance_unavailable")])
    verifier = _verifier(board, adapter, max_attempts=1)

    result = verifier.submit("C1", _candidate())
    saved = board.flag_submission(result.submission_id)

    assert result.status == VERIFY_RETRYABLE
    assert saved["status"] == "retryable"
    assert saved["attempt_count"] == 0
    assert adapter.submissions
    assert board.flag_submission_attempts(result.submission_id)[0]["status"] == "retryable"
    board.close()


def test_recorded_candidate_upgrades_and_submits_when_adapter_is_added(tmp_path):
    board = _make_board(tmp_path / "recorded-upgrade.sqlite3")
    unconfigured = _verifier(board, None)
    first = unconfigured.submit("C1", _candidate())
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    configured = _verifier(board, adapter)

    upgraded = configured.submit("C1", _candidate())

    assert first.status == VERIFY_UNCONFIRMED
    assert upgraded.status == VERIFY_CORRECT
    assert len(adapter.submissions) == 1
    assert board.flag_submission(upgraded.submission_id)["status"] == "accepted"
    board.close()


def test_recover_upgrades_recorded_candidate_when_adapter_is_added(tmp_path):
    board = _make_board(tmp_path / "recorded-recover.sqlite3")
    unconfigured = _verifier(board, None)
    first = unconfigured.submit("C1", _candidate())
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    configured = _verifier(board, adapter)

    recovered = configured.recover()

    assert first.status == VERIFY_UNCONFIRMED
    assert recovered[0].status == VERIFY_CORRECT
    assert len(adapter.submissions) == 1
    assert board.flag_submission(first.submission_id)["status"] == "accepted"
    board.close()


def test_callback_exception_and_receipt_secrets_never_reach_database_or_events(tmp_path):
    board = _make_board(tmp_path / "redaction.sqlite3")
    sentinel = "TEST_SECRET_DO_NOT_STORE"

    class UnsafeAdapter:
        def submit(self, request):
            raise RuntimeError(sentinel)

    verifier = _verifier(board, UnsafeAdapter())
    result = verifier.submit("C1", _candidate())

    assert result.status == VERIFY_UNKNOWN
    assert sentinel not in json.dumps(board.events())
    assert sentinel not in json.dumps(board.flag_submission_attempts(result.submission_id))
    assert sentinel not in json.dumps(board.flag_submission(result.submission_id))
    board.close()


@pytest.mark.parametrize("adapter_kind", ["callback", "external"])
def test_baseline_absent_unknown_then_accepted_reconcile_restores_flag(
        tmp_path, adapter_kind):
    board = _make_board(tmp_path / f"baseline-accepted-{adapter_kind}.sqlite3")
    clock = FakeClock()
    adapter, actions = _baseline_protocol_adapter(
        adapter_kind, tmp_path, "accepted")
    verifier = _verifier(board, adapter, clock)

    first = verifier.submit("C1", _candidate())
    saved = board.flag_submission(first.submission_id)
    assert first.status == VERIFY_UNKNOWN
    assert saved["baseline_question_state"] == "absent"
    assert actions() == ["baseline", "submit"]

    clock.advance(10)
    recovered = verifier.recover()[0]

    assert recovered.status == VERIFY_CORRECT and recovered.accepted
    assert actions() == ["baseline", "submit", "reconcile"]
    assert board.get_challenge("C1").correct_flags == 1
    board.close()


@pytest.mark.parametrize("adapter_kind", ["callback", "external"])
def test_baseline_absent_not_accepted_waits_then_bounds_real_sends(
        tmp_path, adapter_kind):
    board = _make_board(tmp_path / f"baseline-retry-{adapter_kind}.sqlite3")
    clock = FakeClock()
    adapter, actions = _baseline_protocol_adapter(
        adapter_kind, tmp_path, "not_accepted")
    verifier = _verifier(
        board, adapter, clock, max_attempts=2,
        unknown_reconcile_seconds=0,
        authoritative_qid_grace_seconds=10,
        minimum_qid_reconcile_checks=2, retry_base_seconds=1)

    first = verifier.submit("C1", _candidate())
    assert first.status == VERIFY_UNKNOWN
    assert actions().count("submit") == 1

    clock.advance(10)
    first_check = verifier.recover()[0]
    saved = board.flag_submission(first.submission_id)
    assert first_check.status == VERIFY_UNKNOWN
    assert saved["reconcile_checks"] == 1
    assert actions().count("submit") == 1

    clock.advance(10)
    retryable = verifier.recover()[0]
    saved = board.flag_submission(first.submission_id)
    assert retryable.status == VERIFY_RETRYABLE
    assert saved["reconcile_checks"] >= 2
    assert clock() - saved["reconcile_started_at"] >= 10
    assert actions().count("submit") == 1

    clock.advance(1)
    second_send = verifier.recover()[0]
    assert second_send.status == VERIFY_UNKNOWN
    assert actions().count("submit") == 2
    assert board.flag_submission(first.submission_id)["attempt_count"] == 2

    terminal = second_send
    for _ in range(5):
        if terminal.status == VERIFY_RETRY_EXHAUSTED:
            break
        clock.advance(10)
        outcomes = verifier.recover()
        if outcomes:
            terminal = outcomes[0]

    assert terminal.status == VERIFY_RETRY_EXHAUSTED
    assert actions().count("submit") == 2
    assert board.flag_submission(first.submission_id)["attempt_count"] == 2
    board.close()


def test_callback_submission_baseline_missing_exception_and_invalid_fields_are_unknown(
        tmp_path):
    request = SubmissionRequest("C1", "q1", "flag{candidate}", "a" * 64)
    submit = lambda _request: SubmissionResult(SubmissionStatus.UNKNOWN)
    absent_callback = CallbackSubmissionAdapter(submit)
    assert absent_callback.submission_baseline(request) == SubmissionBaseline()
    string_state_callback = CallbackSubmissionAdapter(
        submit, baseline=lambda _request: SubmissionBaseline("absent", 0))
    assert string_state_callback.submission_baseline(
        request).question_state == QuestionBaselineState.ABSENT

    invalid_values = (
        {"question_state": "absent", "correct_flags": 0},
        SubmissionBaseline("invalid", 0),
        SubmissionBaseline(QuestionBaselineState.ABSENT, True),
        SubmissionBaseline(QuestionBaselineState.ABSENT, -1),
        SubmissionBaseline(QuestionBaselineState.ABSENT, "1"),
    )
    for value in invalid_values:
        adapter = CallbackSubmissionAdapter(
            submit, baseline=lambda _request, result=value: result)
        assert adapter.submission_baseline(request) == SubmissionBaseline()

    def fail(_request):
        raise RuntimeError("baseline failed")

    adapter = CallbackSubmissionAdapter(submit, baseline=fail)
    assert adapter.submission_baseline(request) == SubmissionBaseline()


def test_coordinator_persists_unknown_for_invalid_baseline_fields(tmp_path):
    board = _make_board(tmp_path / "invalid-baseline-coordinator.sqlite3")
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.UNKNOWN)])
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.ABSENT, True)
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate())

    saved = board.flag_submission(result.submission_id)
    assert saved["baseline_question_state"] == "unknown"
    assert result.status == VERIFY_UNKNOWN
    board.close()


@pytest.mark.parametrize(
    "script,timeout_seconds,output_limit_bytes",
    [
        ("import json;print(json.dumps({'protocol_version':1,"
         "'question_state':'absent'}))", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':True,"
         "'question_state':'absent','correct_flags':0}))", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':2,"
         "'question_state':'absent','correct_flags':0}))", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':1.0,"
         "'question_state':'absent','correct_flags':0}))", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':1,"
         "'question_state':[],'correct_flags':0}))", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':1,"
         "'question_state':'absent','correct_flags':True}))", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':1,"
         "'question_state':'absent','correct_flags':-1}))", 1.0, 65536),
        ("print('not-json')", 1.0, 65536),
        ("import json;print(json.dumps({'protocol_version':1,"
         "'question_state':'absent','correct_flags':0}));raise SystemExit(7)",
         1.0, 65536),
        ("import time;time.sleep(2)", 0.1, 65536),
        ("print('x'*1024)", 1.0, 128),
    ])
def test_external_command_malformed_baseline_failures_return_unknown(
        tmp_path, script, timeout_seconds, output_limit_bytes):
    adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "-c", script], env={},
        timeout_seconds=timeout_seconds,
        output_limit_bytes=output_limit_bytes)
    request = SubmissionRequest("C1", "q1", "flag{candidate}", "b" * 64)

    baseline = adapter.submission_baseline(request)

    assert baseline == SubmissionBaseline()


def test_external_command_baseline_start_failure_returns_unknown():
    adapter = ExternalCommandSubmissionAdapter(
        ["missing-ctf-baseline-command"], env={})
    request = SubmissionRequest("C1", "q1", "flag{candidate}", "c" * 64)

    assert adapter.submission_baseline(request) == SubmissionBaseline()


def test_external_command_uses_stdin_argv_no_shell_and_safe_receipt(tmp_path):
    board = _make_board(tmp_path / "external.sqlite3")
    sentinel = "TEST_SECRET_DO_NOT_STORE"
    script = (
        "import json,os,sys; p=json.load(sys.stdin); "
        "print(json.dumps({'protocol_version':1,'status':'accepted',"
        "'receipt':{'status':'correct','accepted':True,'message':os.environ['TEST_SECRET']}}))")
    adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "-c", script], env={**os.environ, "TEST_SECRET": sentinel})
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate("flag{safe;touch}"))

    assert result.status == VERIFY_CORRECT
    assert sentinel not in " ".join(adapter.argv)
    assert sentinel not in json.dumps(board.events())
    assert sentinel not in json.dumps(board.flag_submission_attempts(result.submission_id))
    assert result.receipt.get("status") == "correct"
    board.close()


@pytest.mark.parametrize(
    "adapter,expected_status,expected_category",
    [
        (lambda: ExternalCommandSubmissionAdapter(
            ["missing-ctf-submit-command"], env={}),
         SubmissionStatus.RETRYABLE, "command_start_failed"),
        (lambda: ExternalCommandSubmissionAdapter(
            [sys.executable, "-c", "print('not-json')"], env={}),
         SubmissionStatus.UNKNOWN, "invalid_adapter_output"),
        (lambda: ExternalCommandSubmissionAdapter(
            [sys.executable, "-c", "import time; time.sleep(3)"],
            env={}, timeout_seconds=0.1),
         SubmissionStatus.UNKNOWN, "command_timeout"),
    ],
)
def test_external_command_start_failure_invalid_output_and_timeout_are_safe(
        tmp_path, adapter, expected_status, expected_category):
    board = _make_board(tmp_path / f"external-{expected_category}.sqlite3")
    verifier = _verifier(board, adapter())

    result = verifier.submit("C1", _candidate())

    assert result.status in {VERIFY_RETRYABLE, VERIFY_UNKNOWN}
    assert result.error_category == expected_category
    assert board.flag_attempt_status("C1", "q1", "flag{candidate}") in {
        "retryable", "unknown"}
    assert board.rejected_flag_count("C1", "q1") == 0
    if expected_category == "command_start_failed":
        assert board.flag_submission(result.submission_id)["attempt_count"] == 0
    board.close()


def test_external_command_large_stdout_becomes_unknown(tmp_path):
    board = _make_board(tmp_path / "large-output.sqlite3")
    adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "-c", "print('x' * 1000)"], env={},
        output_limit_bytes=256)
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate())

    assert result.status == VERIFY_UNKNOWN
    assert result.error_category == "output_too_large"
    assert len(board.flag_submission_attempts(result.submission_id)) == 1
    board.close()


def test_local_mode_records_candidate_without_fabricating_acceptance(tmp_path):
    board = _make_board(tmp_path / "local-only.sqlite3")
    verifier = FlagVerifier(board, object())

    result = verifier.submit("C1", _candidate())

    assert result.status == VERIFY_UNCONFIRMED and not result.accepted
    assert board.get_challenge("C1").correct_flags == 0
    assert board.flag_attempt_status("C1", "q1", "flag{candidate}") == "recorded"
    assert board.flag_submission_attempts(result.submission_id) == []
    board.close()


def test_old_database_migrates_submission_tables_without_losing_attempts(tmp_path):
    path = tmp_path / "old.sqlite3"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE challenges (code TEXT PRIMARY KEY, difficulty TEXT NOT NULL, "
                "points INTEGER NOT NULL, flag_count INTEGER NOT NULL, correct_flags INTEGER NOT NULL, "
                "status TEXT NOT NULL, container_status TEXT NOT NULL, container_addr_json TEXT, "
                "assigned_worker TEXT, lease_id TEXT, updated_at REAL NOT NULL, description TEXT NOT NULL DEFAULT '')")
    raw.execute("CREATE TABLE intents (intent_id TEXT PRIMARY KEY, challenge_code TEXT NOT NULL, "
                "worker_id TEXT NOT NULL, hypothesis TEXT NOT NULL, technique TEXT NOT NULL, "
                "signature TEXT NOT NULL, status TEXT NOT NULL, started_at REAL NOT NULL, "
                "last_progress_at REAL NOT NULL, evidence_refs_json TEXT NOT NULL)")
    raw.execute("CREATE TABLE facts (fact_id TEXT PRIMARY KEY, challenge_code TEXT NOT NULL, "
                "kind TEXT NOT NULL, statement TEXT NOT NULL, evidence_ref TEXT NOT NULL, "
                "source_worker TEXT NOT NULL, confidence REAL NOT NULL, created_at REAL NOT NULL)")
    raw.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
                "payload_json TEXT NOT NULL, created_at REAL NOT NULL)")
    raw.execute("CREATE TABLE flag_attempts (challenge_code TEXT NOT NULL, question_id TEXT NOT NULL, "
                "value TEXT NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL, "
                "PRIMARY KEY(challenge_code, question_id, value))")
    raw.execute("INSERT INTO flag_attempts VALUES('C1','q1','flag{old}','wrong',1)")
    raw.commit()
    raw.close()

    board = RouterBoard(path)

    assert board.flag_attempt_status("C1", "q1", "flag{old}") == "wrong"
    assert board._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name='flag_submissions'").fetchone()
    assert board._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name='flag_submission_attempts'").fetchone()
    board.close()


def test_no_transport_and_external_command_metadata_are_not_echoed_by_cli():
    from adapters.ctf.ctf_router.__main__ import _parse_submission_command

    with pytest.raises(ValueError, match="must not contain credentials"):
        _parse_submission_command('["curl", "--token", "TEST_SECRET"]')
    assert _parse_submission_command('["python", "adapter.py"]') == (
        "python", "adapter.py")


@pytest.mark.parametrize("argv", [
    ["curl", "--proxy-user", "alice:DUMMY_PROXY_PASSWORD"],
    ["curl", "--proxy-user=alice:DUMMY_PROXY_PASSWORD"],
    ["curl", "--oauth2-bearer", "DUMMY_BEARER_TOKEN"],
    ["curl", "--user", "alice:DUMMY_PASSWORD"],
    ["curl", "-u", "alice:DUMMY_PASSWORD"],
    ["curl", "-ualice:DUMMY_PASSWORD"],
    ["curl", "-Ualice:DUMMY_PROXY_PASSWORD"],
    ["curl", "--header", "Authorization: Bearer DUMMY_HEADER_TOKEN"],
    ["curl", "-H", "@headers.txt"],
    ["curl", "-H@headers.txt"],
    ["curl", "--header", "@headers.txt"],
    ["curl", "--header=@headers.txt"],
    ["curl", "--proxy-header=@headers.txt"],
    ["curl", "--PROXY-USER", "alice:DUMMY_PASSWORD"],
    ["curl", "--%70roxy-user", "alice:DUMMY_PASSWORD"],
    ["curl", "--oauth2%2Dbearer", "DUMMY_BEARER_TOKEN"],
    ["curl", "-%75alice%3ADUMMY_PASSWORD"],
    ["curl", "--netrc"],
    ["curl", "--netrc-optional"],
    ["curl", "--netrc-file=netrc.txt"],
    ["curl", "--config", "curl.conf"],
    ["curl", "-K", "curl.conf"],
    ["curl", "-Kcurl.conf"],
    ["curl", "-n"],
    ["curl", "//alice:DUMMY_PASSWORD@host/path"],
    ["curl", "https://alice@host/path"],
    ["curl", "HTTPS://alice%3ADUMMY_PASSWORD@host/path"],
    ["curl", "https%3A%2F%2Falice%253ADUMMY%2540host/path"],
    ["curl", "%2F%2Falice%3ADUMMY_PASSWORD%40host/path"],
    ["curl", "https://["],
    ["curl", "https:///host/path"],
    ["curl", "https://host:bad/path"],
    ["curl", "https:/host/path"],
])
def test_外部提交命令拒绝凭据选项编码混淆及异常URI(argv):
    from adapters.ctf.ctf_router.__main__ import _parse_submission_command
    from adapters.ctf.ctf_router import __main__ as router_main

    assert router_main.validate_submission_command_argv is (
        validate_submission_command_argv)
    with pytest.raises(ValueError):
        validate_submission_command_argv(argv)
    with pytest.raises(ValueError):
        _parse_submission_command(json.dumps(argv))
    with pytest.raises(ValueError):
        ExternalCommandSubmissionAdapter(argv, env={})


def test_外部提交命令仍接受普通URL与分离参数():
    from adapters.ctf.ctf_router.__main__ import _parse_submission_command

    argv = ["curl", "--connect-timeout", "10", "--header",
            "Content-Type: application/json", "https://host/path?q=ok"]
    validate_submission_command_argv(argv)
    assert _parse_submission_command(json.dumps(argv)) == tuple(argv)
    adapter = ExternalCommandSubmissionAdapter(argv, env={})
    assert adapter.argv == tuple(argv)


@pytest.mark.parametrize("option", [
    "--connect-timeout=10", "--output=/tmp/x", "--foo=bar",
])
def test_外部提交命令允许普通长选项等号形式(option):
    validate_submission_command_argv(["curl", option])


def test_URL校验遇到urlsplit异常时拒绝命令(monkeypatch):
    from adapters.ctf.ctf_router import submission as submission_module

    def broken_split(_value):
        raise ValueError("synthetic URI parser failure")

    monkeypatch.setattr(submission_module, "urlsplit", broken_split)
    with pytest.raises(ValueError, match="malformed URI"):
        validate_submission_command_argv(["curl", "https://host/path"])


def test_external_command_constructor_rejects_url_userinfo():
    with pytest.raises(ValueError, match="URL userinfo"):
        ExternalCommandSubmissionAdapter(
            [sys.executable, "adapter.py", "https://user:pass@host/submit"],
            env={})

    adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "adapter.py", "https://host/submit", "config.json"],
        env={})
    assert adapter.argv[-2:] == ("https://host/submit", "config.json")


def test_pre_submit_qid_baseline_prevents_duplicate_send(tmp_path):
    board = _make_board(tmp_path / "baseline-present.sqlite3")
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.PRESENT, 1)
    verifier = _verifier(board, adapter)

    result = verifier.submit("C1", _candidate())
    saved = board.flag_submission(result.submission_id)

    assert result.status == "unattributed"
    assert adapter.submissions == []
    assert saved["status"] == "unattributed"
    assert saved["baseline_question_state"] == "present"
    assert saved["attempt_count"] == 0
    assert board.flag_submission_attempts(result.submission_id)[0][
        "baseline_question_state"] == "present"
    board.close()


def test_multiflag_aggregate_growth_does_not_attribute_a_question(tmp_path):
    board = _make_board(tmp_path / "multiflag-aggregate.sqlite3", flag_count=3)
    clock = FakeClock()

    class SubmitOnlyAdapter:
        def submission_baseline(self, _request):
            return SubmissionBaseline(QuestionBaselineState.ABSENT, 0)

        def submit(self, _request):
            return SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")

    class Listing:
        code = "C1"
        correct_flags = 1
        flag_count = 3

    class Platform:
        def list_challenges(self):
            return [Listing()]

    coordinator = SubmissionCoordinator(
        board, SubmitOnlyAdapter(), platform=Platform(), clock=clock,
        unknown_reconcile_seconds=0)
    first = coordinator.submit_candidate("C1", "q1", "flag{candidate}")
    recovered = coordinator.recover()

    assert first.status == "unknown"
    assert recovered[0].status == "unknown"
    assert recovered[0].error_category == "question_unattributed"
    assert recovered[0].receipt["accepted"] is False
    assert board.flag_submission(first.submission_id)["status"] == "unknown"
    board.close()


@pytest.mark.parametrize(
    "flag_count,baseline_state,baseline_flags,current_flags,expected",
    [(1, "absent", 0, 1, ReconciliationStatus.ACCEPTED),
     (1, "unknown", 0, 1, ReconciliationStatus.UNKNOWN),
     (3, "absent", 0, 1, ReconciliationStatus.UNKNOWN),
     (1, "absent", 1, 1, ReconciliationStatus.UNKNOWN)])
def test_通用列表回退只接受单Flag明确缺失后的计数增长(
        tmp_path, flag_count, baseline_state, baseline_flags, current_flags,
        expected):
    board = _make_board(tmp_path / f"fallback-{flag_count}-{baseline_state}-"
                        f"{baseline_flags}.sqlite3", flag_count=flag_count)
    clock = FakeClock()

    class SubmitOnlyAdapter:
        def submission_baseline(self, _request):
            return SubmissionBaseline(
                QuestionBaselineState(baseline_state), baseline_flags)

        def submit(self, _request):
            return SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")

    class Listing:
        def __init__(self):
            self.code = "C1"
            self.correct_flags = current_flags
            self.flag_count = flag_count

    class Platform:
        def list_challenges(self):
            return [Listing()]

    adapter = SubmitOnlyAdapter()
    coordinator = SubmissionCoordinator(
        board, adapter, platform=Platform(), clock=clock,
        unknown_reconcile_seconds=0)
    first = coordinator.submit_candidate("C1", "q1", "flag{fallback}")
    recovered = coordinator.recover()[0]

    assert first.status == "unknown"
    assert recovered.status == expected.value
    if expected == ReconciliationStatus.ACCEPTED:
        assert recovered.receipt["accepted"] is True
        assert recovered.solved is True
        assert board.get_challenge("C1").correct_flags == 1
    else:
        assert recovered.error_category == "question_unattributed"
        assert recovered.receipt["accepted"] is False
        assert board.get_challenge("C1").correct_flags == 0
        assert board.get_challenge("C1").status == "open"
    board.close()


@pytest.mark.parametrize(
    "persisted_baseline,result_status,result_question_state",
    [("present", ReconciliationStatus.ACCEPTED,
      QuestionBaselineState.PRESENT),
     ("unknown", ReconciliationStatus.ACCEPTED,
      QuestionBaselineState.PRESENT),
     ("malformed", ReconciliationStatus.ACCEPTED,
      QuestionBaselineState.PRESENT),
     ("absent", ReconciliationStatus.UNKNOWN,
      QuestionBaselineState.PRESENT),
     ("absent", ReconciliationStatus.ACCEPTED,
      QuestionBaselineState.UNKNOWN)])
def test_协调器仅接受持久缺失基线与明确题目归因(
        tmp_path, persisted_baseline, result_status, result_question_state):
    board = _make_board(
        tmp_path / f"coordinator-{persisted_baseline}-"
        f"{result_status.value}-{result_question_state.value}.sqlite3",
        flag_count=3)
    clock = FakeClock()
    accepted_receipt = {
        "status": "accepted", "accepted": True,
        "correct_flags": 3, "flag_count": 3}
    adapter = ScriptedAdapter(
        [SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")],
        [ReconciliationResult(
            result_status,
            receipt=accepted_receipt,
            question_state=result_question_state)])
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.ABSENT, 0)
    coordinator = SubmissionCoordinator(
        board, adapter, clock=clock, unknown_reconcile_seconds=0)

    first = coordinator.submit_candidate("C1", "q1", "flag{attribution}")
    with board._write() as db:
        db.execute(
            "UPDATE flag_submissions SET baseline_question_state=? "
            "WHERE submission_id=?", (persisted_baseline, first.submission_id))
    recovered = coordinator.recover()[0]
    saved = board.flag_submission(first.submission_id)
    challenge = board.get_challenge("C1")

    assert recovered.status == "unknown"
    assert recovered.error_category == "question_unattributed"
    assert recovered.receipt["accepted"] is False
    assert saved["status"] == "unknown"
    assert saved["error_category"] == "question_unattributed"
    assert challenge.correct_flags == 0
    assert challenge.status == "open"
    assert recovered.solved is False
    board.close()


def test_submission_claims_are_unique_per_question(tmp_path):
    board = _make_board(tmp_path / "question-claims.sqlite3", flag_count=3)
    clock = FakeClock()
    first = board.create_flag_submission("C1", "q1", "flag{one}", "a" * 64,
                                         now=clock())
    first_claim = board.claim_flag_submission(
        first["submission_id"], "router-a", now=clock(), lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    board.finish_flag_submission(
        first["submission_id"], first_claim["claim_token"],
        first_claim["attempt_id"], status="unknown", result_status="unknown",
        next_retry_at=clock(), now=clock())
    second = board.create_flag_submission("C1", "q2", "flag{two}", "b" * 64,
                                          now=clock())
    other_qid = board.claim_flag_submission(
        second["submission_id"], "router-b", now=clock(), lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    third = board.create_flag_submission("C1", "q1", "flag{three}", "c" * 64,
                                         now=clock())
    same_qid = board.claim_flag_submission(
        third["submission_id"], "router-c", now=clock(), lease_seconds=30,
        max_attempts=4, unknown_wait=0)

    assert other_qid["claimed"] and other_qid["action"] == "submit"
    assert not same_qid["claimed"] and same_qid["reason"] == "challenge_uncertain"
    board.close()


def test_concurrent_qid_receipts_keep_correct_flag_count_monotonic(tmp_path):
    board = _make_board(tmp_path / "parallel-qid-facts.sqlite3", flag_count=3)
    first = board.create_flag_submission("C1", "q1", "flag{one}", "4" * 64)
    second = board.create_flag_submission("C1", "q2", "flag{two}", "5" * 64)
    first_claim = board.claim_flag_submission(
        first["submission_id"], "router-a", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    second_claim = board.claim_flag_submission(
        second["submission_id"], "router-b", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)

    board.finish_flag_submission(
        first["submission_id"], first_claim["claim_token"],
        first_claim["attempt_id"], status="accepted", result_status="correct",
        now=101)
    board.finish_flag_submission(
        second["submission_id"], second_claim["claim_token"],
        second_claim["attempt_id"], status="accepted", result_status="correct",
        now=102)

    assert second_claim["claimed"]
    assert board.get_challenge("C1").correct_flags == 2
    board.close()


def test_challenge_uncertain_claim_maps_to_retryable_verification(tmp_path):
    board = _make_board(tmp_path / "challenge-uncertain-map.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter([
        SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")])
    verifier = _verifier(board, adapter, clock)

    first = verifier.submit("C1", _candidate("flag{first}"))
    blocked = verifier.submit("C1", _candidate("flag{second}"))

    assert first.status == VERIFY_UNKNOWN
    assert blocked.status == VERIFY_RETRYABLE
    assert blocked.error_category == "challenge_uncertain"
    assert len(adapter.submissions) == 1
    board.close()


def test_old_challenge_wide_index_migrates_to_question_index(tmp_path):
    path = tmp_path / "old-submit-index.sqlite3"
    board = _make_board(path, flag_count=3)
    first = board.create_flag_submission("C1", "q1", "flag{one}", "d" * 64)
    claim = board.claim_flag_submission(
        first["submission_id"], "router-old", now=100, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    assert claim["claimed"]
    board.close()

    raw = sqlite3.connect(path)
    raw.execute(
        "CREATE UNIQUE INDEX one_uncertain_flag_submission_per_challenge "
        "ON flag_submissions(challenge_code) "
        "WHERE status IN ('in_flight','unknown')")
    raw.commit()
    raw.close()

    migrated = RouterBoard(path)
    second = migrated.create_flag_submission(
        "C1", "q2", "flag{two}", "e" * 64)
    second_claim = migrated.claim_flag_submission(
        second["submission_id"], "router-new", now=101, lease_seconds=30,
        max_attempts=4, unknown_wait=0)
    indexes = migrated._db.execute(
        "PRAGMA index_list(flag_submissions)").fetchall()

    assert second_claim["claimed"]
    assert not any(row["name"] ==
                   "one_uncertain_flag_submission_per_challenge" for row in indexes)
    assert any(row["name"] ==
               "one_uncertain_flag_submission_per_question" and row["unique"]
               for row in indexes)
    migrated.close()


def test_expired_reconcile_claim_is_reaped_and_attempt_number_stays_monotonic(
        tmp_path):
    board = _make_board(tmp_path / "expired-reconcile.sqlite3")
    clock = FakeClock()
    row = board.create_flag_submission(
        "C1", "q1", "flag{candidate}", "f" * 64, now=clock())
    submit_claim = board.claim_flag_submission(
        row["submission_id"], "router-a", now=clock(), lease_seconds=5,
        max_attempts=4, unknown_wait=0)
    board.finish_flag_submission(
        row["submission_id"], submit_claim["claim_token"],
        submit_claim["attempt_id"], status="unknown", result_status="unknown",
        next_retry_at=clock(), now=clock())
    clock.advance(1)
    reconcile_claim = board.claim_flag_submission(
        row["submission_id"], "router-b", now=clock(), lease_seconds=5,
        max_attempts=4, unknown_wait=0)
    clock.advance(6)
    recovered_claim = board.claim_flag_submission(
        row["submission_id"], "router-c", now=clock(), lease_seconds=5,
        max_attempts=4, unknown_wait=0)
    attempts = board.flag_submission_attempts(row["submission_id"])

    assert reconcile_claim["action"] == recovered_claim["action"] == "reconcile"
    assert [item["attempt_number"] for item in attempts] == [1, 2, 3]
    assert [item["status"] for item in attempts] == [
        "unknown", "unknown", "in_flight"]
    assert attempts[1]["error_category"] == "interrupted"
    board.close()


def test_recover_skips_storage_failure_without_rewriting_it_as_retryable(
        tmp_path):
    board = _make_board(tmp_path / "recover-storage-failure.sqlite3")
    first = board.create_flag_submission("C1", "q1", "flag{one}", "1" * 64)
    second = board.create_flag_submission("C1", "q2", "flag{two}", "2" * 64)
    original_claim = board.claim_flag_submission

    def fail_first(submission_id, *args, **kwargs):
        if submission_id == first["submission_id"]:
            raise BoardError("injected board storage failure")
        return original_claim(submission_id, *args, **kwargs)

    board.claim_flag_submission = fail_first
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    verifier = _verifier(board, adapter)

    results = verifier.recover()

    assert len(results) == 1 and results[0].question_id == "q2"
    assert board.flag_submission(first["submission_id"])["status"] == "ready"
    assert board.flag_submission_attempts(first["submission_id"]) == []
    assert board.flag_submission(second["submission_id"])["status"] == "accepted"
    assert len(adapter.submissions) == 1
    board.close()


def test_pre_send_failure_does_not_consume_send_budget_and_attempts_stay_monotonic(
        tmp_path):
    board = _make_board(tmp_path / "pre-send-budget.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    verifier = _verifier(board, adapter, clock, max_attempts=1)

    deferred = verifier.submit(
        "C1", _candidate(), before_submit=lambda _request: (False, None))
    saved = board.flag_submission(deferred.submission_id)
    clock.advance(5)
    retried = verifier.recover(before_submit=lambda _request: (True, None))[0]
    attempts = board.flag_submission_attempts(deferred.submission_id)

    assert deferred.status == VERIFY_RETRYABLE
    assert saved["attempt_count"] == 0
    assert retried.status == VERIFY_CORRECT
    assert [item["attempt_number"] for item in attempts] == [1, 2]
    assert attempts[0]["error_category"] == "submission_instance_unavailable"
    assert board.flag_submission(deferred.submission_id)["attempt_count"] == 1
    assert len(adapter.submissions) == 1
    board.close()


def test_authoritative_qid_absence_waits_for_grace_and_minimum_checks(tmp_path):
    board = _make_board(tmp_path / "qid-absence-grace.sqlite3")
    clock = FakeClock()
    adapter = ScriptedAdapter(
        [SubmissionResult(SubmissionStatus.UNKNOWN, "timeout")],
        [ReconciliationResult(
            ReconciliationStatus.UNKNOWN,
            question_state=QuestionBaselineState.ABSENT),
         ReconciliationResult(
            ReconciliationStatus.UNKNOWN,
            question_state=QuestionBaselineState.ABSENT)])
    adapter.submission_baseline = lambda _request: SubmissionBaseline(
        QuestionBaselineState.ABSENT, 0)
    coordinator = SubmissionCoordinator(
        board, adapter, clock=clock, unknown_reconcile_seconds=10,
        authoritative_qid_grace_seconds=10,
        minimum_qid_reconcile_checks=2, max_attempts=2)

    first = coordinator.submit_candidate("C1", "q1", "flag{candidate}")
    clock.advance(10)
    first_check = coordinator.recover()[0]
    saved_first = board.flag_submission(first.submission_id)
    clock.advance(10)
    second_check = coordinator.recover()[0]
    saved_second = board.flag_submission(first.submission_id)

    assert first.status == "unknown" and first_check.status == "unknown"
    assert saved_first["reconcile_checks"] == 1
    assert saved_first["status"] == "unknown"
    assert second_check.status == "retryable"
    assert saved_second["reconcile_checks"] == 2
    assert saved_second["error_category"] == "confirmed_not_accepted"
    assert saved_second["status"] == "retryable"
    assert len(adapter.submissions) == 1
    board.close()


def test_terminal_challenge_verifier_and_claim_gate_without_transport(tmp_path):
    board = _make_board(tmp_path / "terminal-challenge.sqlite3")
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    verifier = _verifier(board, adapter)
    row = board.create_flag_submission(
        "C1", "q1", "flag{queued}", "9" * 64)
    board.set_challenge_status("C1", "solved", reason="test")

    result = verifier.submit("C1", _candidate())
    pending = verifier.recover()

    assert result.status == VERIFY_INVALID
    assert pending == [] and adapter.submissions == []
    assert board.flag_submission_for_fingerprint(
        result.request_fingerprint) is None
    with pytest.raises(BoardError):
        board.claim_flag_submission(
            row["submission_id"], "router", now=100, lease_seconds=5,
            max_attempts=4, unknown_wait=0)
    board.close()


def test_terminal_challenge_does_not_block_another_challenge_in_recovery(tmp_path):
    board = _make_board(tmp_path / "terminal-continues.sqlite3")
    board.upsert_challenges([Challenge(
        code="C2", flag_count=1, correct_flags=0,
        container_status="available", status="open")])
    board.add_fact(Fact(
        fact_id="evidence:C2", challenge_code="C2", kind="observation",
        statement="answer appears in worker evidence", evidence_ref="evidence.txt",
        source_worker="worker-1"))
    terminal = board.create_flag_submission(
        "C1", "q1", "flag{terminal}", "a" * 64)
    normal = board.create_flag_submission(
        "C2", "q2", "flag{normal}", "b" * 64)
    adapter = ScriptedAdapter([SubmissionResult(SubmissionStatus.ACCEPTED)])
    verifier = _verifier(board, adapter)
    claim = board.claim_flag_submission

    def claim_then_solve(submission_id, *args, **kwargs):
        result = claim(submission_id, *args, **kwargs)
        if submission_id == terminal["submission_id"] and result.get("claimed"):
            board.set_challenge_status("C1", "solved", reason="test_race")
        return result

    board.claim_flag_submission = claim_then_solve

    results = verifier.recover()

    assert [result.submission_id for result in results] == [
        terminal["submission_id"], normal["submission_id"]]
    assert [result.status for result in results] == [
        "unattributed", VERIFY_CORRECT]
    assert [request.challenge_code for request in adapter.submissions] == ["C2"]
    assert board.flag_submission(terminal["submission_id"])["status"] == "unattributed"
    assert board.flag_submission(terminal["submission_id"])["attempt_count"] == 0
    board.close()


def test_external_command_rejects_split_and_encoded_credential_arguments():
    for argv in (["python", "--token", "TEST_SECRET"],
                 ["python", "--api-key=TEST_SECRET"],
                 ["python", "https://user%40host:pass@host/submit"],
                 ["python", "https://"]):
        with pytest.raises(ValueError):
            ExternalCommandSubmissionAdapter(argv, env={})


def test_external_command_timeout_covers_blocked_stdin_and_active_stdout():
    stdin_adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "-c", "import time; time.sleep(3)"],
        env={}, timeout_seconds=0.1)
    large_request = SubmissionRequest(
        "C1", "q1", "x" * 2_000_000, "f" * 64)

    started = time.monotonic()
    blocked_stdin = stdin_adapter.submit(large_request)
    stdin_elapsed = time.monotonic() - started

    stdout_adapter = ExternalCommandSubmissionAdapter(
        [sys.executable, "-c",
         "import sys,time; print('started',flush=True); time.sleep(3)"],
        env={}, timeout_seconds=0.1)
    started = time.monotonic()
    active_stdout = stdout_adapter.submit(
        SubmissionRequest("C1", "q1", "flag{small}", "e" * 64))
    stdout_elapsed = time.monotonic() - started

    assert blocked_stdin.status == SubmissionStatus.UNKNOWN
    assert blocked_stdin.error_category == "command_timeout"
    assert active_stdout.status == SubmissionStatus.UNKNOWN
    assert active_stdout.error_category == "command_timeout"
    assert stdin_elapsed < 3.0 and stdout_elapsed < 3.0
