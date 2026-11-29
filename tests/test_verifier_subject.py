"""验收契约 M1：VerifierDecision 增加可选 subject_id。"""
from __future__ import annotations

import pytest

from agent_runtime.contracts import DomainOutcome
from agent_runtime.verifier import VerifierDecision


def test_subject_id_defaults_to_empty():
    decision = VerifierDecision("accepted")
    assert decision.subject_id == ""


def test_subject_id_accepts_short_token():
    decision = VerifierDecision("accepted", subject_id="q1")
    assert decision.subject_id == "q1"


@pytest.mark.parametrize("bad", ["has space", "x" * 129, "line\nbreak"])
def test_subject_id_rejects_non_token(bad):
    with pytest.raises(ValueError):
        VerifierDecision("accepted", subject_id=bad)


def test_subject_id_is_not_copied_into_domain_outcome():
    decision = VerifierDecision("accepted", subject_id="q1",
                                evidence_refs=("verify:1",))
    outcome = decision.to_outcome("ctf", "task-1")
    assert isinstance(outcome, DomainOutcome)
    assert outcome.task_id == "task-1"
    assert outcome.evidence_refs == ("verify:1",)
    # L2 契约字段集不变：subject 属于 verdict 层，不进入 outcome。
    assert not hasattr(outcome, "subject_id")
