"""Contract tests for the shared subtask protocol (v1)."""
from __future__ import annotations

import json

import pytest

from oi_core.contracts import RunStatus
from oi_core.tasks.protocol import (
    CANONICAL_OUTCOMES,
    SUBTASK_CONTRACT_VERSION,
    SubtaskGrant,
    SubtaskLimits,
    SubtaskReceipt,
    SubtaskUsage,
    outcome_for_run_status,
)

EXPECTED_OUTCOMES = {
    "completed": "completed",
    "cancelled": "cancelled",
    "deadline_exceeded": "timed_out",
    "needs_reconciliation": "needs_reconciliation",
    "waiting_approval": "blocked",
    "blocked": "blocked",
    "budget_exceeded": "failed",
    "model_error": "failed",
    "max_turns": "failed",
    "protocol_error": "failed",
    "persistence_error": "failed",
    "runtime_error": "failed",
    "incomplete": "failed",
    "empty": "failed",
    "stop_hook_prevented": "failed",
    "aborted_streaming": "cancelled",
    "aborted_tools": "cancelled",
}


def _grant_payload(**overrides):
    payload = {
        "contract_version": 1,
        "child_id": "child-1",
        "parent_id": "parent-1",
        "depth": 1,
        "limits": {"max_attempts": 3, "max_turns": 6},
    }
    payload.update(overrides)
    return payload


def _receipt(**overrides):
    fields = {
        "contract_version": 1,
        "child_id": "child-1",
        "parent_id": "parent-1",
        "run_id": "run-1",
        "session_id": "session-1",
        "outcome": "timed_out",
        "reason": "deadline reached",
        "retryable": True,
        "summary": "partial work",
        "result_ref": "artifact-1",
        "usage": SubtaskUsage(
            attempts=2, tokens=100, input_tokens=60, output_tokens=40,
            tool_uses=5, duration_ms=1200, usage_complete=True),
        "limits": SubtaskLimits(
            max_attempts=3, max_model_tokens=500, max_turns=6,
            max_seconds=120, deadline_epoch=1730000000.0),
        "domain": "ctf",
        "domain_status": "needs_review",
    }
    fields.update(overrides)
    return SubtaskReceipt(**fields)


def test_contract_version_is_one():
    assert SUBTASK_CONTRACT_VERSION == 1


def test_grant_round_trips_through_json():
    grant = SubtaskGrant.from_dict(_grant_payload())
    restored = SubtaskGrant.from_dict(json.loads(json.dumps(grant.to_dict())))
    assert restored == grant
    assert restored.limits.max_attempts == 3
    assert restored.limits.max_model_tokens is None


def test_receipt_round_trips_through_json():
    receipt = _receipt()
    restored = SubtaskReceipt.from_dict(
        json.loads(json.dumps(receipt.to_dict())))
    assert restored == receipt
    assert restored.usage.usage_complete is True
    assert restored.limits is not None
    assert restored.limits.deadline_epoch == 1730000000.0


def test_unknown_fields_are_ignored_at_every_level():
    receipt = _receipt()
    payload = receipt.to_dict()
    payload["future_field"] = {"ignored": True}
    payload["usage"]["future_counter"] = 9
    payload["limits"]["future_limit"] = 2
    assert SubtaskReceipt.from_dict(payload) == receipt

    grant_payload = _grant_payload()
    grant_payload["future_field"] = 1
    grant_payload["limits"]["future_limit"] = 2
    assert SubtaskGrant.from_dict(grant_payload).child_id == "child-1"

    usage_payload = SubtaskUsage(attempts=1).to_dict()
    usage_payload["future_counter"] = 3
    assert SubtaskUsage.from_dict(usage_payload).attempts == 1


def test_missing_required_fields_are_rejected():
    grant = _grant_payload()
    del grant["limits"]
    with pytest.raises(ValueError):
        SubtaskGrant.from_dict(grant)

    receipt = _receipt().to_dict()
    del receipt["run_id"]
    with pytest.raises(ValueError):
        SubtaskReceipt.from_dict(receipt)

    with pytest.raises(ValueError):
        SubtaskGrant.from_dict(["not", "an", "object"])


@pytest.mark.parametrize("field,value", [
    ("contract_version", 2),
    ("contract_version", 0),
    ("contract_version", "1"),
    ("contract_version", True),
    ("child_id", ""),
    ("child_id", "   "),
    ("child_id", None),
    ("parent_id", ""),
    ("depth", -1),
    ("depth", "1"),
    ("depth", True),
    ("depth", None),
    ("limits", None),
    ("limits", "unbounded"),
])
def test_grant_rejects_invalid_fields(field, value):
    with pytest.raises(ValueError):
        SubtaskGrant.from_dict(_grant_payload(**{field: value}))


@pytest.mark.parametrize("field,value", [
    ("max_attempts", -1),
    ("max_model_tokens", -5),
    ("max_turns", 0),
    ("max_seconds", 0),
    ("max_attempts", True),
    ("max_turns", False),
    ("max_model_tokens", "10"),
    ("deadline_epoch", -1.0),
    ("deadline_epoch", "now"),
    ("deadline_epoch", True),
])
def test_limits_reject_negative_bool_and_wrong_types(field, value):
    with pytest.raises(ValueError):
        SubtaskLimits(**{field: value})


def test_limits_accept_zero_attempts_and_coerce_epoch_to_float():
    limits = SubtaskLimits(max_attempts=0, max_model_tokens=0,
                           deadline_epoch=1730000000)
    assert limits.max_attempts == 0
    assert limits.max_model_tokens == 0
    assert limits.deadline_epoch == 1730000000.0
    assert isinstance(limits.deadline_epoch, float)


@pytest.mark.parametrize("field", [
    "attempts", "tokens", "input_tokens", "output_tokens",
    "tool_uses", "duration_ms",
])
def test_usage_rejects_negative_and_bool_counters(field):
    with pytest.raises(ValueError):
        SubtaskUsage(**{field: -1})
    with pytest.raises(ValueError):
        SubtaskUsage(**{field: True})


def test_usage_complete_must_be_boolean():
    with pytest.raises(ValueError):
        SubtaskUsage(usage_complete=1)
    with pytest.raises(ValueError):
        SubtaskUsage(usage_complete=None)


def test_summary_is_truncated_to_two_thousand_characters():
    receipt = _receipt(summary="s" * 5000, result_ref="")
    assert len(receipt.summary) == 2000
    short = _receipt(summary="ok", result_ref="")
    assert short.summary == "ok"


def test_summary_is_truncated_to_180_when_result_ref_is_present():
    receipt = _receipt(summary="s" * 5000, result_ref="artifact-1")
    assert len(receipt.summary) == 180
    bound = _receipt(summary="s" * 180, result_ref="artifact-1")
    assert len(bound.summary) == 180


def test_usage_complete_false_keeps_missing_counters_null():
    usage = SubtaskUsage(usage_complete=False)
    payload = usage.to_dict()
    for field in ("attempts", "tokens", "input_tokens", "output_tokens",
                  "tool_uses", "duration_ms"):
        assert payload[field] is None
    assert payload["usage_complete"] is False

    restored = SubtaskUsage.from_dict(json.loads(json.dumps(payload)))
    assert restored == usage
    assert restored.usage_complete is False
    assert restored.tokens is None

    receipt = _receipt(usage=usage)
    round_tripped = SubtaskReceipt.from_dict(
        json.loads(json.dumps(receipt.to_dict())))
    assert round_tripped.usage.usage_complete is False
    assert round_tripped.usage.input_tokens is None


def test_receipt_rejects_non_canonical_outcome_and_bad_types():
    with pytest.raises(ValueError):
        _receipt(outcome="solved")
    with pytest.raises(ValueError):
        _receipt(retryable=1)
    with pytest.raises(ValueError):
        _receipt(usage={"attempts": 1})
    with pytest.raises(ValueError):
        _receipt(limits={"max_turns": 1})


def test_every_run_status_maps_to_its_expected_outcome():
    assert len(RunStatus) == 17
    assert {status.value for status in RunStatus} == set(EXPECTED_OUTCOMES)
    for status in RunStatus:
        expected = EXPECTED_OUTCOMES[status.value]
        assert outcome_for_run_status(status.value) == expected
        assert outcome_for_run_status(status) == expected


def test_mapping_only_produces_canonical_outcomes():
    for status in RunStatus:
        assert outcome_for_run_status(status.value) in CANONICAL_OUTCOMES


def test_unknown_run_status_falls_back_to_failed():
    assert outcome_for_run_status("new_kernel_status") == "failed"
    assert outcome_for_run_status("") == "failed"
    with pytest.raises(ValueError):
        outcome_for_run_status(7)


def test_subtask_wire_types_are_part_of_the_public_surface():
    """An adapter author imports the cross-process contract from ``oi_core``."""
    import oi_core

    assert oi_core.SUBTASK_CONTRACT_VERSION == SUBTASK_CONTRACT_VERSION
    assert oi_core.SubtaskGrant is SubtaskGrant
    assert oi_core.SubtaskLimits is SubtaskLimits
    assert oi_core.SubtaskReceipt is SubtaskReceipt
    assert oi_core.SubtaskUsage is SubtaskUsage
    assert oi_core.outcome_for_run_status is outcome_for_run_status
