"""Validation tests for versioned runtime boundary contracts."""
from __future__ import annotations

import unittest

from oi_core.contracts import (DomainOutcome, ModelResponse, PromptProfile,
                               ProtocolError, RequestStatus, RunRequest,
                               SessionSpec, ToolCall)
from oi_core.errors import ModelResponseErrorKind
from oi_core.request_status import from_gateway_job, from_research_run, from_session_input


class ModelResponseErrorKindTests(unittest.TestCase):
    def test_goal_error_classifications_are_shared_contract_values(self):
        expected = {
            "MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER", "INCOMPLETE_REASONING",
            "TRANSPORT_ERROR", "MISSING_AUTHORIZATION", "AMBIGUOUS_REQUEST",
            "CAPABILITY_GAP", "FORMAT_ERROR", "UNKNOWN_ERROR",
        }

        self.assertEqual({item.value for item in ModelResponseErrorKind}, expected)
        self.assertEqual(ModelResponseErrorKind.CAPABILITY_GAP.value,
                         "CAPABILITY_GAP")


class PromptProfileTests(unittest.TestCase):
    def make_profile(self, **overrides):
        values = {
            "prompt_id": "ctf-solver",
            "prompt_version": "v3",
            "model_id": "model-x",
            "task_types": ("analysis", "solve"),
            "template_sha256": "a" * 64,
        }
        values.update(overrides)
        return PromptProfile(**values)

    def test_prompt_profile_round_trips_with_json_array_task_types(self):
        profile = self.make_profile()

        saved = profile.to_dict()
        restored = PromptProfile.from_dict(saved)

        self.assertEqual(restored, profile)
        self.assertEqual(saved["task_types"], ["analysis", "solve"])
        self.assertIsInstance(restored.task_types, tuple)

    def test_prompt_profile_rejects_empty_values_and_bad_task_types(self):
        for field in ("prompt_id", "prompt_version", "model_id", "template_sha256"):
            for value in ("", "   "):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ProtocolError):
                        self.make_profile(**{field: value})
        for task_types in ((), [], "analysis", None, [1],
                           ("analysis", ""), ("analysis", " ")):
            with self.subTest(task_types=task_types):
                value = self.make_profile().to_dict()
                value["task_types"] = task_types
                with self.assertRaises(ProtocolError):
                    PromptProfile.from_dict(value)

    def test_prompt_profile_rejects_unsorted_duplicate_and_invalid_sha256(self):
        for task_types in (("solve", "analysis"), ("analysis", "analysis")):
            with self.subTest(task_types=task_types):
                with self.assertRaises(ProtocolError):
                    self.make_profile(task_types=task_types)
        for template_sha256 in ("A" * 64, "g" * 64, "a" * 63):
            with self.subTest(template_sha256=template_sha256):
                with self.assertRaises(ProtocolError):
                    self.make_profile(template_sha256=template_sha256)

    def test_prompt_profile_records_applicability_and_runtime_reference(self):
        profile = self.make_profile(
            applicable_samples=("goal-engineer-basic", "goal-engineer-recovery"),
            runtime_config_ref="svip.engineer.v1",
        )
        saved = profile.to_dict()
        self.assertEqual(saved["applicable_samples"], [
            "goal-engineer-basic", "goal-engineer-recovery"
        ])
        self.assertEqual(saved["runtime_config_ref"], "svip.engineer.v1")
        self.assertEqual(PromptProfile.from_dict(saved), profile)

    def test_prompt_profile_rejects_unsorted_applicable_samples(self):
        with self.assertRaises(ProtocolError):
            self.make_profile(applicable_samples=("z", "a"))

    def test_prompt_profile_rejects_non_opaque_runtime_references(self):
        for runtime_config_ref in ("=SECRET", "C:/work/runtime", "prompt profile"):
            with self.subTest(runtime_config_ref=runtime_config_ref):
                with self.assertRaises(ProtocolError):
                    self.make_profile(runtime_config_ref=runtime_config_ref)

    def test_prompt_profile_is_publicly_exported(self):
        from oi_core import PromptProfile as PublicPromptProfile

        self.assertIs(PublicPromptProfile, PromptProfile)
        self.assertIn("PromptProfile", __import__("oi_core").__all__)


class SessionSpecTests(unittest.TestCase):
    def make_spec(self, **overrides):
        values = {
            "domain": "ctf",
            "workspace": "C:/work",
            "model_config_id": "model-x",
            "model_config_fingerprint": "a" * 64,
            "policy_version": "policy-3",
            "capabilities": ("filesystem.read", "shell.exec"),
            "config_version": "core-v1",
        }
        values.update(overrides)
        return SessionSpec(**values)

    def test_session_spec_round_trips_a_canonical_secret_free_snapshot(self):
        spec = self.make_spec(context_window_tokens=64000)

        saved = spec.to_dict()
        restored = SessionSpec.from_dict(saved)

        self.assertEqual(restored, spec)
        self.assertEqual(saved["capabilities"], ["filesystem.read", "shell.exec"])
        self.assertEqual(saved["contract_version"], 1)
        self.assertEqual(saved["context_window_tokens"], 64000)

    def test_session_spec_round_trips_a_nested_prompt_profile(self):
        profile = PromptProfile(
            prompt_id="ctf-solver", prompt_version="v3", model_id="model-x",
            task_types=("analysis", "solve"), template_sha256="b" * 64,
        )
        spec = self.make_spec(prompt_profile=profile)

        saved = spec.to_dict()
        restored = SessionSpec.from_dict(saved)

        self.assertEqual(restored, spec)
        self.assertEqual(saved["prompt_profile"], profile.to_dict())

    def test_session_spec_accepts_old_json_without_prompt_profile(self):
        saved = self.make_spec().to_dict()
        saved.pop("prompt_profile")

        restored = SessionSpec.from_dict(saved)

        self.assertIsNone(restored.prompt_profile)
        self.assertEqual(restored.contract_version, 1)

    def test_session_spec_rejects_noncanonical_capabilities(self):
        for capabilities in (("shell.exec", "filesystem.read"),
                             ("filesystem.read", "filesystem.read"),
                             ["filesystem.read"]):
            with self.subTest(capabilities=capabilities):
                with self.assertRaises(ProtocolError):
                    self.make_spec(capabilities=capabilities)

    def test_session_spec_rejects_bad_versions_profiles_and_fingerprints(self):
        for overrides in (
                {"contract_version": 2},
                {"execution_profile": "remote"},
                {"execution_profile": []},
                {"model_config_fingerprint": "not-a-digest"},
                {"context_window_tokens": 0},
                {"context_window_tokens": True},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ProtocolError):
                    self.make_spec(**overrides)

    def test_from_dict_rejects_missing_or_malformed_specification(self):
        with self.assertRaises(ProtocolError):
            SessionSpec.from_dict({"domain": "ctf"})
        with self.assertRaises(ProtocolError):
            SessionSpec.from_dict([])


class RunRequestTests(unittest.TestCase):
    def test_run_request_round_trips_idempotency_and_budget_fields(self):
        request = RunRequest(
            request_id="ui-req-7", session_id="session-1", operation="send",
            input_text="inspect the workspace", max_turns=8,
            max_request_attempts=12, max_model_tokens=64000, timeout_seconds=90,
        )

        self.assertEqual(RunRequest.from_dict(request.to_dict()), request)

    def test_run_request_rejects_invalid_identity_and_budgets(self):
        base = {"request_id": "req-1", "session_id": "s1", "operation": "send",
                "input_text": "run"}
        for update in (
                {"request_id": "bad id"},
                {"request_id": "x" * 129},
                {"operation": "unknown"},
                {"max_turns": -1},
                {"max_request_attempts": True},
                {"max_model_tokens": -1},
                {"timeout_seconds": 0},
                {"timeout_seconds": float("inf")},
                {"contract_version": 2},
        ):
            with self.subTest(update=update):
                with self.assertRaises(ProtocolError):
                    RunRequest(**(base | update))


class DomainOutcomeTests(unittest.TestCase):
    def test_outcome_round_trips_acceptance_and_evidence(self):
        outcome = DomainOutcome(
            domain="research", task_id="run-1", status="accepted",
            authority="human",
            evidence_refs=("research-event:42", "report-sha256:" + "a" * 64),
        )

        self.assertEqual(DomainOutcome.from_dict(outcome.to_dict()), outcome)

    def test_accepted_outcome_requires_independent_evidence_and_authority(self):
        base = {"domain": "programming", "task_id": "run-1", "status": "accepted",
                "authority": "automated_check",
                "evidence_refs": ("test-suite-sha256:" + "b" * 64,)}
        for update in (
                {"evidence_refs": ()},
                {"authority": "model"},
                {"status": "successful"},
                {"contract_version": 2},
        ):
            with self.subTest(update=update):
                with self.assertRaises(ProtocolError):
                    DomainOutcome(**(base | update))


class RequestStatusTests(unittest.TestCase):
    def outcome(self):
        return DomainOutcome(
            domain="ctf", task_id="job-1", status="accepted", authority="host_receipt",
            evidence_refs=("ctfy-receipt:fixture",),
        )

    def test_status_round_trips_with_and_without_a_domain_outcome(self):
        bare = RequestStatus(
            request_id="req-1", authority="runtime", owner_id="session-1", phase="pending",
        )
        accepted = RequestStatus(
            request_id="req-2", authority="gateway", owner_id="job-1", phase="done",
            domain_outcome=self.outcome(),
        )

        self.assertEqual(RequestStatus.from_dict(bare.to_dict()), bare)
        self.assertIsNone(bare.to_dict()["domain_outcome"])
        self.assertEqual(RequestStatus.from_dict(accepted.to_dict()), accepted)

    def test_status_rejects_missing_fields_and_incomplete_outcomes(self):
        complete = RequestStatus(
            request_id="req-1", authority="research", owner_id="run-1", phase="queued",
        ).to_dict()
        missing = dict(complete)
        missing.pop("phase")
        incomplete = dict(complete)
        incomplete["domain_outcome"] = {"status": "accepted"}

        with self.assertRaises(ProtocolError):
            RequestStatus.from_dict(missing)
        with self.assertRaises(ProtocolError):
            RequestStatus.from_dict(incomplete)
        with self.assertRaises(ProtocolError):
            RequestStatus(
                request_id="req-1", authority="model", owner_id="run-1", phase="queued",
            )

    def test_projections_keep_each_authority_and_existing_phase_name(self):
        session = from_session_input({
            "request_id": "req-1", "session_id": "session-1", "status": "consumed",
            "run_id": "run-9", "run_status": "completed",
        })
        pending = from_session_input({
            "request_id": "req-2", "session_id": "session-1", "status": "pending",
            "run_id": None, "run_status": None,
        })
        job = from_gateway_job("req-3", {
            "id": "job-1", "state": "queued",
            "request_fingerprints": {"req-3": "a" * 64},
            "domain_outcome": self.outcome().to_dict() | {"task_id": "job-1"},
        })
        research = from_research_run("req-4", {
            "id": "R1", "status": "queued", "request_id": "req-4",
        })

        self.assertEqual((session.authority, session.phase, session.run_id),
                         ("runtime", "completed", "run-9"))
        self.assertEqual(pending.phase, "pending")
        self.assertEqual(pending.run_id, "")
        self.assertEqual((job.authority, job.owner_id, job.phase, job.run_id),
                         ("gateway", "job-1", "queued", ""))
        self.assertEqual(job.domain_outcome.status, "accepted")
        self.assertEqual((research.authority, research.owner_id, research.phase, research.run_id),
                         ("research", "R1", "queued", ""))
        self.assertIsNone(research.domain_outcome)
        with self.assertRaises(ProtocolError):
            from_research_run("other", {"id": "R1", "status": "queued", "request_id": "req-4"})


class ModelResponseTests(unittest.TestCase):
    def test_blocked_response_cannot_contain_tool_calls(self):
        with self.assertRaises(ProtocolError):
            ModelResponse(tool_calls=(ToolCall("call-1", "write_file", {}),), blocked=True)

    def test_blocked_flag_must_be_boolean(self):
        with self.assertRaises(ProtocolError):
            ModelResponse(blocked="yes")


if __name__ == "__main__":
    unittest.main()
