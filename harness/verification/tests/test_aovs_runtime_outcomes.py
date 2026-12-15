from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.storage_common import RuntimeStoreError
from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.util import AppError, digest


class AOVSRuntimeOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temporary.name), lock=False,
                                   runtime_mode="core")
        self.project = self.workbench.store.create_project(
            "runtime outcome", "Keep report provenance.", False)
        self.source = self.workbench.store.add_source(
            self.project["id"], "fixture", "Evidence line one.\nEvidence line two.",
            "fixture:aovs-runtime-outcome")
        self.run = self.workbench.store.create_run(
            self.project["id"], "bind accepted report to runtime", ["demo"])
        self.workbench.store.update_run(
            self.run["id"], status="running", checkpoint={"runtime_mode": "core-v1"})
        self.workbench.store.read_source(
            self.project["id"], self.source["id"], 1, 2, self.run["id"])
        self.report = f"Conclusion with evidence [{self.source['id']}:L1-L2]"
        self.workbench.store.submit_report(
            self.run["id"], "Outcome report", self.report,
            self.workbench.store.project(self.project["id"])["revision"],
        )
        self.workbench.store.update_run(self.run["id"], status="needs_review")

    def tearDown(self):
        self.workbench.close()
        self.temporary.cleanup()

    def test_report_draft_and_acceptance_are_mirrored_with_artifact_hashes(self):
        outcome = self.workbench.engine.accept_report(self.run["id"])

        self.assertEqual(outcome["status"], "accepted")
        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        self.assertEqual([event["kind"] for event in events], [
            "report_draft", "domain_outcome", "human_accept", "domain_outcome",
        ])
        report_hash = digest(self.report)
        accepted = next(event["payload"] for event in events
                        if event["kind"] == "human_accept")
        self.assertTrue(accepted["accepted"])
        self.assertEqual(accepted["report_sha256"], report_hash)
        self.assertTrue(accepted["verification_sha256"])
        self.assertIn("不等同于机器证明", accepted["note"])
        domain_outcomes = [event["payload"]["outcome"] for event in events
                           if event["kind"] == "domain_outcome"]
        self.assertEqual([item["status"] for item in domain_outcomes],
                         ["needs_review", "accepted"])
        self.assertEqual(domain_outcomes[-1]["authority"], "human")
        self.assertIn("report-sha256:" + report_hash,
                      domain_outcomes[-1]["evidence_refs"])
        self.assertEqual(len(self.workbench.engine.sync_domain_outcomes(self.run["id"])), 4)

    def test_startup_replays_missing_report_events_after_cross_database_crash(self):
        self.workbench.store.accept_report(self.run["id"])
        self.assertEqual(self.workbench.runtime_store.list_domain_events(
            "research", self.run["id"]), [])
        directory = Path(self.temporary.name)
        self.workbench.close()

        self.workbench = Workbench(directory, lock=False, runtime_mode="core")

        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        self.assertEqual([event["kind"] for event in events],
                         ["report_draft", "domain_outcome",
                          "human_accept", "domain_outcome"])
        accepted = next(event["payload"] for event in events
                        if event["kind"] == "human_accept")
        self.assertTrue(accepted["accepted"])

    def test_legacy_report_events_do_not_claim_artifact_hashes(self):
        self.workbench.store.accept_report(self.run["id"])
        with self.workbench.store.transaction() as db:
            db.execute("UPDATE events SET data=? WHERE run_id=? AND kind='report_draft'",
                       ('{"title":"legacy report"}', self.run["id"]))
            db.execute("UPDATE events SET data=? WHERE run_id=? AND kind='human_accept'",
                       ('{"note":"legacy acceptance"}', self.run["id"]))

        self.workbench.engine.sync_domain_outcomes(self.run["id"])

        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        accepted = next(event["payload"] for event in events
                        if event["kind"] == "human_accept")
        self.assertTrue(accepted["accepted"])
        self.assertIsNone(accepted["report_sha256"])
        self.assertFalse(accepted["artifact_identity_complete"])
        generic = next(event["payload"]["outcome"] for event in events
                       if event["kind"] == "domain_outcome"
                       and event["payload"]["outcome"]["status"] == "accepted")
        accepted_id = next(event["source_event_id"] for event in events
                           if event["kind"] == "human_accept")
        self.assertEqual(generic["evidence_refs"],
                         [f"research-event:{accepted_id}"])

    def test_upgrade_adds_generic_outcomes_without_rewriting_legacy_mirrors(self):
        self.workbench.store.accept_report(self.run["id"])
        sync = self.workbench.engine.core_bridge.outcome_sync
        legacy_events = self.workbench.store.events(self.run["id"])
        for event in legacy_events:
            if event["kind"] in sync.EVENT_KINDS:
                self.workbench.runtime_store.record_domain_event(
                    **sync._normalize(self.run["id"], event))

        self.workbench.engine.sync_domain_outcomes(self.run["id"])

        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        self.assertEqual([event["kind"] for event in events], [
            "report_draft", "human_accept", "domain_outcome", "domain_outcome",
        ])
        outcomes = [event["payload"]["outcome"] for event in events
                    if event["kind"] == "domain_outcome"]
        self.assertEqual([item["status"] for item in outcomes],
                         ["needs_review", "accepted"])

    def test_acceptance_sync_recovers_missing_event_after_domain_commit(self):
        original = self.workbench.runtime_store.record_domain_event
        fail_once = {"value": True}

        def fail_before_acceptance_record(domain, domain_run_id, source_event_id,
                                          kind, source_sha256, payload):
            if kind == "human_accept" and fail_once["value"]:
                fail_once["value"] = False
                raise RuntimeStoreError("injected shared journal failure")
            return original(domain, domain_run_id, source_event_id, kind,
                            source_sha256, payload)

        self.workbench.runtime_store.record_domain_event = fail_before_acceptance_record
        with self.assertRaises(AppError) as raised:
            self.workbench.engine.accept_report(self.run["id"])
        self.assertEqual(raised.exception.code, "runtime_outcome_sync")
        self.assertEqual(self.workbench.store.run(self.run["id"])["status"], "accepted")
        self.assertEqual([event["kind"] for event in
                          self.workbench.runtime_store.list_domain_events(
                              "research", self.run["id"])],
                         ["report_draft", "domain_outcome"])

        self.workbench.runtime_store.record_domain_event = original
        retried = self.workbench.engine.accept_report(self.run["id"])

        self.assertEqual(retried["status"], "accepted")
        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        self.assertEqual([event["kind"] for event in events],
                         ["report_draft", "domain_outcome",
                          "human_accept", "domain_outcome"])

    def test_acceptance_sync_is_idempotent_after_shared_commit_ack_is_lost(self):
        original = self.workbench.runtime_store.record_domain_event
        lost_ack = {"value": True}

        def commit_then_fail_once(domain, domain_run_id, source_event_id,
                                  kind, source_sha256, payload):
            event = original(domain, domain_run_id, source_event_id, kind,
                             source_sha256, payload)
            if kind == "human_accept" and lost_ack["value"]:
                lost_ack["value"] = False
                raise RuntimeStoreError("injected lost acknowledgement")
            return event

        self.workbench.runtime_store.record_domain_event = commit_then_fail_once
        with self.assertRaises(AppError):
            self.workbench.engine.accept_report(self.run["id"])
        self.workbench.runtime_store.record_domain_event = original

        retried = self.workbench.engine.accept_report(self.run["id"])

        self.assertEqual(retried["status"], "accepted")
        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        self.assertEqual([event["kind"] for event in events],
                         ["report_draft", "domain_outcome",
                          "human_accept", "domain_outcome"])

    def test_reconciliation_events_mirror_recovery_state_without_free_text(self):
        self.workbench.store.update_run(self.run["id"], status="needs_reconciliation")
        self.workbench.store.event(self.run["id"], "needs_reconciliation", {
            "operation_id": "op-1", "message": "private error detail",
            "note": "private recovery note",
        })
        self.workbench.store.update_run(self.run["id"], status="paused")
        self.workbench.store.event(self.run["id"], "operation_reconciled", {
            "operation_id": "op-1", "name": "submit", "stage": "main",
            "human_reported_outcome": "completed", "evidence": "private evidence",
            "authoritative_receipt": False, "remaining_operations": 0,
            "aborted_call_count": 2, "aborted_calls": [{"name": "private tool"}],
            "note": "private reconciliation note",
        })

        self.workbench.engine.sync_domain_outcomes(self.run["id"])

        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        mirrored = [event for event in events if event["kind"] in {
            "needs_reconciliation", "operation_reconciled",
        }]
        self.assertEqual([event["kind"] for event in mirrored], [
            "needs_reconciliation", "operation_reconciled",
        ])
        self.assertEqual(mirrored[0]["payload"]["run_state"], "needs_reconciliation")
        self.assertEqual(mirrored[1]["payload"]["run_state"], "paused")
        self.assertEqual(mirrored[1]["payload"]["human_reported_outcome"], "completed")
        self.assertEqual(mirrored[1]["payload"]["aborted_call_count"], 2)
        domain_outcome = [event["payload"]["outcome"] for event in events
                          if event["kind"] == "domain_outcome"][-1]
        self.assertEqual(domain_outcome["status"], "not_evaluated")
        serialized = str(mirrored)
        for private_text in ("private error detail", "private recovery note",
                             "private evidence", "private tool",
                             "private reconciliation note"):
            self.assertNotIn(private_text, serialized)

    def test_reconcile_mirrors_the_event_before_returning(self):
        self.workbench.store.update_run(self.run["id"], status="needs_reconciliation")

        def reconcile_operation(run_id, operation_id, outcome, evidence, confirmed):
            self.workbench.store.update_run(run_id, status="paused")
            self.workbench.store.event(run_id, "operation_reconciled", {
                "operation_id": operation_id, "stage": "main",
                "human_reported_outcome": outcome, "evidence": evidence,
                "authoritative_receipt": False, "remaining_operations": 0,
                "aborted_call_count": 0,
            })
            return self.workbench.store.run(run_id)

        self.workbench.store.reconcile_operation = reconcile_operation
        self.workbench.store.operation_snapshot = lambda operation_id: {
            "id": operation_id,
        }
        self.workbench.engine.core_bridge.receipt_committer.acknowledge_reconciled_operation = (
            lambda run_id, receipt: None
        )

        result = self.workbench.engine.reconcile(
            self.run["id"], "op-2", "not_executed", "private proof", True,
        )

        self.assertEqual(result["status"], "paused")
        events = self.workbench.runtime_store.list_domain_events("research", self.run["id"])
        reconciled = [event for event in events if event["kind"] == "operation_reconciled"]
        self.assertEqual(len(reconciled), 1)
        self.assertEqual(reconciled[0]["payload"]["human_reported_outcome"], "not_executed")
        self.assertNotIn("private proof", str(reconciled[0]["payload"]))
        domain_outcome = [event["payload"]["outcome"] for event in events
                          if event["kind"] == "domain_outcome"][-1]
        self.assertEqual(domain_outcome["status"], "not_evaluated")

    def test_startup_replays_reconciliation_events_without_a_report(self):
        run = self.workbench.store.create_run(
            self.project["id"], "recover without a report", ["demo"],
        )
        self.workbench.store.update_run(
            run["id"], status="needs_reconciliation",
            checkpoint={"runtime_mode": "core-v1"},
        )
        self.workbench.store.event(run["id"], "needs_reconciliation", {
            "operation_id": "op-startup", "message": "private startup detail",
        })
        original = self.workbench.runtime_store.record_domain_event

        def fail_reconciliation_mirror(domain, domain_run_id, source_event_id,
                                        kind, source_sha256, payload):
            if kind == "needs_reconciliation":
                raise RuntimeStoreError("injected shared journal failure")
            return original(domain, domain_run_id, source_event_id, kind,
                            source_sha256, payload)

        self.workbench.runtime_store.record_domain_event = fail_reconciliation_mirror
        with self.assertRaises(AppError) as raised:
            self.workbench.engine.sync_domain_outcomes(run["id"])
        self.assertEqual(raised.exception.code, "runtime_outcome_sync")
        self.workbench.runtime_store.record_domain_event = original
        directory = Path(self.temporary.name)
        self.workbench.close()

        self.workbench = Workbench(directory, lock=False, runtime_mode="core")

        events = self.workbench.runtime_store.list_domain_events("research", run["id"])
        self.assertEqual([event["kind"] for event in events],
                         ["needs_reconciliation", "domain_outcome"])
        self.assertNotIn("private startup detail", str(events[0]["payload"]))
        self.assertEqual(events[1]["payload"]["outcome"]["status"],
                         "needs_reconciliation")
