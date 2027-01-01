"""EngineerTaskEnvelope and BinaryRubric contract tests."""
from __future__ import annotations

from dataclasses import replace
import json
import unittest

from oi_core.contracts import PromptProfile, ToolCall, ToolResult
from oi_core.engineer_envelope import (
    BinaryGrade,
    BinaryRubric,
    BinaryScore,
    EngineerReceipt,
    EngineerEnvelopeError,
    EngineerTaskEnvelope,
    binary_grade_from_tool_result,
    envelope_path_allowed,
    engineer_role_profile,
    engineer_subagent_request,
    tool_evidence_refs,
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


def make_prompt_profile(model_id="gpt-6.3-astra"):
    return PromptProfile(
        prompt_id="engineer.authorization_first",
        prompt_version="1",
        model_id=model_id,
        task_types=("goal_engineer",),
        template_sha256="c" * 64,
    )


class EngineerEnvelopeTests(unittest.TestCase):
    def test_round_trip_and_hash(self):
        envelope = make_envelope()
        restored = EngineerTaskEnvelope.from_dict(envelope.to_dict())
        self.assertEqual(restored, envelope)
        self.assertEqual(len(envelope.envelope_hash), 64)

    def test_authorization_scope_must_be_subset_of_path_allowlist(self):
        intent = replace(
            make_intent(), authorization_scope=("workspace/missing",), intent_hash="",
        )
        with self.assertRaisesRegex(
                EngineerEnvelopeError,
                r"authorization_scope.*must be a subset of.*path_allowlist"):
            make_envelope(intent_slice=intent)

    def test_forged_path_allowlist_is_rejected_and_round_trip_keeps_hash(self):
        envelope = make_envelope()
        restored = EngineerTaskEnvelope.from_dict(envelope.to_dict())
        self.assertEqual(restored.envelope_hash, envelope.envelope_hash)

        payload = envelope.to_dict()
        payload["path_allowlist"] = ["workspace/parts/A.json"]
        with self.assertRaisesRegex(
                EngineerEnvelopeError,
                r"authorization_scope.*must be a subset of.*path_allowlist"):
            EngineerTaskEnvelope.from_dict(payload)

    def test_prompt_profile_is_bound_to_hash_and_request_metadata(self):
        plain = make_envelope()
        profiled = make_envelope(prompt_profile=make_prompt_profile())
        self.assertNotEqual(profiled.envelope_hash, plain.envelope_hash)
        restored = EngineerTaskEnvelope.from_dict(profiled.to_dict())
        self.assertEqual(restored, profiled)
        request = engineer_subagent_request(profiled)
        self.assertEqual(
            request.metadata["prompt_profile"]["model_id"], "gpt-6.3-astra")

    def test_prompt_profile_requires_goal_engineer_task_type(self):
        profile = PromptProfile(
            prompt_id="engineer.authorization_first",
            prompt_version="1",
            model_id="gpt-6.3-astra",
            task_types=("goal_advisor",),
            template_sha256="c" * 64,
        )
        with self.assertRaisesRegex(
                EngineerEnvelopeError,
                r"prompt_profile\.task_types.*goal_engineer"):
            make_envelope(prompt_profile=profile)

    def test_prompt_profile_tamper_is_rejected_by_envelope_hash(self):
        payload = make_envelope(prompt_profile=make_prompt_profile()).to_dict()
        payload["prompt_profile"]["prompt_version"] = "2"
        with self.assertRaises(EngineerEnvelopeError):
            EngineerTaskEnvelope.from_dict(payload)

    def test_legacy_envelope_without_prompt_profile_remains_readable(self):
        payload = make_envelope().to_dict()
        self.assertNotIn("prompt_profile", payload)
        restored = EngineerTaskEnvelope.from_dict(payload)
        self.assertIsNone(restored.prompt_profile)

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

    def test_engineer_receipt_is_oi_bound_and_tamper_evident(self):
        envelope = make_envelope()
        grade = BinaryGrade.from_envelope(
            envelope, (BinaryScore("digest", 1, ("file_sha256",)),),
            "automated_check",
        )
        receipt = EngineerReceipt.issue(
            batch_id="batch-1", child_id="child-1", envelope=envelope,
            status="completed", grade=grade,
        )
        self.assertEqual(receipt.authority, "oi_supervisor")
        self.assertEqual(
            EngineerReceipt.from_dict(receipt.to_dict()), receipt)
        payload = receipt.to_dict()
        payload["status"] = "failed"
        with self.assertRaises(EngineerEnvelopeError):
            EngineerReceipt.from_dict(payload)
        payload = receipt.to_dict()
        payload["receipt_hash"] = "0" * 64
        with self.assertRaises(EngineerEnvelopeError):
            EngineerReceipt.from_dict(payload)
        with self.assertRaises(EngineerEnvelopeError):
            EngineerReceipt.issue(
                batch_id="batch-1", child_id="child-1", envelope=envelope,
                status="needs_reconciliation", grade=grade,
            )

    def test_binary_grade_accepts_concrete_evidence_for_base_requirement(self):
        envelope = make_envelope(
            acceptance_rubric=(
                BinaryRubric(
                    "tool-success", "successful read", ("tool_success:read_file",),
                ),
            ),
            required_evidence=("tool_success:read_file",),
        )
        grade = BinaryGrade.from_envelope(
            envelope,
            (BinaryScore(
                "tool-success", 1,
                ("tool_success:read_file", "tool_success:read_file:call-3"),
            ),),
            "advisor",
        )
        self.assertEqual(grade.status, "accepted")

    def test_binary_grade_rejects_forged_concrete_evidence_for_concrete_requirement(self):
        envelope = make_envelope(
            acceptance_rubric=(
                BinaryRubric(
                    "tool-success", "successful read", ("tool_success:read_file",),
                ),
            ),
            required_evidence=("tool_success:read_file",),
        )
        grade = BinaryGrade.from_envelope(
            envelope,
            (BinaryScore("tool-success", 1, ("tool_success:read_file:forged",)),),
            "advisor",
        )
        self.assertNotEqual(grade.status, "accepted")

    def test_binary_grade_rejects_unscoped_concrete_evidence_for_base_requirement(self):
        envelope = make_envelope(
            acceptance_rubric=(
                BinaryRubric(
                    "tool-success", "successful read", ("tool_success",),
                ),
            ),
            required_evidence=("tool_success",),
        )
        grade = BinaryGrade.from_envelope(
            envelope,
            (BinaryScore("tool-success", 1, ("tool_success:forged",)),),
            "advisor",
        )
        self.assertNotEqual(grade.status, "accepted")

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
        envelope = make_envelope(prompt_profile=make_prompt_profile())
        request = engineer_subagent_request(envelope, max_turns=3, max_model_tokens=100)
        self.assertEqual(request.label, "task-A")
        self.assertEqual(request.role, "engineer")
        self.assertEqual(request.max_model_tokens, 100)
        self.assertIn("envelope_hash", request.metadata)
        self.assertNotIn("global_goal", request.metadata)
        task = json.loads(request.task)
        self.assertIsInstance(task, dict)
        self.assertEqual(set(task), {"engineer_envelope"})
        payload = task["engineer_envelope"]
        self.assertEqual(payload, envelope.to_dict())
        for field in (
                "task_id", "goal_id", "generation", "intent_slice",
                "tool_allowlist", "path_allowlist", "acceptance_rubric",
                "required_evidence", "report_schema", "envelope_hash",
                "prompt_profile"):
            self.assertIn(field, payload)
        self.assertEqual(payload["prompt_profile"], envelope.prompt_profile.to_dict())
        for forbidden in ("global_goal", "context_handoff", "raw_tool_output", "tool_output"):
            self.assertNotIn(forbidden, task)
            self.assertNotIn(forbidden, payload)

    def test_tool_allowlist_maps_to_existing_role_profile(self):
        profile = engineer_role_profile(make_envelope())
        self.assertEqual(profile.role, "engineer")
        self.assertEqual(profile.allowed_tools, frozenset({"read_file", "write_file"}))
        self.assertTrue(profile.omit_context)

    def test_tool_evidence_is_stable_and_never_claims_file_hash(self):
        envelope = make_envelope()
        call = ToolCall("call-1", "read_file", {"path": "workspace/artifact-A"})
        result = ToolResult("call-1", "read_file", "file contents")

        refs = tool_evidence_refs(envelope, call, result, "C:/work")

        self.assertEqual(refs, tool_evidence_refs(envelope, call, result, "C:/work"))
        self.assertIn("tool_success", refs)
        self.assertIn("tool_success:read_file", refs)
        self.assertIn("tool_success:read_file:call-1", refs)
        self.assertIn("tool_success:workspace/artifact-A", refs)
        self.assertIn("path_allowlist", refs)
        self.assertIn("path_allowlist:workspace/artifact-A", refs)
        self.assertIn("tool_output_sha256", refs)
        self.assertIn("tool_output_sha256:call-1", refs)
        self.assertTrue(any(ref.startswith("tool_output_sha256:call-1:") for ref in refs))
        self.assertIn("tool_output_sha256:workspace/artifact-A", refs)
        self.assertFalse(any("file_sha256" in ref for ref in refs))

    def test_concrete_path_allowlist_evidence_satisfies_binary_grade(self):
        envelope = make_envelope(acceptance_rubric=(BinaryRubric(
            "authorized-path", "successful tool used the authorized path",
            ("path_allowlist:workspace/artifact-A",),
        ),), required_evidence=("path_allowlist:workspace/artifact-A",))
        call = ToolCall("call-path-grade", "read_file", {
            "path": "workspace/artifact-A",
        })
        result = ToolResult("call-path-grade", "read_file", "file contents")

        grade = binary_grade_from_tool_result(envelope, call, result, "C:/work")

        self.assertEqual(grade.status, "accepted")

    def test_concrete_path_allowlist_evidence_is_absent_for_unauthorized_path(self):
        envelope = make_envelope(acceptance_rubric=(BinaryRubric(
            "authorized-path", "successful tool used the authorized path",
            ("path_allowlist:workspace/other.txt",),
        ),), required_evidence=("path_allowlist:workspace/other.txt",))
        call = ToolCall("call-path-denied", "read_file", {
            "path": "workspace/other.txt",
        })
        result = ToolResult("call-path-denied", "read_file", "denied",
                            status="failed", error="denied")

        refs = tool_evidence_refs(envelope, call, result, "C:/work")

        self.assertNotIn("path_allowlist:workspace/other.txt", refs)

    def test_tool_output_path_alias_requires_authorized_path(self):
        envelope = make_envelope()
        call = ToolCall("call-alias", "read_file", {"path": "workspace/other.txt"})
        result = ToolResult("call-alias", "read_file", "untrusted contents")

        refs = tool_evidence_refs(envelope, call, result, "C:/work")

        self.assertNotIn("tool_output_sha256:workspace/other.txt", refs)
        self.assertEqual(refs, ())

    def test_tool_output_path_alias_satisfies_strict_required_evidence(self):
        envelope = make_envelope(
            acceptance_rubric=(BinaryRubric(
                "path-output", "authorized read has a path-bound output digest",
                ("tool_output_sha256:workspace/artifact-A",),
            ),),
            required_evidence=("tool_output_sha256:workspace/artifact-A",),
        )
        call = ToolCall("call-alias-grade", "read_file", {
            "path": "workspace/artifact-A",
        })
        result = ToolResult("call-alias-grade", "read_file", "file contents")

        grade = binary_grade_from_tool_result(envelope, call, result, "C:/work")

        self.assertEqual(grade.status, "accepted")

    def test_tool_output_model_alias_is_deterministic_and_path_bound(self):
        envelope = make_envelope(
            acceptance_rubric=(BinaryRubric(
                "model-output", "authorized read output is present",
                ("tool_output_sha256:read_file_output_artifact-A",),
            ),),
            required_evidence=("tool_output_sha256:read_file_output_artifact-A",),
        )
        call = ToolCall(
            "call-model-alias", "read_file", {"path": "workspace/artifact-A"})
        result = ToolResult("call-model-alias", "read_file", "file contents")
        refs = tool_evidence_refs(envelope, call, result, "C:/work")
        self.assertIn(
            "tool_output_sha256:read_file_output_artifact-A", refs)
        grade = binary_grade_from_tool_result(envelope, call, result, "C:/work")
        self.assertEqual(grade.status, "accepted")

    def test_tool_output_model_alias_is_not_emitted_for_unsafe_stem(self):
        path = "workspace/artifact A"
        intent = replace(
            make_intent(), authorization_scope=(path,), intent_hash="")
        envelope = make_envelope(
            intent_slice=intent,
            path_allowlist=(path,),
        )
        call = ToolCall(
            "call-unsafe-alias", "read_file", {"path": path})
        result = ToolResult("call-unsafe-alias", "read_file", "file contents")
        refs = tool_evidence_refs(envelope, call, result, "C:/work")
        self.assertNotIn(
            "tool_output_sha256:read_file_output_artifact A", refs)

    def test_failed_or_out_of_scope_tool_has_no_success_or_path_evidence(self):
        envelope = make_envelope()
        call = ToolCall("call-2", "read_file", {"path": "workspace/other.txt"})
        result = ToolResult("call-2", "read_file", "denied", status="failed", error="denied")

        refs = tool_evidence_refs(envelope, call, result, "C:/work")

        self.assertNotIn("tool_success", refs)
        self.assertNotIn("path_allowlist", refs)
        self.assertNotIn("tool_output_sha256", refs)

    def test_tool_outside_allowlist_has_no_positive_evidence(self):
        envelope = make_envelope()
        call = ToolCall("call-allowlist", "browser", {})
        result = ToolResult("call-allowlist", "browser", "completed")

        refs = tool_evidence_refs(envelope, call, result, "C:/work")

        self.assertEqual(refs, ())

    def test_successful_out_of_scope_path_has_no_positive_evidence(self):
        envelope = make_envelope()
        call = ToolCall("call-path", "read_file", {"path": "workspace/other.txt"})
        result = ToolResult("call-path", "read_file", "untrusted contents")

        refs = tool_evidence_refs(envelope, call, result, "C:/work")

        self.assertEqual(refs, ())
        grade = binary_grade_from_tool_result(
            make_envelope(acceptance_rubric=(
                BinaryRubric("success", "allowlisted successful read", ("tool_success",)),
            ), required_evidence=("tool_success",)),
            call, result, "C:/work",
        )
        self.assertEqual(grade.status, "rejected")

    def test_deterministic_grade_uses_only_direct_tool_evidence(self):
        envelope = make_envelope(acceptance_rubric=(
            BinaryRubric(
                "tool-proof", "successful allowlisted read has a response digest",
                ("path_allowlist", "tool_output_sha256", "tool_success"),
            ),
        ), required_evidence=("path_allowlist", "tool_output_sha256", "tool_success"))
        call = ToolCall("call-3", "read_file", {"path": "workspace/artifact-A"})
        result = ToolResult("call-3", "read_file", "file contents")

        grade = binary_grade_from_tool_result(envelope, call, result, "C:/work")

        self.assertEqual(grade.authority, "automated_check")
        self.assertEqual(grade.status, "accepted")

        file_hash_envelope = make_envelope(acceptance_rubric=(
            BinaryRubric("file", "independent file hash", ("file_sha256",)),
        ), required_evidence=("file_sha256",))
        rejected = binary_grade_from_tool_result(
            file_hash_envelope, call, result, "C:/work",
        )
        self.assertEqual(rejected.status, "rejected")

        concrete_envelope = make_envelope(acceptance_rubric=(
            BinaryRubric("call", "the exact successful call is observed",
                         ("tool_success:read_file:call-3",)),
        ), required_evidence=("tool_success:read_file:call-3",))
        concrete = binary_grade_from_tool_result(
            concrete_envelope, call, result, "C:/work",
        )
        self.assertEqual(concrete.status, "accepted")


if __name__ == "__main__":
    unittest.main()
