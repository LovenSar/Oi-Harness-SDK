"""EngineerTaskEnvelope and BinaryRubric contract tests."""
from __future__ import annotations

import unittest

from oi_core.engineer_envelope import (
    BinaryGrade,
    BinaryRubric,
    BinaryScore,
    EngineerEnvelopeError,
    EngineerTaskEnvelope,
    envelope_path_allowed,
    engineer_role_profile,
    engineer_subagent_request,
)
from oi_core.intent_contract import IntentSlice


def make_intent():
    return IntentSlice(
        intent_id="intent-1", parent_goal_id="goal-1", parent_intent_hash="a" * 64,
        step_id="step-A", objective="write artifact digest",
        authorization_scope=("workspace/artifact-A",),
        prohibitions=("read unauthorized paths",),
        acceptance="artifact exists with expected digest", status="active",
        next_action="read artifact", generation=2,
    )


def make_envelope(**overrides):
    values = {
        "task_id": "task-A", "goal_id": "goal-1", "generation": 2,
        "intent_slice": make_intent(),
        "tool_allowlist": ("read_file", "write_file"),
        "path_allowlist": ("workspace/artifact-A", "workspace/parts/A.json"),
        "acceptance_rubric": (
            BinaryRubric("digest", "A.json exists and digest matches", ("file_sha256",)),
        ),
        "required_evidence": ("file_sha256",),
        "report_schema": "oi.engineer.report.v1",
    }
    values.update(overrides)
    return EngineerTaskEnvelope(**values)


class EngineerEnvelopeTests(unittest.TestCase):
    def test_round_trip_and_hash(self):
        envelope = make_envelope()
        restored = EngineerTaskEnvelope.from_dict(envelope.to_dict())
        self.assertEqual(restored, envelope)
        self.assertEqual(len(envelope.envelope_hash), 64)

    def test_engineer_only_receives_allowlisted_contract(self):
        payload = make_envelope().to_dict()
        self.assertIn("intent_slice", payload)
        self.assertIn("path_allowlist", payload)
        self.assertIn("acceptance_rubric", payload)
        self.assertNotIn("global_goal", payload)
        self.assertNotIn("other_engineer_context", payload)
        self.assertEqual(payload["schema_version"], 1)

    def test_goal_generation_and_intent_parent_are_bound(self):
        with self.assertRaises(EngineerEnvelopeError):
            make_envelope(generation=3)
        with self.assertRaises(EngineerEnvelopeError):
            make_envelope(goal_id="other-goal")

    def test_rubric_and_allowlist_are_strict(self):
        with self.assertRaises(EngineerEnvelopeError):
            make_envelope(tool_allowlist=("write_file", "read_file"))
        with self.assertRaises(EngineerEnvelopeError):
            make_envelope(acceptance_rubric=(BinaryRubric("z", "z", ("z",)),
                                             BinaryRubric("a", "a", ("a",))))
        payload = make_envelope().to_dict()
        payload["acceptance_rubric"][0]["pass_condition"] = "tampered"
        with self.assertRaises(EngineerEnvelopeError):
            EngineerTaskEnvelope.from_dict(payload)

    def test_binary_grade_is_advisor_owned_and_evidence_gated(self):
        envelope = make_envelope()
        score = BinaryScore("digest", 1, ("file_sha256",))
        grade = BinaryGrade.from_envelope(envelope, (score,), "automated_check")
        self.assertEqual(grade.status, "accepted")
        self.assertEqual(BinaryGrade.from_dict(grade.to_dict()), grade)
        missing = BinaryGrade.from_envelope(
            envelope, (BinaryScore("digest", 1, ()),), "advisor",
        )
        self.assertEqual(missing.status, "needs_reconciliation")
        rejected = BinaryGrade.from_envelope(
            envelope, (BinaryScore("digest", 0, ()),), "advisor",
        )
        self.assertEqual(rejected.status, "rejected")

    def test_binary_grade_rejects_engineer_self_assessment_and_non_binary_score(self):
        with self.assertRaises(EngineerEnvelopeError):
            BinaryScore("digest", 2, ("file_sha256",))
        payload = BinaryGrade.from_envelope(
            make_envelope(), (BinaryScore("digest", 1, ("file_sha256",)),), "advisor",
        ).to_dict()
        payload["authority"] = "engineer"
        with self.assertRaises(EngineerEnvelopeError):
            BinaryGrade.from_dict(payload)

    def test_path_allowlist_is_enforced_after_workspace_safe_resolution(self):
        envelope = make_envelope()
        self.assertTrue(envelope_path_allowed(envelope, "C:/work", "workspace/artifact-A"))
        self.assertFalse(envelope_path_allowed(envelope, "C:/work", "workspace/other.txt"))
        self.assertFalse(envelope_path_allowed(envelope, "C:/work", "../outside.txt"))

    def test_envelope_adapts_to_existing_subagent_request_without_global_context(self):
        request = engineer_subagent_request(make_envelope(), max_turns=3, max_model_tokens=100)
        self.assertEqual(request.label, "task-A")
        self.assertEqual(request.role, "engineer")
        self.assertEqual(request.max_model_tokens, 100)
        self.assertIn("envelope_hash", request.metadata)
        self.assertNotIn("global_goal", request.metadata)
        self.assertIn('"step_id": "step-A"', request.task)

    def test_tool_allowlist_maps_to_existing_role_profile(self):
        profile = engineer_role_profile(make_envelope())
        self.assertEqual(profile.role, "engineer")
        self.assertEqual(profile.allowed_tools, frozenset({"read_file", "write_file"}))
        self.assertTrue(profile.omit_context)


if __name__ == "__main__":
    unittest.main()
