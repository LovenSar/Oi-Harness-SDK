from __future__ import annotations

from dataclasses import replace

import pytest

from adapters.ctf.ctf_router import (
    Challenge, DuplicateIntentError, Fact, HandoffViolation, Intent,
    LeaseConflictError, LeaseLimitError, RouterBoard, Scheduler,
    StagnationSignals, WorkerReport, build_dossier, evaluate,
    signature_allowed, validate_new_intent,
)


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def make_challenge(code: str, difficulty: str = "easy", points: int = 100,
                   **kwargs) -> Challenge:
    return Challenge(code=code, difficulty=difficulty, points=points, **kwargs)


def make_intent(intent_id: str, *, code: str = "C1", worker: str = "w1",
                signature: str = "sig-sqli",
                hypothesis: str = "boolean sqli on login",
                technique: str = "sqlmap") -> Intent:
    return Intent(
        intent_id=intent_id, challenge_code=code, worker_id=worker,
        hypothesis=hypothesis, technique=technique, signature=signature)


# ---------------------------------------------------------------------------
# board constraints
# ---------------------------------------------------------------------------
def test_budget_scale_multiplies_budgets_and_rejects_zero(board):
    board.upsert_challenges([
        make_challenge("E", "easy"), make_challenge("H", "hard")])
    standard = Scheduler(board, lease_limit=1, worker_slots=3)
    assert standard.budget_for("E") == 300
    assert standard.budget_for("H") == 900
    long_session = Scheduler(board, lease_limit=1, worker_slots=3,
                             budget_scale=6)
    assert long_session.budget_for("E") == 1800
    assert long_session.budget_for("H") == 5400
    with pytest.raises(ValueError):
        Scheduler(board, lease_limit=1, worker_slots=3, budget_scale=0)


def test_three_active_leases_are_the_global_limit(board):
    board.upsert_challenges([make_challenge(f"C{i}") for i in range(4)])
    leases = [board.acquire_lease(f"C{i}", f"w{i}") for i in range(3)]
    assert {lease.challenge_code for lease in board.active_leases()} == {
        "C0", "C1", "C2"}
    with pytest.raises(LeaseLimitError):
        board.acquire_lease("C3", "w3")
    assert board.release_lease(leases[0].lease_id) is True
    replacement = board.acquire_lease("C3", "w3")
    assert replacement.challenge_code == "C3"
    assert len(board.active_leases()) == 3


def test_one_active_lease_per_challenge_and_idempotent_reacquire(board):
    board.upsert_challenges([make_challenge("C1")])
    lease = board.acquire_lease("C1", "w1")
    assert board.acquire_lease("C1", "w1").lease_id == lease.lease_id
    with pytest.raises(LeaseConflictError):
        board.acquire_lease("C1", "w2")
    assert board.get_challenge("C1").assigned_worker == "w1"
    assert board.get_challenge("C1").status == "leased"
    assert board.release_lease(lease.lease_id, reason="handoff") is True
    assert board.release_lease(lease.lease_id) is False
    assert board.get_challenge("C1").status == "open"
    assert board.acquire_lease("C1", "w2").worker_id == "w2"


def test_active_intent_signature_is_unique_and_fork_records_reason(board):
    board.upsert_challenges([make_challenge("C1")])
    first = board.create_intent(make_intent("i1"))
    assert first.status == "active"
    assert board.create_intent(make_intent("i1")).intent_id == "i1"
    with pytest.raises(DuplicateIntentError):
        board.create_intent(make_intent("i2", worker="w2"))
    with pytest.raises(DuplicateIntentError):
        board.create_intent(make_intent("i2b", worker="w2"), fork=True,
                            fork_reason="")
    forked = board.create_intent(
        make_intent("i3", worker="w2"), fork=True,
        fork_reason="split the payload delivery")
    assert forked.intent_id == "i3"
    assert [intent.intent_id for intent in board.active_intents("C1")] == ["i3"]
    superseded = board.intents("C1", status="superseded")
    assert [intent.intent_id for intent in superseded] == ["i1"]
    assert any(event["kind"] == "intent_superseded" for event in board.events())
    assert not any(event["kind"] == "intent_created" and
                   event["payload"].get("fork") for event in board.events()
                   if event["payload"].get("intent_id") != "i3")


def test_events_audit_writes_and_identical_upsert_is_a_noop(board):
    challenge = make_challenge("C1", "medium", 250)
    assert board.upsert_challenges([challenge]) == 1
    assert board.upsert_challenges([challenge]) == 0
    lease = board.acquire_lease("C1", "w1")
    board.create_intent(make_intent("i1"))
    board.add_fact(Fact("f1", "C1", "confirmed", "login exists", "ev-1"))
    board.set_budget("C1", max_seconds=600)
    board.record_usage("C1", seconds=30, tool_calls=2, input_tokens=90,
                       usage_id="u1")
    board.release_lease(lease.lease_id, reason="test")

    events = board.events()
    kinds = [event["kind"] for event in events]
    for expected in ("challenge_upserted", "lease_acquired", "intent_created",
                     "fact_added", "budget_set", "budget_usage",
                     "lease_released"):
        assert expected in kinds
    assert [event["seq"] for event in events] == sorted(
        event["seq"] for event in events)
    assert all(isinstance(event["payload"], dict) for event in events)
    before = len(events)
    board.upsert_challenges([challenge])
    assert len(board.events()) == before


def test_usage_recording_is_idempotent_with_usage_id(board):
    board.upsert_challenges([make_challenge("C1")])
    first = board.record_usage("C1", seconds=10, tool_calls=1,
                               input_tokens=100, usage_id="call-1")
    second = board.record_usage("C1", seconds=10, tool_calls=1,
                                input_tokens=100, usage_id="call-1")
    assert first.used_seconds == second.used_seconds == 10.0
    assert second.used_tool_calls == 1
    assert second.used_input_tokens == 100
    usage_events = [event for event in board.events(kind="budget_usage")]
    assert len(usage_events) == 1


def test_terminal_challenge_status_releases_its_lease(board):
    board.upsert_challenges([make_challenge("C1"), make_challenge("C2")])
    board.acquire_lease("C1", "w1")
    board.create_intent(make_intent("i1"))
    solved = board.set_challenge_status("C1", "solved", reason="platform receipt")
    assert solved.status == "solved"
    assert solved.lease_id is None and solved.assigned_worker is None
    assert board.active_leases() == []
    statuses = [event for event in board.events()
                if event["kind"] == "challenge_status"]
    assert statuses[-1]["payload"]["reason"] == "platform receipt"
    assert board.set_challenge_status("C1", "solved").status == "solved"
    assert len([event for event in board.events()
                if event["kind"] == "challenge_status"]) == 1
    with pytest.raises(ValueError):
        board.set_challenge_status("C1", "mystery")


def test_board_state_survives_restart(tmp_path):
    path = tmp_path / "router.sqlite3"
    first = RouterBoard(path)
    first.upsert_challenges([make_challenge("C1")])
    lease = first.acquire_lease("C1", "w1")
    first.create_intent(make_intent("i1"))
    first.add_fact(Fact("f1", "C1", "confirmed", "port 80 open", "ev-1"))
    first.set_budget("C1", max_seconds=300)
    first.record_usage("C1", seconds=25, usage_id="u1")
    event_count = len(first.events())
    wal_path = path.with_name(path.name + "-wal")
    assert wal_path.stat().st_size > 0
    first.close()
    assert not wal_path.exists() or wal_path.stat().st_size == 0

    second = RouterBoard(path)
    try:
        assert second._db.execute("PRAGMA journal_size_limit").fetchone()[0] == 0
        assert second._db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert second.get_challenge("C1").status == "leased"
        assert [item.lease_id for item in second.active_leases()] == [
            lease.lease_id]
        assert [item.intent_id for item in second.active_intents("C1")] == ["i1"]
        assert [item.fact_id for item in second.facts("C1")] == ["f1"]
        assert second.get_budget("C1").used_seconds == 25.0
        assert len(second.events()) == event_count
        assert second.acquire_lease("C1", "w1").lease_id == lease.lease_id
    finally:
        second.close()


# ---------------------------------------------------------------------------
# scheduler
# ---------------------------------------------------------------------------
def test_scheduler_priority_is_points_per_expected_second(board):
    board.upsert_challenges([
        make_challenge("easy", "easy", 100),
        make_challenge("medium", "medium", 300),
        make_challenge("hard", "hard", 900),
    ])
    scheduler = Scheduler(board)
    assert scheduler.budget_for("easy") == 300
    assert scheduler.budget_for("medium") == 600
    assert scheduler.budget_for("hard") == 900
    ordered = [challenge.code for challenge in
               scheduler.next_candidates(opening=False)]
    assert ordered == ["hard", "medium", "easy"]


def test_scheduler_prefers_easy_and_medium_during_opening(board):
    board.upsert_challenges([
        make_challenge("easy", "easy", 100),
        make_challenge("medium", "medium", 100),
        make_challenge("hard", "hard", 1000),
    ])
    scheduler = Scheduler(board)
    opening = [challenge.code for challenge in
               scheduler.next_candidates(opening=True)]
    assert opening == ["easy", "medium", "hard"]
    normal = [challenge.code for challenge in
              scheduler.next_candidates(opening=False)]
    assert normal == ["hard", "easy", "medium"]


def test_scheduler_opening_puts_single_flag_challenges_before_multiflag(board):
    board.upsert_challenges([
        make_challenge("single-easy", "easy", 100),
        make_challenge("single-medium", "medium", 100),
        make_challenge("single-hard", "hard", 1000),
        make_challenge("multi-easy", "easy", 1200, flag_count=4),
    ])
    scheduler = Scheduler(board)

    opening = [challenge.code for challenge in
               scheduler.next_candidates(opening=True)]

    assert opening == [
        "single-easy", "single-medium", "single-hard", "multi-easy"]


def test_scheduler_allows_only_one_active_multiflag_lease(board):
    board.upsert_challenges([
        make_challenge("multi-1", "easy", 1200, flag_count=4),
        make_challenge("multi-2", "medium", 1200, flag_count=4),
    ])
    scheduler = Scheduler(board)

    assert [challenge.code for challenge in scheduler.next_candidates()] == [
        "multi-1"]
    first = scheduler.assign("w1", "multi-1")

    assert first is not None and first.challenge_code == "multi-1"
    assert scheduler.next_candidates() == []
    assert [challenge.code for challenge in
            scheduler.next_candidates(include_multiflag=True)] == ["multi-2"]
    assert scheduler.assign("w2", "multi-2") is None

    lease = board.active_leases()[0]
    assert board.release_lease(lease.lease_id, reason="test") is True
    assert [challenge.code for challenge in scheduler.next_candidates(
        exclude={"multi-1"})] == ["multi-2"]
    second = scheduler.assign("w2", "multi-2")
    assert second is not None and second.challenge_code == "multi-2"


def test_scheduler_priority_fill_can_lease_three_multiflag_challenges(board):
    board.upsert_challenges([
        make_challenge("b-01", "medium", 1200, flag_count=4),
        make_challenge("b-02", "medium", 1800, flag_count=6),
        make_challenge("b-03", "medium", 1200, flag_count=4),
        make_challenge("easy-single", "easy", 200),
    ])
    scheduler = Scheduler(
        board, lease_limit=3, max_multiflag_leases=3,
        automatic_opening=False)

    ordered = [
        challenge.code for challenge in scheduler.next_candidates(limit=4)]
    assert ordered == ["b-02", "b-01", "b-03", "easy-single"]

    decisions = [scheduler.assign(f"w{i}") for i in range(3)]
    assert [decision.challenge_code for decision in decisions] == [
        "b-02", "b-01", "b-03"]
    assert sum(
        1 for lease in board.active_leases()
        if (board.get_challenge(lease.challenge_code).flag_count > 1)
    ) == 3
    assert scheduler.assign("w3") is None


def test_scheduler_assign_fills_only_the_three_leases(board):
    board.upsert_challenges([make_challenge(f"C{i}") for i in range(5)])
    scheduler = Scheduler(board)
    decisions = [scheduler.assign(f"w{i}") for i in range(3)]
    assert [decision.action for decision in decisions] == ["assign"] * 3
    assert {decision.challenge_code for decision in decisions} == {"C0", "C1", "C2"}
    assert scheduler.assign("w3") is None
    busy = scheduler.assign("w0")
    assert busy.action == "continue"
    assert busy.challenge_code in {"C0", "C1", "C2"}
    assert len(board.active_leases()) == 3


def test_scheduler_global_budget_keeps_closing_reserve(board):
    board.upsert_challenges([make_challenge("C1")])
    scheduler = Scheduler(board, global_seconds=1000, global_tool_calls=10,
                          global_input_tokens=1000)
    board.record_usage("C1", seconds=200, tool_calls=2, input_tokens=100)
    remaining = scheduler.global_remaining()
    assert remaining == {"seconds": 700, "tool_calls": 7,
                         "input_tokens": 800}
    assert scheduler.global_allows() is True


def test_scheduler_budget_extension_happens_once(board):
    board.upsert_challenges([make_challenge("C1")])
    scheduler = Scheduler(board)
    assert scheduler.can_extend("C1", 0.4)
    assert not scheduler.can_extend("C1", 0.0)
    extended = scheduler.extend_budget("C1", 0.4)
    assert extended.max_seconds == 450
    assert extended.extensions == 1
    assert not scheduler.can_extend("C1", 0.4)
    assert scheduler.extend_budget("C1", 0.4) is None


# ---------------------------------------------------------------------------
# stagnation
# ---------------------------------------------------------------------------
def test_time_without_progress_keeps_the_same_worker(board):
    signals = StagnationSignals(
        challenge_code="C1", worker_id="w1", difficulty="easy",
        seconds_since_progress=400.0, consecutive_no_progress_calls=4)
    decision = evaluate(signals)
    assert (decision.action, decision.challenge_code) == ("continue", "C1")
    assert decision.reason == "within_budget"


def test_stagnation_completion_and_verification_precede_handoff(board):
    stalled = StagnationSignals(
        challenge_code="C1", worker_id="w1", difficulty="easy",
        seconds_since_progress=400.0)
    assert evaluate(replace(stalled, solved=True)).action == "close"
    assert evaluate(replace(stalled, pending_flags=1)).action == "verify"
    duplicate = replace(stalled, seconds_since_progress=1.0,
                        consecutive_no_progress_calls=0,
                        duplicate_intent=True)
    assert evaluate(duplicate).action == "handoff"
    assert evaluate(replace(duplicate, already_handoff=True)).action == "park"


def test_worker_reported_stuck_does_not_decide_alone(board):
    signals = StagnationSignals(
        challenge_code="C1", worker_id="w1", difficulty="medium",
        seconds_since_progress=5.0, consecutive_no_progress_calls=1,
        worker_reported_stuck=True)
    decision = evaluate(signals)
    assert decision.action == "continue"
    assert decision.reason == "within_budget"


def test_positive_progress_near_threshold_extends_once(board):
    signals = StagnationSignals(
        challenge_code="C1", worker_id="w1", difficulty="easy",
        seconds_since_progress=260.0, progress_rate=0.5)
    decision = evaluate(signals)
    assert decision.action == "extend"
    assert decision.budget_seconds == 450
    assert evaluate(replace(signals, budget_extensions=1)).action == "continue"
    no_progress = replace(signals, progress_rate=0.0, score_delta=0.0)
    assert evaluate(no_progress).action == "continue"
    # Time alone no longer hands off; the run keeps the same worker.
    stalled = replace(signals, seconds_since_progress=301.0)
    assert evaluate(stalled).action == "extend"


def test_context_pressure_compresses_then_hands_off(board):
    signals = StagnationSignals(
        challenge_code="C1", worker_id="w1", difficulty="easy",
        seconds_since_progress=10.0, context_ratio=0.85)
    compressed = evaluate(signals)
    assert compressed.action == "continue"
    assert compressed.reason == "context_pressure_compress"
    handed_off = evaluate(replace(signals, compression_failed=True))
    assert handed_off.action == "handoff"


# ---------------------------------------------------------------------------
# handoff
# ---------------------------------------------------------------------------
def test_dossier_collects_evidence_and_blocks_repeated_hypothesis(board):
    board.upsert_challenges([
        make_challenge("C1", "medium", 250,
                       container_addr="nc 10.0.0.7 31337")])
    board.create_intent(make_intent("i1"))
    board.add_fact(Fact("f1", "C1", "confirmed", "login page exists", "ev-1",
                        "w1", 0.9))
    board.add_fact(Fact("f2", "C1", "ruled_out",
                        "sqlmap blocked by WAF", "ev-2", "w1", 0.8))
    board.add_fact(Fact("f3", "C1", "open_question",
                        "is the download endpoint injectable?", "ev-3"))
    board.set_budget("C1", max_seconds=600)
    board.record_usage("C1", seconds=120, usage_id="u1")
    report = WorkerReport(
        worker_id="w1", challenge_code="C1", intent_id="i1", status="stuck",
        facts=(Fact("f4", "C1", "confirmed", "PHP 8.1 is running", "ev-4",
                    "w1"),),
        commands=("sqlmap -u http://10.0.0.7/login --batch",),
        next_hypothesis="try LFI on the download endpoint")

    dossier = build_dossier(board, "C1", reports=[report])

    assert dossier.difficulty == "medium"
    assert dossier.points == 250
    assert dossier.container_addr == "nc 10.0.0.7 31337"
    assert {fact.fact_id for fact in dossier.confirmed_facts} == {"f1", "f4"}
    assert any("WAF" in entry for entry in dossier.ruled_out)
    assert any("sqlmap -u" in entry for entry in dossier.commands_tried)
    assert any("try LFI" in entry for entry in dossier.open_questions)
    assert "sig-sqli" in dossier.avoid_repeating
    assert dossier.current_hypothesis == "boolean sqli on login"
    assert dossier.remaining_budget["max_seconds"] == 600
    assert dossier.remaining_budget["remaining_seconds"] == 480.0
    assert any(event["kind"] == "handoff_built" for event in board.events())

    with pytest.raises(HandoffViolation):
        validate_new_intent(dossier, make_intent("i2", worker="w2"))
    with pytest.raises(HandoffViolation):
        validate_new_intent(
            dossier, make_intent("i3", worker="w2", signature=" SIG-SQLI "))
    with pytest.raises(HandoffViolation):
        validate_new_intent(dossier, "")
    assert signature_allowed(dossier, "sqli-union", technique="union")

    replacement = make_intent(
        "i4", worker="w2", signature="lfi-download",
        hypothesis="path traversal in download.php",
        technique="manual curl")
    assert validate_new_intent(dossier, replacement) is True
    created = board.create_intent(replacement)
    assert created.intent_id == "i4"
    assert {intent.intent_id for intent in board.active_intents("C1")} == {
        "i1", "i4"}
