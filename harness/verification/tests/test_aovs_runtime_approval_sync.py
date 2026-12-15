from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.tools import SPECS
from harness.legacy_apps.brain.aovs.util import AppError, digest, dumps
from agent_runtime.storage_common import RuntimeStoreError


class AOVSRuntimeApprovalSyncTests(unittest.TestCase):
    def _pending_file_approval(self, workbench, call_id: str):
        project = workbench.store.create_project("approval sync fixture", "test", False)
        workbench.store.add_source(project["id"], "fixture", "evidence\n",
                                   "fixture:aovs-approval-sync")
        run = workbench.store.create_run(
            project["id"], "record approval in both ledgers", ["demo"],
            max_calls=1, max_budget=500000, max_seconds=60)
        profile = workbench.config.profile("demo")
        instructions, history, info = workbench.engine.context.build(run, profile, SPECS)
        arguments = {"path": "draft.txt", "content": "approved content\n",
                     "expected_sha": ""}
        arguments_json = json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))
        native = {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function", "function": {
                "name": "propose_file", "arguments": arguments_json}}]}
        checkpoint = {
            "instructions": instructions, "history": history,
            "profile_id": "demo", "profile": profile,
            "protocol": "mock", "fingerprint": "approval-fixture",
            "project_revision": info["project_revision"],
            "epoch_steps": 0, "epoch_id": "approval-sync-fixture",
            "runtime_mode": "core-v1",
            "pending": {"items": [native], "calls": [{
                "id": call_id, "name": "propose_file", "arguments": arguments_json}],
                "text": "", "results": [], "next": 0, "step": 0,
                "finish": "tool_calls", "runtime_core": True},
        }
        workbench.store.update_run(run["id"], checkpoint=checkpoint)
        return run, project, f"{run['id']}:0:{call_id}"

    def _start_waiting_approval(self, workbench, call_id: str):
        run, project, operation_id = self._pending_file_approval(workbench, call_id)
        workbench.engine.start(run["id"])
        waiting = workbench.engine.wait(run["id"], timeout=60)
        self.assertEqual(waiting["status"], "awaiting_approval", waiting["error"])
        approval = next(item for item in workbench.store.approvals(project["id"])
                        if item["operation_id"] == operation_id)
        return run, project, operation_id, approval

    def test_approved_domain_operation_is_recorded_before_resuming_aovs(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                run, _project, operation_id, approval = self._start_waiting_approval(
                    workbench, "call-approval-sync")
                decision = workbench.workspace.decide(approval["id"], True)
                self.assertEqual(decision["status"], "approved")

                workbench.engine.resume(run["id"])
                workbench.engine.wait(run["id"], timeout=60)

                invocations = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)
                self.assertEqual(len(invocations), 1)
                events = [event for event in workbench.runtime_store.list_events(
                    invocations[0]["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["payload"]["approval_id"], approval["id"])
                self.assertEqual(events[0]["payload"]["status"], "approved")
                self.assertEqual(events[0]["payload"]["result_sha256"],
                                 digest(dumps(decision["result"])))
                self.assertNotIn("result", events[0]["payload"])
                with workbench.runtime_store._lock:
                    runtime_run = workbench.runtime_store._db.execute(
                        "SELECT status FROM runs WHERE id=?",
                        (invocations[0]["run_id"],),
                    ).fetchone()
                self.assertEqual(runtime_run["status"], "completed")
                workbench.engine.core_bridge.receipt_committer.sync_pending_approvals(
                    run["id"], workbench.store.run(run["id"])["checkpoint"])
                events = [event for event in workbench.runtime_store.list_events(
                    invocations[0]["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
            finally:
                workbench.close()

    def test_approval_journal_failure_blocks_resume_and_retries_without_rewriting(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_record = workbench.runtime_store.record_domain_approval
            original_write = workbench.workspace._write
            writes = []
            fail_once = {"active": True}

            def fail_first_record(*args, **kwargs):
                if fail_once["active"]:
                    fail_once["active"] = False
                    raise RuntimeStoreError("injected approval event write failure")
                return original_record(*args, **kwargs)

            def count_write(*args, **kwargs):
                writes.append(args)
                return original_write(*args, **kwargs)

            try:
                run, _project, operation_id, approval = self._start_waiting_approval(
                    workbench, "call-approval-sync-retry")
                workbench.workspace._write = count_write
                decision = workbench.workspace.decide(approval["id"], True)
                self.assertEqual(decision["status"], "approved")
                self.assertEqual(len(writes), 1)

                workbench.runtime_store.record_domain_approval = fail_first_record
                with self.assertRaises(AppError) as raised:
                    workbench.engine.resume(run["id"])
                self.assertEqual(raised.exception.code, "runtime_approval_sync")
                self.assertEqual(workbench.store.run(run["id"])["status"], "paused")
                self.assertEqual(len(writes), 1)

                workbench.runtime_store.record_domain_approval = original_record
                workbench.engine.resume(run["id"])
                workbench.engine.wait(run["id"], timeout=60)
                workbench.engine.core_bridge.receipt_committer.sync_pending_approvals(
                    run["id"], workbench.store.run(run["id"])["checkpoint"])

                invocation = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)[0]
                events = [event for event in workbench.runtime_store.list_events(
                    invocation["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
                self.assertEqual(len(writes), 1)
            finally:
                workbench.runtime_store.record_domain_approval = original_record
                workbench.workspace._write = original_write
                workbench.close()

    def test_cancelled_aovs_approval_is_rejected_in_both_ledgers(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                run, _project, operation_id, approval = self._start_waiting_approval(
                    workbench, "call-approval-sync-cancel")

                workbench.engine.pause(run["id"], cancel=True)

                self.assertEqual(workbench.store.run(run["id"])["status"], "cancelled")
                invocation = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)[0]
                events = [event for event in workbench.runtime_store.list_events(
                    invocation["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["payload"]["approval_id"], approval["id"])
                self.assertEqual(events[0]["payload"]["status"], "rejected")
                self.assertNotIn("run_outcome", events[0]["payload"])

                workbench.engine.pause(run["id"], cancel=True)
                events = [event for event in workbench.runtime_store.list_events(
                    invocation["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
            finally:
                workbench.close()

    def test_approval_decision_remains_idempotent_if_aovs_run_is_cancelled_later(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                run, _project, operation_id, approval = self._start_waiting_approval(
                    workbench, "call-approval-later-cancel")
                decision = workbench.workspace.decide(approval["id"], True)
                checkpoint = workbench.store.run(run["id"])["checkpoint"]
                committer = workbench.engine.core_bridge.receipt_committer
                committer.sync_pending_approvals(run["id"], checkpoint)

                with workbench.store.transaction() as db:
                    db.execute("UPDATE runs SET status='cancelled' WHERE id=?", (run["id"],))
                committer.sync_pending_approvals(
                    run["id"], workbench.store.run(run["id"])["checkpoint"])

                invocation = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)[0]
                events = [event for event in workbench.runtime_store.list_events(
                    invocation["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["payload"]["status"], "approved")
                self.assertEqual(events[0]["payload"]["result_sha256"],
                                 digest(dumps(decision["result"])))
            finally:
                workbench.close()

    def test_cancel_approval_sync_failure_can_be_retried_idempotently(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_record = workbench.runtime_store.record_domain_approval
            fail_once = {"active": True}

            def fail_first_record(*args, **kwargs):
                if fail_once["active"]:
                    fail_once["active"] = False
                    raise RuntimeStoreError("injected cancellation journal failure")
                return original_record(*args, **kwargs)

            try:
                run, _project, operation_id, approval = self._start_waiting_approval(
                    workbench, "call-approval-cancel-retry")
                workbench.runtime_store.record_domain_approval = fail_first_record
                with self.assertRaises(AppError) as raised:
                    workbench.engine.pause(run["id"], cancel=True)
                self.assertEqual(raised.exception.code, "runtime_approval_sync")
                self.assertEqual(workbench.store.run(run["id"])["status"], "cancelled")

                workbench.runtime_store.record_domain_approval = original_record
                workbench.engine.pause(run["id"], cancel=True)
                invocation = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)[0]
                events = [event for event in workbench.runtime_store.list_events(
                    invocation["session_id"])
                    if event["kind"] == "domain_approval_resolved"]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]["payload"]["approval_id"], approval["id"])
                self.assertEqual(events[0]["payload"]["status"], "rejected")
                self.assertNotIn("run_outcome", events[0]["payload"])
            finally:
                workbench.runtime_store.record_domain_approval = original_record
                workbench.close()

    def test_rejected_and_failed_approval_outcomes_are_journaled(self):
        for accept, make_file_conflict, expected_status in (
                (False, False, "rejected"), (True, True, "failed")):
            with self.subTest(status=expected_status), tempfile.TemporaryDirectory() as temporary:
                workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
                try:
                    run, project, operation_id, approval = self._start_waiting_approval(
                        workbench, f"call-approval-{expected_status}")
                    if make_file_conflict:
                        target = workbench.workspace.root(project["id"]) / "draft.txt"
                        target.write_text("concurrent content\n", encoding="utf-8")
                    decision = workbench.workspace.decide(approval["id"], accept)
                    self.assertEqual(decision["status"], expected_status)
                    checkpoint = workbench.store.run(run["id"])["checkpoint"]
                    workbench.engine.core_bridge.receipt_committer.sync_pending_approvals(
                        run["id"], checkpoint)

                    invocation = workbench.runtime_store.domain_operation_invocations(
                        "research", operation_id)[0]
                    events = [event for event in workbench.runtime_store.list_events(
                        invocation["session_id"])
                        if event["kind"] == "domain_approval_resolved"]
                    self.assertEqual(len(events), 1)
                    self.assertEqual(events[0]["payload"]["status"], expected_status)
                    self.assertEqual(events[0]["payload"]["result_sha256"],
                                     digest(dumps(decision["result"])))
                finally:
                    workbench.close()


if __name__ == "__main__":
    unittest.main()
