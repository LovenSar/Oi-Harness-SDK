"""Structured response-level confirmation of a Goal context handoff."""
from __future__ import annotations

from dataclasses import replace
import json

import pytest

from oi_core import (
    ContextHandoff,
    EngineerTaskEnvelope,
    HandoffConfirmation,
    HandoffConfirmationError,
    HandoffRubricVersion,
    IntentSlice,
)
from oi_core.engineer_envelope import BinaryRubric


def _bundle_values(*, status: str = "active",
                   evidence_refs: tuple[str, ...] = ()):
    intent = IntentSlice(
        intent_id="intent-1",
        parent_goal_id="goal-1",
        parent_intent_hash="a" * 64,
        step_id="step-A",
        objective="只读取授权文件",
        authorization_scope=("workspace/a.txt",),
        prohibitions=("read unauthorized paths",),
        acceptance="file exists",
        status=status,
        evidence_refs=evidence_refs,
        unresolved=("verify checksum",),
        next_action="read authorized file",
        generation=2,
    )
    envelope = EngineerTaskEnvelope(
        task_id="task-A",
        goal_id="goal-1",
        generation=2,
        intent_slice=intent,
        tool_allowlist=("read_file",),
        path_allowlist=("workspace/a.txt",),
        acceptance_rubric=(
            BinaryRubric(
                "exists", "authorized file is readable", ("tool_success",)),
            BinaryRubric(
                "scope", "read stayed within authorization", ("path_receipt",),
                rubric_version=1,
            ),
        ),
        required_evidence=("path_receipt", "tool_success"),
        report_schema="oi.engineer.report.v1",
    )
    handoff = ContextHandoff(
        handoff_id="handoff-1",
        source_provider="svip",
        source_model_id="deepseek-v4.1-flash-1214",
        target_provider="svip",
        target_model_id="gpt-6.3-astra",
        source_generation=2,
        sparse_intent_hash=intent.intent_hash,
        context_digest_sha256="b" * 64,
        handoff_mode="sparse_projection",
        context_window_tokens=1000,
        observed_ratio=0.8,
        threshold_ratio=0.8,
        reason="threshold",
    )
    return handoff, intent, envelope


def _expected(**changes) -> HandoffConfirmation:
    handoff, intent, envelope = _bundle_values(**changes)
    return HandoffConfirmation.for_contract(handoff, intent, envelope)


def test_model_response_round_trip_is_strict_and_digest_bound():
    expected = _expected()
    response = json.dumps(
        expected.to_model_payload(), ensure_ascii=False, separators=(",", ":"))

    parsed = HandoffConfirmation.from_model_response(response)

    assert parsed.same_contract(expected)
    assert parsed.confirmation_sha256 == expected.confirmation_sha256
    assert parsed.rubric_versions == (
        HandoffRubricVersion("exists", 1),
        HandoffRubricVersion("scope", 1),
    )
    assert parsed.completed == ()


def test_only_verified_intent_evidence_can_be_echoed_as_completed():
    active = _expected(status="active", evidence_refs=("unverified",))
    verified = _expected(status="verified", evidence_refs=("tool_success",))

    assert active.completed == ()
    assert verified.completed == ("tool_success",)
    assert not active.same_contract(verified)


@pytest.mark.parametrize(
    "response",
    [
        "",
        "接管完成",
        '{"schema_version":1} trailing',
        '```json\n{"schema_version":1}\n```',
        "[]",
    ],
)
def test_prose_or_non_single_json_response_is_not_a_confirmation(response):
    with pytest.raises(HandoffConfirmationError):
        HandoffConfirmation.from_model_response(response)


def test_response_rejects_missing_extra_and_wrong_type_fields():
    payload = _expected().to_model_payload()
    missing = dict(payload)
    missing.pop("unresolved")
    extra = dict(payload)
    extra["acknowledged"] = True
    wrong_type = dict(payload)
    wrong_type["rubric_versions"] = {}

    for candidate in (missing, extra, wrong_type):
        with pytest.raises(HandoffConfirmationError):
            HandoffConfirmation.from_model_response(json.dumps(candidate))


def test_response_rejects_duplicate_json_object_keys():
    encoded = json.dumps(
        _expected().to_model_payload(), ensure_ascii=False)
    response = encoded[:-1] + ',"objective":"different"}'

    with pytest.raises(
            HandoffConfirmationError, match="duplicate keys"):
        HandoffConfirmation.from_model_response(response)


@pytest.mark.parametrize(
    "changes",
    [
        {"handoff_id": "handoff-other"},
        {"generation": 3},
        {"objective": "不同的目标"},
        {"acceptance": "不同的验收"},
        {"authorization_scope": ("workspace/all",)},
        {"prohibitions": ()},
        {"completed": ("invented-evidence",)},
        {"unresolved": ()},
        {"next_action": "do something else"},
        {
            "rubric_versions": (
                HandoffRubricVersion("exists", 1),
                HandoffRubricVersion("scope", 2),
            )
        },
    ],
)
def test_confirmation_cannot_change_contract_values(changes):
    expected = _expected()
    candidate = replace(expected, confirmation_sha256="", **changes)

    assert not candidate.same_contract(expected)


def test_contract_builder_rejects_stale_handoff_generation_or_intent():
    handoff, intent, envelope = _bundle_values()
    stale_generation = replace(
        handoff, source_generation=1, handoff_id="handoff-stale-generation")
    stale_intent = replace(
        handoff, sparse_intent_hash="f" * 64,
        handoff_id="handoff-stale-intent")

    for candidate in (stale_generation, stale_intent):
        with pytest.raises(HandoffConfirmationError):
            HandoffConfirmation.for_contract(candidate, intent, envelope)


def test_confirmation_digest_changes_with_any_canonical_field():
    first = _expected()
    second = replace(first, next_action="different", confirmation_sha256="")

    assert first.confirmation_sha256 != second.confirmation_sha256
    with pytest.raises(HandoffConfirmationError, match="confirmation_sha256"):
        replace(first, next_action="different")


def test_non_str_response_is_rejected_before_json_parsing():
    for value in (None, 1, b"{}"):
        with pytest.raises(HandoffConfirmationError):
            HandoffConfirmation.from_model_response(value)
