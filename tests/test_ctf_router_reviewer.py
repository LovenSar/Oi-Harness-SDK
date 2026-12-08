from __future__ import annotations

import json

import pytest

from agent_runtime.domains.ctf_router.board import RouterBoard
from agent_runtime.domains.ctf_router.commander import CommanderError
from agent_runtime.domains.ctf_router.contracts import (
    FACT_STATUS_ACTIVE, FACT_STATUS_REVERIFY, BoardError, Challenge, Fact,
)
from agent_runtime.domains.ctf_router.reviewer import (
    ADVISORY_ACTIONS, EXECUTABLE_ACTIONS, REVIEWER_ACTIONS, Reviewer,
    parse_advice,
)
from agent_runtime.domains.ctf_router.scheduler import Scheduler
from agent_runtime.domains.ctf_router.supervisor import RouterSupervisor
from agent_runtime.domains.ctf_router.verifier import FlagVerifier
from agent_runtime.orchestration import Advice, CommanderConfig


class FakeClock:
    def __init__(self, now: float = 1_000.0):
        self.now = float(now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakePlatform:
    base_url = "https://bench.example"

    def __init__(self):
        self.start_calls: list[str] = []
        self.close_calls: list[str] = []
        self.submit_calls: list[tuple[str, str]] = []

    def list_challenges(self):
        return []

    def challenge_metadata(self, challenge_code: str):
        return {}

    def start(self, challenge_code: str):
        self.start_calls.append(challenge_code)
        return {"container_addr": {"host": "127.0.0.1", "port": 1}}

    def close(self, challenge_code: str):
        self.close_calls.append(challenge_code)
        return {"closed": True}

    def submit(self, challenge_code: str, flag: str, question_id: str = ""):
        self.submit_calls.append((challenge_code, flag))
        return {"correct": True}


class FakeReviewer:
    """Records briefs and returns canned advice; can raise on demand."""

    def __init__(self, advice: Advice | None = None,
                 error: Exception | None = None):
        self.advice = advice or Advice()
        self.error = error
        self.calls = 0
        self.briefs: list[dict] = []

    def advise(self, brief):
        self.calls += 1
        self.briefs.append(dict(brief))
        if self.error is not None:
            raise self.error
        return self.advice


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def seed_challenge(board, code: str = "C1") -> None:
    board.upsert_challenges([Challenge(
        code=code, difficulty="easy", points=100, flag_count=1,
        correct_flags=0, status="open", container_status="available",
        container_addr=None, description="")])


def seed_conclusion(board, fact_id: str = "F1",
                    kind: str = "ruled_out", code: str = "C1") -> Fact:
    return board.add_fact(Fact(
        fact_id=fact_id, challenge_code=code, kind=kind,
        statement="sql injection does not exist here",
        evidence_ref="notes.md#attempt-1"))


def make_supervisor(board, reviewer, clock, interval: float = 0.0,
                    **kwargs):
    platform = FakePlatform()
    scheduler = Scheduler(board, lease_limit=1, worker_slots=1)
    return RouterSupervisor(
        board, scheduler, platform, FlagVerifier(board, platform), object(),
        clock=clock, sleep=lambda _seconds: None, active_slots=1,
        max_workers=1, work_root="work", reviewer=reviewer,
        reviewer_interval=interval, **kwargs)


def advisory(target: str, action: str, reason: str = "") -> Advice:
    return Advice(decisions=({"action": action, "target": target,
                              "reason": reason},))


# ---------------------------------------------------------------- A2


def test_a2_parse_advice_rejects_unknown_actions_and_missing_targets():
    text = "```json\n" + json.dumps({
        "thought": "audit",
        "decisions": [
            {"action": "continue", "target": "C1"},
            {"action": "close", "target": "C2"},
            {"action": "reverify_fact", "reason": "no target"},
            {"action": "reverify_fact", "target": "F1", "reason": "weak"},
            {"action": "reverify_fact", "target": "F1", "reason": "dup"},
            {"action": "handoff_suggest", "target": "C1", "reason": "stuck"},
            {"action": "noop", "target": "global"},
        ],
    }) + "\n```"
    advice = parse_advice(text)
    targets = [(item["action"], item["target"]) for item in advice.decisions]
    assert targets == [("reverify_fact", "F1"), ("handoff_suggest", "C1"),
                       ("noop", "global")]


def test_a2_action_vocabulary_is_split_into_executable_and_advisory():
    assert EXECUTABLE_ACTIONS == frozenset({"reverify_fact"})
    assert EXECUTABLE_ACTIONS | ADVISORY_ACTIONS == REVIEWER_ACTIONS
    assert not (EXECUTABLE_ACTIONS & ADVISORY_ACTIONS)


def test_a2_unknown_action_from_a_wrong_parser_never_reaches_the_board(board):
    clock = FakeClock()
    # FakeReviewer injects an action the parser would have dropped; the
    # supervisor must still reject it rather than trusting the Advice object.
    reviewer = FakeReviewer(Advice(decisions=(
        {"action": "close", "target": "C1", "reason": "model said so"},)))
    seed_challenge(board)
    supervisor = make_supervisor(board, reviewer, clock)
    supervisor._reviewer_pass()
    assert supervisor.metrics["reviewer_rejected"] == 1
    assert board.get_challenge("C1").status == "open"


# ---------------------------------------------------------------- A3


def test_a3_reviewer_reverifies_a_bad_conclusion_in_one_pass(board):
    clock = FakeClock()
    seed_challenge(board)
    fact = seed_conclusion(board)
    reviewer = FakeReviewer(Advice(decisions=(
        {"action": "reverify_fact", "target": fact.fact_id,
         "reason": "absolute claim without replay"},)))
    supervisor = make_supervisor(board, reviewer, clock)
    supervisor._reviewer_pass()
    saved = board.facts()[0]
    assert saved.status == FACT_STATUS_REVERIFY
    assert saved.statement == fact.statement  # the text survives
    assert supervisor.metrics["reviewer_reverified"] == 1


def test_a3_fact_added_after_a_pass_is_caught_by_the_next_pass(board):
    clock = FakeClock()
    seed_challenge(board)
    reviewer = FakeReviewer(Advice())
    supervisor = make_supervisor(board, reviewer, clock, interval=600.0)
    supervisor._reviewer_pass()  # first audit finds nothing
    fact = seed_conclusion(board)
    clock.advance(600.0)
    reviewer.advice = Advice(decisions=(
        {"action": "reverify_fact", "target": fact.fact_id, "reason": "new"},))
    supervisor._reviewer_pass()
    assert board.facts()[0].status == FACT_STATUS_REVERIFY


# ---------------------------------------------------------------- A1


def test_a1_reviewer_failure_does_not_break_the_tick(board, monkeypatch):
    clock = FakeClock()
    seed_challenge(board)
    reviewer = FakeReviewer(error=CommanderError("endpoint timed out"))
    supervisor = make_supervisor(board, reviewer, clock, interval=0.0)

    def _no_start(_self, _handle):
        return None

    monkeypatch.setattr(RouterSupervisor, "_start_handle", _no_start,
                        raising=False)
    summary = supervisor.tick()
    assert summary["reviewed"] == 0
    assert supervisor.metrics["reviewer_failures"] == 1
    assert summary["halted"] == ""


def test_a1_reviewer_is_never_called_more_often_than_its_interval(board):
    clock = FakeClock()
    seed_challenge(board)
    reviewer = FakeReviewer(Advice())
    supervisor = make_supervisor(board, reviewer, clock, interval=600.0)
    supervisor._reviewer_pass()
    supervisor._reviewer_pass()
    assert reviewer.calls == 1
    clock.advance(600.0)
    supervisor._reviewer_pass()
    assert reviewer.calls == 2


# ---------------------------------------------------------------- 平台权威


def test_platform_receipt_cannot_be_reverified(board):
    seed_challenge(board)
    receipt = board.add_fact(Fact(
        fact_id="F-flag", challenge_code="C1", kind="flag_correct",
        statement="flag accepted by platform", evidence_ref=""))
    with pytest.raises(BoardError):
        board.mark_fact_reverify(receipt.fact_id)


def test_reviewer_decision_on_a_receipt_is_rejected_not_applied(board):
    clock = FakeClock()
    seed_challenge(board)
    receipt = board.add_fact(Fact(
        fact_id="F-flag", challenge_code="C1", kind="flag_correct",
        statement="flag accepted by platform", evidence_ref=""))
    reviewer = FakeReviewer(Advice(decisions=(
        {"action": "reverify_fact", "target": receipt.fact_id},)))
    supervisor = make_supervisor(board, reviewer, clock)
    supervisor._reviewer_pass()
    assert board.facts()[0].status == FACT_STATUS_ACTIVE
    assert supervisor.metrics["reviewer_rejected"] == 1


def test_brief_never_shows_a_platform_receipt(board):
    clock = FakeClock()
    seed_challenge(board)
    board.add_fact(Fact(
        fact_id="F-flag", challenge_code="C1", kind="flag_correct",
        statement="flag accepted", evidence_ref=""))
    seed_conclusion(board)
    reviewer = FakeReviewer(Advice())
    supervisor = make_supervisor(board, reviewer, clock)
    supervisor._reviewer_pass()
    brief = reviewer.briefs[0]
    assert [item["fact_id"] for item in brief["facts"]] == ["F1"]


# ---------------------------------------------------------------- 建议不执行


def test_advisory_actions_are_recorded_but_do_not_change_state(board):
    clock = FakeClock()
    seed_challenge(board)
    supervisor = make_supervisor(board, FakeReviewer(Advice()), clock)
    for action in ("reprioritize", "handoff_suggest", "park_suggest", "noop"):
        supervisor._apply_reviewer_advice(
            advisory("C1" if action != "noop" else "global", action, "reason"))
    assert supervisor.metrics["reviewer_suggestions"] == 4
    assert board.get_challenge("C1").status == "open"
    assert supervisor._reviewer_suggestions  # bounded deque keeps them


def test_mark_fact_reverify_is_idempotent(board):
    seed_challenge(board)
    fact = seed_conclusion(board)
    assert board.mark_fact_reverify(fact.fact_id) is True
    assert board.mark_fact_reverify(fact.fact_id) is False


# ---------------------------------------------------------------- prompt


def test_reviewer_prompt_forbids_solving_and_lists_only_its_actions():
    config = CommanderConfig(base_url="https://example", api_key="k",
                             model="m")
    prompt = Reviewer(config).system_prompt()
    for action in REVIEWER_ACTIONS:
        assert action in prompt
    for action in ("close", "verify", "submit"):
        assert f"- {action}：" not in prompt
    assert "不提交 flag" in prompt
