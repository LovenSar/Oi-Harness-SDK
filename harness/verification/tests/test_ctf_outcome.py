"""验收分层 M3：CTF 任务结论聚合为 DomainOutcome。"""
from __future__ import annotations

from adapters.ctf.outcome import ctf_task_outcome
from oi_core.contracts import DomainOutcome


def _task(*ids):
    return {"questions": [{"id": item} for item in ids]}


def test_all_required_solved_is_accepted():
    outcome = ctf_task_outcome(_task("q1", "q2"), ["q1", "q2"], task_id="t1")
    assert isinstance(outcome, DomainOutcome)
    assert outcome.status == "accepted"
    assert outcome.authority == "automated_check"
    assert outcome.evidence_refs == ("ctf-verdict:q1", "ctf-verdict:q2")


def test_missing_answer_is_not_evaluated():
    outcome = ctf_task_outcome(_task("q1", "q2"), ["q1"], task_id="t1")
    assert outcome.status == "not_evaluated"
    assert "q2" in outcome.reason


def test_pending_reconciliation_wins():
    outcome = ctf_task_outcome(
        _task("q1"), ["q1"], task_id="t1",
        pending_reconciliation=[{"call_id": "c1"}])
    assert outcome.status == "needs_reconciliation"


def test_no_required_questions_is_not_evaluated():
    outcome = ctf_task_outcome({"questions": []}, [], task_id="t1")
    assert outcome.status == "not_evaluated"


def test_outcome_is_json_round_trippable():
    outcome = ctf_task_outcome(_task("q1"), ["q1"], task_id="t1")
    restored = DomainOutcome.from_dict(outcome.to_dict())
    assert restored == outcome
