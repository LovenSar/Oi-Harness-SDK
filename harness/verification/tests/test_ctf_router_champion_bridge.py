"""D5 A2：champion trials 写入 board 的每条结论必须带 evidence_ref。"""
from __future__ import annotations

import pytest

from agent_runtime.domains.ctf_router import Challenge, RouterBoard
from agent_runtime.domains.ctf_router.champion_bridge import (
    MIN_ATTEMPTS, import_trials, trial_evidence_ref, trial_facts,
)
from agent_runtime.domains.ctf_router.contracts import BoardError


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    router_board.upsert_challenges([Challenge(code="C1", difficulty="medium", points=100,
                                              instance_id="inst-1")])
    yield router_board
    router_board.close()


# --- A2：每条写入的结论都带证据 -----------------------------------------


def test_a2_every_imported_fact_carries_an_evidence_ref(board):
    trials = {
        "tool=x,params=kernel": {"n": 2, "reward": 1.5, "worked": True, "assigned": "model"},
        "tool=y,params=flag": {"n": 3, "reward": 0.0, "worked": False, "assigned": "uct"},
    }
    facts = import_trials(board, trials, challenge_code="C1")
    assert len(facts) == 2
    for fact in facts:
        assert fact.evidence_ref.strip()
        assert fact.evidence_ref.startswith("champion:trial:")
        assert fact.is_conclusion
    kinds = {fact.kind for fact in facts}
    assert kinds == {"open_question", "ruled_out"}


def test_a2_undecided_or_thin_trials_are_never_moved():
    trials = {
        "no verdict": {"n": 5, "reward": 2.0},
        "zero samples": {"n": 0, "reward": 0.0, "worked": True},
        "one failure is not a pattern": {"n": 1, "reward": 0.0, "worked": False},
    }
    assert trial_facts(trials, challenge_code="C1") == []


def test_a2_a_handmade_fact_without_evidence_is_still_rejected_by_the_board(board):
    from agent_runtime.domains.ctf_router import Fact
    with pytest.raises(BoardError):
        board.add_fact(Fact(fact_id="bad-1", challenge_code="C1", kind="ruled_out",
                            statement="trust me", evidence_ref=""))


# --- 幂等与证据可定位 ---------------------------------------------------


def test_reimporting_the_same_trials_is_idempotent(board):
    trials = {"tool=x": {"n": 2, "reward": 1.0, "worked": True}}
    first = import_trials(board, trials, challenge_code="C1")
    second = import_trials(board, trials, challenge_code="C1")
    assert [fact.fact_id for fact in first] == [fact.fact_id for fact in second]
    stored = board.facts()
    assert len([fact for fact in stored if fact.fact_id.startswith("champion-")]) == 1


def test_evidence_ref_pins_the_trial_statistics():
    ref = trial_evidence_ref("tool=x", {"n": 4, "reward": 0.25, "assigned": "uct"})
    assert "n=4" in ref and "reward=0.25" in ref and "assigned=uct" in ref


def test_conflicting_same_id_trial_raises_instead_of_overwriting(board):
    trials = {"tool=x": {"n": 2, "reward": 1.0, "worked": True}}
    import_trials(board, trials, challenge_code="C1")
    changed = {"tool=x": {"n": 2, "reward": 9.0, "worked": True}}
    with pytest.raises(BoardError):
        import_trials(board, changed, challenge_code="C1")


def test_the_bridge_uses_the_shared_min_attempts_constant():
    assert MIN_ATTEMPTS == 2

