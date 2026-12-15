from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from agent_runtime.contracts import ModelResponse, SessionSpec, ToolCall, ToolResult
from agent_runtime.domains.ctf_journal import CTFRunJournal
from agent_runtime.domains.ctf_reconciliation import (
    CTFReconciliationError, CTFReconciliationService, read_submission_history,
)
from agent_runtime.domains.ctf_gateway_reconciliation import (
    gateway_domain_outcome, reconcile_gateway_submissions,
)
from agent_runtime.state import RuntimeState
from agent_runtime.storage import SQLiteRuntimeStore
from agent_runtime.tools import TOOL_SPECS


class CTFReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.call = ToolCall("call-1", "submit_flag", {
            "question_id": "flag", "flag": "FLAG{candidate}",
        })
        self._create_environment([self.call])

    def _create_environment(self, calls: list[ToolCall]):
        self.work = Path(self.temp.name)
        self.database = self.work / "runtime.sqlite3"
        self.checkpoint = self.work / "runtime_state.json"
        (self.work / "task.json").write_text(json.dumps({
            "challenge": {"id": "C1"}, "questions": [{"id": "flag"}],
        }), encoding="utf-8")
        spec = SessionSpec(
            domain="ctf", workspace=str(self.work.resolve()),
            model_config_id="fixture:model", model_config_fingerprint="a" * 64,
            policy_version="ctf-test-policy-v1",
            capabilities=tuple(sorted({capability for tool in TOOL_SPECS.values()
                                       for capability in tool.capabilities})),
            config_version="ctf-test-v1", execution_profile="local",
        )
        self.metadata = {
            **spec.to_dict(), "runtime": "core-v1", "schema_version": 3,
            "challenge_id": "C1", "target_instance": "i1",
            "tool_names": sorted(TOOL_SPECS),
        }
        self.state = RuntimeState(
            challenge_id="C1", runtime="core", request_attempts=1,
            budget_accounting_version=1,
        )
        self.journal = CTFRunJournal.open(
            self.database, self.state, self.checkpoint, self.metadata,
            [{"role": "system", "content": "CTF instructions"}], prior_work=False,
        )
        self._record_unknown_batch(calls, calls[0].id)
        self.journal.close()
        self.service = CTFReconciliationService(self.work)

    def tearDown(self):
        self.temp.cleanup()

    def _record_unknown_batch(self, calls: list[ToolCall], unknown_call_id: str):
        run_id = "run-1"
        self.journal.store.begin_run(
            self.journal.session_id, run_id, [{"role": "user", "content": "submit"}])
        self.journal.store.commit_model_response(
            self.journal.session_id, run_id, "turn-1",
            ModelResponse(text="submit", tool_calls=tuple(calls),
                          history_items=({"role": "assistant", "content": "submit"},)),
        )
        self.journal.store.start_tool_calls(run_id, calls)
        results = [ToolResult(
            call.id, call.name,
            "submission outcome unknown" if call.id == unknown_call_id else "read complete",
            "failed" if call.id == unknown_call_id else "completed",
            "read timed out" if call.id == unknown_call_id else "",
            call.id == unknown_call_id,
        ) for call in calls]
        for result in results:
            self.journal.store.finish_tool_call(run_id, result)
        self.journal.store.commit_tool_results(
            self.journal.session_id, run_id, results,
            [{"role": "user", "content": "tool results"}],
        )
        self.journal.store.finish_run(self.journal.session_id, run_id, "completed", {})
        self.journal.mark_results_applied(run_id, [result.call_id for result in results])

    def test_list_reports_ids_without_disclosing_candidate_answer(self):
        pending = self.service.list_pending()

        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["call_id"], "call-1")
        self.assertEqual(pending[0]["question_id"], "flag")
        self.assertEqual(len(pending[0]["answer_sha256"]), 64)
        self.assertNotIn("FLAG{candidate}", json.dumps(pending))

    def test_ctf_acceptance_requires_every_host_verified_question_receipt(self):
        meta = {"questions": [{"id": "flag"}, {"id": "part2"}]}
        result = {
            "verification_source": "launcher_platform", "fully_solved": True,
            "solved": ["flag", "part2"],
            "platform_verification": {
                "flag": {"correct": True}, "part2": {"correct": True},
            },
            "answers": {"flag": "FLAG{secret}", "part2": "answer"},
        }

        outcome = gateway_domain_outcome("job-42", meta, result, {"solved": True})

        self.assertEqual(outcome.status, "accepted")
        self.assertEqual(outcome.authority, "host_receipt")
        self.assertIn("ctfy-question-receipt:flag", outcome.evidence_refs)
        self.assertIn("ctfy-question-receipt:part2", outcome.evidence_refs)
        self.assertNotIn("FLAG{secret}", json.dumps(outcome.to_dict()))

    def test_ctf_solver_claim_cannot_replace_a_missing_platform_receipt(self):
        meta = {"questions": [{"id": "flag"}, {"id": "part2"}]}
        result = {
            "verification_source": "launcher_platform", "fully_solved": True,
            "solved": ["flag", "part2"],
            "platform_verification": {"flag": {"correct": True}},
        }

        with self.assertRaisesRegex(CTFReconciliationError, "lacks a correct host receipt"):
            gateway_domain_outcome("job-42", meta, result, {"solved": True})

    def test_unsolved_ctf_job_remains_unaccepted(self):
        outcome = gateway_domain_outcome(
            "job-43", {}, {"fully_solved": True}, {"solved": False},
        )

        self.assertEqual(outcome.status, "not_evaluated")
        self.assertNotEqual(outcome.authority, "host_receipt")

    def test_checkpoint_only_unknown_operation_blocks_history_reconciliation(self):
        state = json.loads(self.checkpoint.read_text(encoding="utf-8"))
        state["pending_reconciliation"] = [{"run_id": "run-missing", "call_id": "call-missing"}]
        self.checkpoint.write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaisesRegex(CTFReconciliationError, "missing from SQLite"):
            self.service.list_pending()

    def test_pending_listing_repairs_checkpoint_after_authoritative_database_commit(self):
        store = SQLiteRuntimeStore(self.database)
        try:
            store.reconcile_tool_call(
                self.state.runtime_journal_session_id, "run-1", "call-1", "completed",
                "platform receipt recorded", True, "ctfy-platform-api",
                platform_receipt={
                    "source": "ctfy_submissions_api", "record_id": "submission-1",
                    "challenge_id": "C1", "question_id": "flag",
                    "answer_sha256": "b" * 64,
                    "submitted_at": datetime.now(timezone.utc).isoformat(), "correct": True,
                },
            )
        finally:
            store.close()

        self.assertEqual(self.service.list_pending(), [])
        saved = RuntimeState.from_dict(json.loads(self.checkpoint.read_text(encoding="utf-8")))
        self.assertEqual(saved.pending_reconciliation, [])
        self.assertEqual(saved.stop_reason, "manual_reconciliation_recorded")

    def test_unconfirmed_report_is_rejected_without_mutation(self):
        with self.assertRaisesRegex(CTFReconciliationError, "confirm-not-executed"):
            self.service.mark_not_executed(
                "run-1", "call-1", "gateway logs show no request", "operator",
                confirmed=False,
            )

        self.assertEqual(len(self.service.list_pending()), 1)

    def test_confirmed_non_execution_is_audited_without_replaying_or_claiming_success(self):
        result = self.service.mark_not_executed(
            "run-1", "call-1", "gateway logs show no request was accepted", "operator",
            confirmed=True,
        )

        self.assertFalse(result["authoritative_receipt"])
        self.assertFalse(result["automatic_replay"])
        self.assertEqual(result["checkpoint_stop_reason"], "manual_reconciliation_recorded")
        saved = RuntimeState.from_dict(json.loads(self.checkpoint.read_text(encoding="utf-8")))
        self.assertEqual(saved.pending_reconciliation, [])
        self.assertEqual(saved.stop_reason, "manual_reconciliation_recorded")

        journal = CTFRunJournal.open(
            self.database, saved, self.checkpoint, self.metadata, [], prior_work=True)
        try:
            invocation = journal.applied_tool_invocations()[0]
            self.assertEqual(invocation["state"], "reconciled_result_committed")
            self.assertFalse(invocation["result"]["authoritative_receipt"])
            self.assertEqual(invocation["result"]["status"], "not_executed")
            self.assertNotIn("✅ CORRECT", invocation["result"]["output"])
            self.assertTrue(any("status=not_executed" in message.get("content", "")
                                for message in journal.messages))
        finally:
            journal.close()

    def test_retry_after_checkpoint_gap_is_idempotent(self):
        store = SQLiteRuntimeStore(self.database)
        try:
            store.reconcile_tool_call(
                self.state.runtime_journal_session_id, "run-1", "call-1",
                "not_executed", "gateway logs show no request was accepted", True,
                "operator",
            )
        finally:
            store.close()

        result = self.service.mark_not_executed(
            "run-1", "call-1", "gateway logs show no request was accepted", "operator",
            confirmed=True,
        )

        self.assertTrue(result["idempotent"])
        events = SQLiteRuntimeStore(self.database)
        try:
            markers = [event for event in events.list_events(self.state.runtime_journal_session_id)
                       if event["kind"] == CTFRunJournal.RESULTS_APPLIED_EVENT]
        finally:
            events.close()
        self.assertEqual(len(markers), 2)
        self.assertEqual(set(markers[-1]["payload"]["supersedes_sha256"]), {"call-1"})

    def test_platform_history_receipt_can_resolve_a_correct_submission(self):
        record = {
            "id": "submission-1", "challenge_id": "C1", "question_id": "flag",
            "claimed_flag": "FLAG{candidate}", "correct": True,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }

        resolved = self.service.reconcile_platform_submission("run-1", "call-1", [record])
        repeated = self.service.reconcile_platform_submission("run-1", "call-1", [record])

        self.assertTrue(resolved["platform_receipt"]["correct"])
        self.assertEqual(resolved["platform_receipt"]["source"], "ctfy_submissions_api")
        self.assertFalse(resolved["automatic_replay"])
        self.assertTrue(repeated["idempotent"])
        saved = RuntimeState.from_dict(json.loads(self.checkpoint.read_text(encoding="utf-8")))
        journal = CTFRunJournal.open(
            self.database, saved, self.checkpoint, self.metadata, [], prior_work=True)
        try:
            invocation = journal.applied_tool_invocations()[0]
            self.assertEqual(invocation["result"]["output"].split(" ")[0], "✅")
            self.assertTrue(invocation["result"]["authoritative_receipt"])
            self.assertEqual(invocation["result"]["platform_receipt"]["record_id"],
                             "submission-1")
        finally:
            journal.close()

    def test_old_wrong_submission_does_not_resolve_a_later_unknown_attempt(self):
        old_time = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat()
        record = {
            "id": "submission-old", "challenge_id": "C1", "question_id": "flag",
            "claimed_flag": "FLAG{candidate}", "correct": False,
            "submitted_at": old_time,
        }

        with self.assertRaisesRegex(CTFReconciliationError, "remains unresolved"):
            self.service.reconcile_platform_submission("run-1", "call-1", [record])

        self.assertEqual(len(self.service.list_pending()), 1)

    def test_current_wrong_platform_receipt_is_recorded_as_rejected_not_solved(self):
        recent_time = datetime.fromtimestamp(time.time() + 0.02, timezone.utc).isoformat()
        record = {
            "id": "submission-current", "challenge_id": "C1", "question_id": "flag",
            "claimed_flag": "FLAG{candidate}", "correct": False,
            "submitted_at": recent_time,
        }

        self.service.reconcile_platform_submission("run-1", "call-1", [record])

        saved = RuntimeState.from_dict(json.loads(self.checkpoint.read_text(encoding="utf-8")))
        journal = CTFRunJournal.open(
            self.database, saved, self.checkpoint, self.metadata, [], prior_work=True)
        try:
            invocation = journal.applied_tool_invocations()[0]
            self.assertEqual(invocation["result"]["status"], "failed")
            self.assertTrue(invocation["result"]["authoritative_receipt"])
            self.assertTrue(invocation["result"]["output"].startswith("❌ WRONG"))
        finally:
            journal.close()

    def test_platform_history_without_question_id_cannot_resolve_multi_question_task(self):
        (self.work / "task.json").write_text(json.dumps({
            "challenge": {"id": "C1"},
            "questions": [{"id": "flag"}, {"id": "proof"}],
        }), encoding="utf-8")
        record = {
            "id": "submission-1", "challenge_id": "C1",
            "claimed_flag": "FLAG{candidate}", "correct": True,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }

        with self.assertRaisesRegex(CTFReconciliationError, "remains unresolved"):
            self.service.reconcile_platform_submission("run-1", "call-1", [record])

    def test_partial_multitool_batch_fails_closed(self):
        self.temp.cleanup()
        self.temp = tempfile.TemporaryDirectory()
        self.call = ToolCall("call-1", "submit_flag", {
            "question_id": "flag", "flag": "FLAG{candidate}",
        })
        second = ToolCall("call-2", "read_file", {"path": "notes.txt"}, ordinal=1)
        self._create_environment([self.call, second])

        with self.assertRaisesRegex(CTFReconciliationError, "multi-tool"):
            self.service.mark_not_executed(
                "run-1", "call-1", "no request was accepted", "operator", confirmed=True,
            )

        self.assertEqual(len(self.service.list_pending()), 1)

    def test_platform_query_is_bounded_and_paginates(self):
        offsets = []

        def fetch(challenge_id, *, limit, offset):
            offsets.append((challenge_id, limit, offset))
            if offset == 0:
                return {"items": [{"id": str(index)} for index in range(limit)]}
            return {"submissions": []}

        records = read_submission_history(fetch, "C1")

        self.assertEqual(len(records), 100)
        self.assertEqual(offsets, [("C1", 100, 0), ("C1", 100, 100)])

    def test_gateway_reconciliation_records_verified_receipt_before_clearing_unknown_call(self):
        record = {
            "id": "submission-gateway", "challenge_id": "C1", "question_id": "flag",
            "claimed_flag": "FLAG{candidate}", "correct": True,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        receipt_path = self.work / ".verified" / "job-test.json"
        report = reconcile_gateway_submissions(
            self.work, receipt_path, "C1", {"flag"},
            lambda _challenge, **_page: {"items": [record]},
        )

        self.assertEqual(report["state"], "clear")
        self.assertEqual(report["reconciled"][0]["record_id"], "submission-gateway")
        self.assertEqual(self.service.list_pending(), [])
        verified = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(verified["answers"], {"flag": "FLAG{candidate}"})
        self.assertTrue(verified["fully_solved"])

    def test_gateway_receipt_write_failure_leaves_unknown_call_pending(self):
        record = {
            "id": "submission-gateway", "challenge_id": "C1", "question_id": "flag",
            "claimed_flag": "FLAG{candidate}", "correct": True,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        receipt_path = self.work / ".verified" / "job-test.json"

        with patch("agent_runtime.domains.ctf_gateway_reconciliation.record_submission",
                   side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                reconcile_gateway_submissions(
                    self.work, receipt_path, "C1", {"flag"},
                    lambda _challenge, **_page: {"items": [record]},
                )

        self.assertEqual(len(self.service.list_pending()), 1)


if __name__ == "__main__":
    unittest.main()
