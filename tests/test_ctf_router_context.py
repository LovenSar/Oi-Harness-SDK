from __future__ import annotations

import pytest

from agent_runtime.domains.ctf_router import (
    Challenge, Fact, FlagCandidate, Intent, RouterBoard, WorkerReport,
)
from agent_runtime.domains.ctf_router import context as context_module
from agent_runtime.domains.ctf_router import handoff
from agent_runtime.domains.ctf_router.context import (
    CompressedContext, ContextBudget, RouterContextCompressor,
)


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def make_fact(fact_id: str, statement: str, kind: str = "confirmed", *,
              code: str = "C1", created_at: float = 1.0,
              confidence: float = 1.0,
              evidence_ref: str | None = None) -> Fact:
    """Build a fact with a default evidence ref.

    Conclusions now require evidence at the write gate; pass ``evidence_ref=""``
    only when a test wants to exercise that rejection.
    """
    return Fact(fact_id=fact_id, challenge_code=code, kind=kind,
                statement=statement,
                evidence_ref=(f"ev-{fact_id}" if evidence_ref is None
                              else evidence_ref),
                created_at=created_at, confidence=confidence)


def make_report(worker_id: str, *, code: str = "C1", facts=(), flags=(),
                commands=(), next_hypothesis: str = "",
                status: str = "progress") -> WorkerReport:
    return WorkerReport(
        worker_id=worker_id, challenge_code=code,
        intent_id=f"intent-{worker_id}", status=status,
        facts=tuple(facts), flags=tuple(flags), commands=tuple(commands),
        next_hypothesis=next_hypothesis)


def seed_facts(board: RouterBoard, *, code: str = "C1", confirmed: int = 60,
               ruled_out: int = 20, questions: int = 20) -> None:
    for index in range(confirmed):
        board.add_fact(make_fact(
            f"c{index:03d}", f"confirmed fact {index:03d}", "confirmed",
            code=code, created_at=1.0))
    for index in range(ruled_out):
        board.add_fact(make_fact(
            f"r{index:03d}", f"ruled out route {index:03d}", "ruled_out",
            code=code, created_at=2.0))
    for index in range(questions):
        board.add_fact(make_fact(
            f"q{index:03d}", f"open question {index:03d}", "open_question",
            code=code, created_at=3.0))


def build_reports() -> list[WorkerReport]:
    return [
        make_report(
            "w1",
            commands=[f"cmd-{index:03d}" for index in range(20)],
            facts=[
                make_fact("dup-c000", "confirmed fact 000", "confirmed",
                          created_at=1.0),
                make_fact("dup-r000", "ruled out route 000", "ruled_out",
                          created_at=2.0),
            ],
            flags=[FlagCandidate(value=f"flag-{index:02d}")
                   for index in range(4)]),
        make_report(
            "w2",
            commands=[f"cmd-{index:03d}" for index in range(20, 35)],
            flags=[FlagCandidate(value=f"flag-{index:02d}")
                   for index in range(4, 8)]),
        make_report(
            "w3",
            commands=[f"cmd-{index:03d}" for index in range(35, 50)],
            flags=[FlagCandidate(value=f"flag-{index:02d}")
                   for index in (8, 9, 0, 1)],
            next_hypothesis="is the admin endpoint reachable"),
    ]


# ---------------------------------------------------------------------------
# budget and empty input
# ---------------------------------------------------------------------------
def test_context_budget_defaults_match_contract():
    budget = ContextBudget()
    assert (budget.max_chars, budget.max_facts, budget.max_ruled_out,
            budget.max_commands, budget.max_open_questions, budget.max_flags,
            budget.item_chars) == (6000, 12, 8, 20, 6, 8, 300)


def test_empty_challenge_returns_empty_structure(board):
    compressor = RouterContextCompressor(board)
    empty = CompressedContext()
    assert compressor.compress_challenge("missing") == empty
    assert compressor.compress_challenge("") == empty
    assert compressor.compress_challenge("missing", reports=None) == empty
    ctx = compressor.compress_challenge("missing")
    assert ctx.summary == ""
    assert ctx.dropped == {}
    assert ctx.current_hypothesis == ""


# ---------------------------------------------------------------------------
# large input is bounded and deduplicated
# ---------------------------------------------------------------------------
def test_large_challenge_respects_every_budget(board):
    seed_facts(board)
    ctx = RouterContextCompressor(board).compress_challenge(
        "C1", build_reports())

    assert len(ctx.facts) == 12
    assert len(ctx.ruled_out) == 8
    assert len(ctx.open_questions) == 6
    assert len(ctx.commands) == 20
    assert len(ctx.flags) == 8
    assert len(ctx.summary) <= ContextBudget().max_chars

    assert ctx.dropped == {
        "facts": 48, "ruled_out": 12, "open_questions": 15,
        "commands": 30, "flags": 2,
    }
    assert all(fact.kind == "confirmed" for fact in ctx.facts)
    assert [fact.fact_id for fact in ctx.facts] == [
        f"c{index:03d}" for index in range(12)]
    assert ctx.commands[0] == "cmd-030"
    assert ctx.commands[-1] == "cmd-049"
    assert ctx.flags == tuple(f"flag-{index:02d}" for index in range(8))
    assert ctx.open_questions[0] == "open question 000"


def test_duplicate_statements_and_commands_are_merged(board):
    board.add_fact(make_fact("f1", "Login form exists", created_at=1.0))
    board.add_fact(make_fact("f2", "login   form EXISTS", created_at=2.0))
    reports = [
        make_report("w1", commands=["ls -la", "curl /"]),
        make_report("w2", commands=["LS -LA", "id"]),
    ]
    ctx = RouterContextCompressor(board).compress_challenge("C1", reports)

    assert len(ctx.facts) == 1
    assert ctx.facts[0].fact_id == "f2"
    assert "login form EXISTS" in ctx.summary
    assert ctx.ruled_out == ()
    # The repeated command keeps the position of its latest occurrence.
    assert ctx.commands == ("curl /", "LS -LA", "id")


def test_confirmed_fact_wins_when_statement_repeats_across_kinds(board):
    board.add_fact(make_fact("r1", "login form exists", "ruled_out",
                             created_at=5.0))
    board.add_fact(make_fact("c1", "Login  Form Exists", "confirmed",
                             created_at=1.0))
    ctx = RouterContextCompressor(board).compress_challenge("C1")
    assert [fact.fact_id for fact in ctx.facts] == ["c1"]
    assert ctx.ruled_out == ()


def test_flags_are_deduplicated_by_value(board):
    reports = [
        make_report("w1", flags=[
            FlagCandidate(value="flag{a}"), FlagCandidate(value="flag{a}")]),
        make_report("w2", flags=[
            FlagCandidate(value="flag{b}"), FlagCandidate(value="flag{a}")]),
    ]
    ctx = RouterContextCompressor(board).compress_challenge("C1", reports)
    assert ctx.flags == ("flag{a}", "flag{b}")


# ---------------------------------------------------------------------------
# small budgets keep confirmed facts and open questions
# ---------------------------------------------------------------------------
def test_small_budget_keeps_confirmed_and_open_questions(board):
    for index in range(3):
        board.add_fact(make_fact(
            f"c{index}", f"confirmed-{index:03d}", created_at=1.0))
    for index in range(3):
        board.add_fact(make_fact(
            f"r{index}", f"ruled-{index:03d}", "ruled_out", created_at=2.0))
    for index in range(2):
        board.add_fact(make_fact(
            f"q{index}", f"question-{index:03d}", "open_question",
            created_at=3.0))
    report = make_report(
        "w1", commands=[f"cmd-{index:03d}" for index in range(5)],
        flags=[FlagCandidate(value=f"flag-{index:03d}") for index in range(3)])

    budget = ContextBudget(max_chars=105, item_chars=40)
    ctx = RouterContextCompressor(board).compress_challenge(
        "C1", [report], budget)

    assert len(ctx.facts) == 3
    assert len(ctx.open_questions) == 2
    assert ctx.ruled_out == ()
    assert ctx.commands == ()
    assert ctx.flags == ()
    assert ctx.dropped == {"commands": 5, "flags": 3, "ruled_out": 3}
    assert len(ctx.summary) <= 105
    assert "confirmed:" in ctx.summary
    assert "open_questions:" in ctx.summary
    assert "commands:" not in ctx.summary
    assert "flags:" not in ctx.summary


def test_summary_overflow_keeps_confirmed_and_open_questions(board):
    long_text = "x" * 500
    for index in range(40):
        board.add_fact(make_fact(
            f"c{index:03d}", f"{long_text} confirmed {index}", created_at=1.0))
    for index in range(30):
        board.add_fact(make_fact(
            f"r{index:03d}", f"{long_text} ruled {index}", "ruled_out",
            created_at=1.0))
    for index in range(30):
        board.add_fact(make_fact(
            f"q{index:03d}", f"{long_text} question {index}", "open_question",
            created_at=1.0))
    report = make_report(
        "w1", commands=[f"{long_text} cmd {index}" for index in range(30)],
        flags=[FlagCandidate(value=f"flag-{index}") for index in range(10)])

    ctx = RouterContextCompressor(board).compress_challenge("C1", [report])

    assert len(ctx.facts) == 12
    assert len(ctx.open_questions) == 6
    assert ctx.commands == ()
    assert ctx.flags == ()
    assert len(ctx.summary) <= 6000
    assert "confirmed:" in ctx.summary
    assert "open_questions:" in ctx.summary
    assert "commands:" not in ctx.summary
    assert "flags:" not in ctx.summary
    assert ctx.dropped["facts"] == 28
    assert ctx.dropped["open_questions"] == 24
    assert ctx.dropped["commands"] == 30
    assert ctx.dropped["flags"] == 10
    assert ctx.dropped["ruled_out"] >= 22
    assert len(ctx.ruled_out) <= 8


# ---------------------------------------------------------------------------
# text truncation and determinism
# ---------------------------------------------------------------------------
def test_compress_text_normalizes_and_truncates(board):
    compressor = RouterContextCompressor(board)
    assert compressor.compress_text("  hello   world ", 50) == "hello world"
    assert compressor.compress_text("A" * 100, 10) == "A" * 7 + "..."
    assert compressor.compress_text("A" * 100, 3) == "AAA"
    assert compressor.compress_text("A" * 100, 0) == ""
    assert compressor.compress_text(None, 10) == ""


def test_long_command_is_truncated_in_summary(board):
    command = "A" * 100
    report = make_report("w1", commands=[command])
    budget = ContextBudget(item_chars=10)
    ctx = RouterContextCompressor(board).compress_challenge(
        "C1", [report], budget)

    assert ctx.commands == (command,)
    assert "- " + "A" * 7 + "..." in ctx.summary
    assert max(len(line) for line in ctx.summary.splitlines()) <= 12


def test_same_inputs_produce_identical_output(board):
    seed_facts(board)
    reports = build_reports()
    compressor = RouterContextCompressor(board)
    first = compressor.compress_challenge("C1", reports)
    second = compressor.compress_challenge("C1", reports)
    assert first == second
    assert first.summary == second.summary
    assert first.dropped == second.dropped


# ---------------------------------------------------------------------------
# intents, summary layout, and source filtering
# ---------------------------------------------------------------------------
def test_current_hypothesis_uses_latest_active_intent(board):
    board.upsert_challenges([Challenge(code="C1")])
    board.create_intent(Intent(
        intent_id="i1", challenge_code="C1", worker_id="w1",
        hypothesis="boolean sqli", technique="sqlmap", signature="sig-1"))
    board.create_intent(Intent(
        intent_id="i2", challenge_code="C1", worker_id="w2",
        hypothesis="union sqli", technique="manual", signature="sig-2"))

    compressor = RouterContextCompressor(board)
    assert compressor.compress_challenge("C1").current_hypothesis == "union sqli"

    board.touch_intent("i2", status="released")
    assert compressor.compress_challenge("C1").current_hypothesis == "boolean sqli"


def test_summary_blocks_follow_fixed_order(board):
    board.add_fact(make_fact("f1", "fact one", created_at=1.0))
    board.add_fact(make_fact("f2", "route two", "ruled_out", created_at=2.0))
    board.add_fact(make_fact("f3", "question three", "open_question",
                             created_at=3.0))
    report = make_report(
        "w1", commands=["id"], flags=[FlagCandidate(value="flag{x}")])
    summary = RouterContextCompressor(board).compress_challenge(
        "C1", [report]).summary

    headers = ["confirmed:", "ruled_out:", "open_questions:", "commands:",
               "flags:"]
    positions = [summary.index(header) for header in headers]
    assert positions == sorted(positions)
    assert summary.splitlines()[0] == "confirmed:"


def test_reports_from_other_challenges_are_ignored(board):
    report = make_report(
        "w9", code="C9", facts=[make_fact("x1", "other fact", code="C9")],
        commands=["id"], flags=[FlagCandidate(value="flag{x}")])
    ctx = RouterContextCompressor(board).compress_challenge("C1", [report])
    assert ctx == CompressedContext()


def test_kind_sets_match_handoff():
    assert context_module.RULED_OUT_KINDS == handoff.RULED_OUT_KINDS
    assert context_module.OPEN_QUESTION_KINDS == handoff.OPEN_QUESTION_KINDS


def test_handoff_dossier_uses_bounded_router_context(board):
    board.upsert_challenges([Challenge(code="C1", difficulty="easy", points=100)])
    seed_facts(board, confirmed=30, ruled_out=10, questions=10)
    dossier = handoff.build_dossier(
        board, "C1", reports=build_reports(),
        compressor=RouterContextCompressor(board))

    assert dossier.context_summary
    assert len(dossier.confirmed_facts) <= ContextBudget().max_facts
    assert len(dossier.ruled_out) <= ContextBudget().max_ruled_out
    assert len(dossier.commands_tried) <= ContextBudget().max_commands
    assert dossier.context_dropped
    assert any(fact.kind == "confirmed" for fact in dossier.confirmed_facts)
    assert len(dossier.context_summary) <= ContextBudget().max_chars
