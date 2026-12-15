"""D1: environment epochs invalidate conclusions and free old signatures.

These tests pin the four D1 acceptance conditions from
``harness/docs/work/20261208-DrawYourSword经验落地设计.md`` §3 D1:

- A1 a legacy board migrates and its conclusions come back ``stale``;
- A2a a reset leaves no active conclusion from the old epoch;
- A2b a reset stops a previously tried signature from blocking a replacement;
- A3 a conclusion without an evidence reference is rejected at the write gate;
- A4 the kind vocabulary is defined exactly once (contracts, re-exported).

The Hypothesis property covers I2 over arbitrary reset/write interleavings.
"""
from __future__ import annotations

import sqlite3

import pytest
from hypothesis import given, settings, strategies as st

from agent_runtime.domains.ctf_router import (
    Challenge, Fact, Intent, RouterBoard,
)
from agent_runtime.domains.ctf_router import context as context_module
from agent_runtime.domains.ctf_router import contracts as contracts_module
from agent_runtime.domains.ctf_router import handoff
from agent_runtime.domains.ctf_router.contracts import (
    BoardError, FACT_STATUS_ACTIVE, FACT_STATUS_REVERIFY,
)
from agent_runtime.domains.ctf_router.handoff import (
    build_dossier, signature_allowed, validate_new_intent,
)


@pytest.fixture
def board(tmp_path):
    router_board = RouterBoard(tmp_path / "ctf_router.sqlite3")
    yield router_board
    router_board.close()


def make_challenge(code: str = "C1", instance_id: str = "inst-1") -> Challenge:
    return Challenge(code=code, difficulty="medium", points=100,
                     instance_id=instance_id)


def make_intent(signature: str = "sig-1",
                technique: str = "sqlmap") -> Intent:
    return Intent(intent_id=f"i-{signature}", challenge_code="C1",
                  worker_id="w1", hypothesis="try sql injection",
                  technique=technique, signature=signature, epoch=0)


# ---------------------------------------------------------------------------
# A4: one definition, re-exported
# ---------------------------------------------------------------------------
def test_a4_kind_vocabulary_is_a_single_object():
    assert handoff.RULED_OUT_KINDS is contracts_module.RULED_OUT_KINDS
    assert handoff.OPEN_QUESTION_KINDS is contracts_module.OPEN_QUESTION_KINDS
    assert context_module.RULED_OUT_KINDS is contracts_module.RULED_OUT_KINDS
    assert context_module.OPEN_QUESTION_KINDS is contracts_module.OPEN_QUESTION_KINDS


# ---------------------------------------------------------------------------
# A3: evidence discipline at the only write gate
# ---------------------------------------------------------------------------
def test_a3_conclusion_without_evidence_is_rejected(board):
    board.upsert_challenges([make_challenge()])
    with pytest.raises(BoardError):
        board.add_fact(Fact("f-bad", "C1", "ruled_out", "no sql injection"))
    with pytest.raises(BoardError):
        board.add_fact(Fact("f-bad2", "C1", "open_question", "is it injectable?"))


def test_a3_platform_receipt_needs_no_local_evidence(board):
    board.upsert_challenges([make_challenge()])
    stored = board.add_fact(Fact("f-flag", "C1", "flag_correct", "flag{ok}"))
    assert stored.status == FACT_STATUS_ACTIVE
    assert stored.evidence_ref == ""


# ---------------------------------------------------------------------------
# A2a / A2b: reset re-arms conclusions and frees old signatures
# ---------------------------------------------------------------------------
def test_a2_reset_rearms_conclusions_and_frees_signatures(board):
    board.upsert_challenges([make_challenge()])
    board.create_intent(make_intent())
    board.add_fact(Fact("f1", "C1", "ruled_out",
                        "sqlmap blocked by WAF", "ev-1"))
    assert board.get_challenge("C1").epoch == 0

    reopened = board.reset_challenge_progress("C1", reason="replay_start")

    assert reopened.epoch == 1
    fact = board.facts("C1")[0]
    assert fact.status == FACT_STATUS_REVERIFY
    assert fact.statement == "sqlmap blocked by WAF"  # evidence kept, not deleted

    dossier = build_dossier(board, "C1")
    assert "sig-1" not in dossier.avoid_repeating
    assert signature_allowed(dossier, "sig-1", "sqlmap") is True
    assert validate_new_intent(dossier, "sig-1") is True


def test_a2_signature_still_blocks_within_one_epoch(board):
    """Control case: without a reset, the same signature stays forbidden."""
    board.upsert_challenges([make_challenge()])
    board.create_intent(make_intent())
    dossier = build_dossier(board, "C1")
    assert signature_allowed(dossier, "sig-1", "sqlmap") is False


def test_a2_flag_receipt_survives_the_epoch(board):
    board.upsert_challenges([make_challenge()])
    board.add_fact(Fact("f-flag", "C1", "flag_correct", "flag{ok}"))
    board.add_fact(Fact("f-con", "C1", "ruled_out", "no sqli", "ev-1"))

    board.reset_challenge_progress("C1", reason="replay_start")

    statuses = {fact.fact_id: fact.status for fact in board.facts("C1")}
    assert statuses["f-flag"] == FACT_STATUS_ACTIVE
    assert statuses["f-con"] == FACT_STATUS_REVERIFY


# ---------------------------------------------------------------------------
# instance identity change also bumps the epoch
# ---------------------------------------------------------------------------
def test_platform_instance_change_bumps_epoch(board):
    board.upsert_challenges([make_challenge(instance_id="inst-1")])
    board.add_fact(Fact("f1", "C1", "confirmed", "login page exists", "ev-1"))

    board.upsert_challenges([make_challenge(instance_id="inst-2")])

    challenge = board.get_challenge("C1")
    assert challenge.instance_id == "inst-2"
    assert challenge.epoch == 1
    assert board.facts("C1")[0].status == FACT_STATUS_REVERIFY


def test_first_instance_observation_does_not_bump_epoch(board):
    board.upsert_challenges([make_challenge(instance_id="")])
    board.add_fact(Fact("f1", "C1", "confirmed", "login page exists", "ev-1"))

    board.upsert_challenges([make_challenge(instance_id="inst-1")])

    assert board.get_challenge("C1").epoch == 0
    assert board.facts("C1")[0].status == FACT_STATUS_ACTIVE


# ---------------------------------------------------------------------------
# A1: legacy board migration
# ---------------------------------------------------------------------------
def test_a1_legacy_board_migrates_and_marks_conclusions_stale(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE challenges (
            code TEXT PRIMARY KEY, difficulty TEXT NOT NULL,
            points INTEGER NOT NULL, flag_count INTEGER NOT NULL,
            correct_flags INTEGER NOT NULL, status TEXT NOT NULL,
            container_status TEXT NOT NULL, container_addr_json TEXT,
            assigned_worker TEXT, lease_id TEXT, updated_at REAL NOT NULL,
            description TEXT NOT NULL DEFAULT '')""")
    conn.execute(
        """CREATE TABLE facts (
            fact_id TEXT PRIMARY KEY, challenge_code TEXT NOT NULL,
            kind TEXT NOT NULL, statement TEXT NOT NULL,
            evidence_ref TEXT NOT NULL, source_worker TEXT NOT NULL,
            confidence REAL NOT NULL, created_at REAL NOT NULL)""")
    conn.execute(
        "INSERT INTO challenges VALUES "
        "('C1','easy',100,1,0,'open','running',NULL,NULL,NULL,1.0,'')")
    conn.execute(
        "INSERT INTO facts VALUES "
        "('f1','C1','ruled_out','no sqli here','ev-1','w1',0.8,1.0)")
    conn.execute(
        "INSERT INTO facts VALUES "
        "('f2','C1','flag_correct','flag{legacy}','','w1',1.0,2.0)")
    conn.commit()
    conn.close()

    board = RouterBoard(path)
    try:
        facts = {fact.fact_id: fact for fact in board.facts("C1")}
        # A pre-epoch conclusion cannot vouch for an environment nobody can
        # name, so it comes back stale. The platform receipt keeps its standing.
        assert facts["f1"].status == "stale"
        assert facts["f2"].status == FACT_STATUS_ACTIVE
        assert facts["f1"].epoch == 0
        assert board.get_challenge("C1").epoch == 0
        # The migrated board is still writable.
        board.add_fact(Fact("f3", "C1", "confirmed", "php 8.1", "ev-3"))
        assert board.facts("C1")[-1].fact_id == "f3"
    finally:
        board.close()


# ---------------------------------------------------------------------------
# I2 as a property: no active conclusion from an older epoch
# ---------------------------------------------------------------------------
@given(
    resets=st.integers(min_value=0, max_value=3),
    kinds=st.lists(
        st.sampled_from(["ruled_out", "confirmed", "open_question",
                         "flag_correct"]),
        max_size=8),
)
@settings(max_examples=50, deadline=None)
def test_i2_no_active_conclusion_below_current_epoch(resets, kinds):
    board = RouterBoard(":memory:")
    try:
        board.upsert_challenges([make_challenge()])
        for index, kind in enumerate(kinds):
            board.add_fact(Fact(f"f{index}", "C1", kind, f"statement {index}",
                                "ev-block" if kind != "flag_correct" else ""))
        for _ in range(resets):
            board.reset_challenge_progress("C1", reason="property")
        current = board.get_challenge("C1").epoch
        for fact in board.facts("C1"):
            if fact.kind == "flag_correct":
                assert fact.status == FACT_STATUS_ACTIVE
                continue
            if fact.status == FACT_STATUS_ACTIVE:
                assert fact.epoch >= current
    finally:
        board.close()
