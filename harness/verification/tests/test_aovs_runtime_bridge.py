from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_runtime.contracts import ToolCall, ToolResult
from agent_runtime.engine import AgentRuntime
from agent_runtime.storage_common import RuntimeStoreError
from harness.legacy_apps.brain.aovs.runtime_receipts import AOVSRuntimeReceiptCommitter
from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.tools import SPECS
from harness.legacy_apps.brain.aovs.util import AppError, digest


class AOVSRuntimeBridgeTests(unittest.TestCase):
    def test_aovs_does_not_reuse_legacy_session_without_context_window_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                project = workbench.store.create_project("legacy context fixture", "test", False)
                run = workbench.store.create_run(
                    project["id"], "resume the existing shared run", ["demo"],
                    max_calls=1, max_budget=500000, max_seconds=60,
                )
                profile = workbench.config.profile("demo")
                project_revision = workbench.store.project(project["id"])["revision"]
                session_id = workbench.engine.core_bridge._session_id(
                    run["id"], 0, profile, project_revision,
                )
                with workbench.runtime_store._transaction() as db:
                    row = db.execute("SELECT metadata_json FROM sessions WHERE id=?",
                                     (session_id,)).fetchone()
                    legacy_metadata = json.loads(row["metadata_json"])
                    legacy_metadata.pop("context_window_tokens", None)
                    db.execute("UPDATE sessions SET metadata_json=? WHERE id=?",
                               (json.dumps(legacy_metadata), session_id))

                resumed_id = workbench.engine.core_bridge._session_id(
                    run["id"], 0, profile, project_revision,
                )

                expected_window = profile["context_window"] - profile["context_safety_margin"]
                self.assertNotEqual(resumed_id, session_id)
                self.assertEqual(
                    workbench.runtime_store.get_session(resumed_id)["metadata"][
                        "context_window_tokens"],
                    expected_window,
                )
            finally:
                workbench.close()

    def _binding_fixture(self, *, pending_arguments=None, runtime_arguments=None,
                         ledger_arguments=None, ledger_result=None,
                         binding_state="result_committed"):
        call_id = "call-contract"
        operation_id = "run-contract:2:" + call_id
        arguments = {"plan": "keep provenance", "open_questions": "none"}
        pending_arguments = arguments if pending_arguments is None else pending_arguments
        runtime_arguments = arguments if runtime_arguments is None else runtime_arguments
        ledger_arguments = arguments if ledger_arguments is None else ledger_arguments
        output = '{"status":"updated"}'
        result = ToolResult(call_id, "update_plan", output, "executed")
        durable_result = ledger_result or {
            "call_id": call_id, "name": "update_plan", "status": "executed",
            "output": output, "error": "", "side_effect_unknown": False,
            "artifact_uri": "",
        }
        committer = AOVSRuntimeReceiptCommitter(None, SimpleNamespace(
            domain_operation_bindings=Mock(return_value=[{
                "run_id": "shared-run-contract",
                "call_id": call_id, "name": "update_plan", "domain": "research",
                "operation_id": operation_id, "state": binding_state,
            }]),
            list_tool_invocations=Mock(return_value=[{
                "call_id": call_id, "ordinal": 0, "name": "update_plan",
                "arguments": ledger_arguments, "state": binding_state,
                "result": durable_result,
            }]),
        ))
        pending = {"step": 2, "calls": [{
            "id": call_id, "name": "update_plan",
            "arguments": json.dumps(pending_arguments, ensure_ascii=False),
        }]}
        run_result = SimpleNamespace(
            run_id="shared-run-contract",
            tool_calls=(ToolCall(
                call_id, "update_plan", runtime_arguments, ordinal=0,
                domain="research", domain_operation_id=operation_id,
            ),),
            tool_results=(result,),
        )
        return committer, pending, run_result

    def test_shared_result_commit_checks_all_durable_arguments(self):
        cases = (
            {"pending_arguments": {"plan": "different"}},
            {"runtime_arguments": {"plan": "different"}},
            {"ledger_arguments": {"plan": "different"}},
        )
        for mismatch in cases:
            with self.subTest(mismatch=mismatch):
                bridge, pending, run_result = self._binding_fixture(**mismatch)
                with self.assertRaises(AppError) as raised:
                    bridge._response_bindings(pending, run_result)
                self.assertEqual(raised.exception.code, "runtime_ledger_mismatch")

    def test_shared_result_commit_checks_durable_result_payload(self):
        bridge, pending, run_result = self._binding_fixture(
            ledger_result={
                "call_id": "call-contract", "name": "update_plan",
                "status": "executed", "output": '{"status":"different"}',
                "error": "", "side_effect_unknown": False, "artifact_uri": "",
            },
        )
        with self.assertRaises(AppError) as raised:
            bridge._response_bindings(pending, run_result)
        self.assertEqual(raised.exception.code, "runtime_ledger_mismatch")

    def test_shared_result_commit_checks_durable_state_and_binding(self):
        bridge, pending, run_result = self._binding_fixture(binding_state="unknown_result_committed")
        with self.assertRaises(AppError) as raised:
            bridge._response_bindings(pending, run_result)
        self.assertEqual(raised.exception.code, "runtime_ledger_mismatch")

    def test_shared_result_commit_rejects_malformed_durable_call_ids(self):
        bridge, pending, run_result = self._binding_fixture()
        bridge.runtime_store.domain_operation_bindings.return_value = [{
            "run_id": "shared-run-contract", "name": "update_plan",
            "domain": "research", "operation_id": "run-contract:2:call-contract",
            "state": "result_committed",
        }]
        with self.assertRaises(AppError) as raised:
            bridge._response_bindings(pending, run_result)
        self.assertEqual(raised.exception.code, "runtime_ledger_mismatch")

    def _set_pending_update_plan(self, workbench, call_id: str, plan: str):
        project = workbench.store.create_project("recovery fixture", "test", False)
        workbench.store.add_source(project["id"], "fixture", "evidence\n",
                                   "fixture:aovs-runtime-bridge")
        run = workbench.store.create_run(
            project["id"], "recover a saved research operation", ["demo"],
            max_calls=1, max_budget=500000, max_seconds=60)
        profile = workbench.config.profile("demo")
        instructions, history, info = workbench.engine.context.build(run, profile, SPECS)
        arguments_json = json.dumps(
            {"plan": plan, "open_questions": "none"}, ensure_ascii=False,
            separators=(",", ":"))
        native = {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function", "function": {
                "name": "update_plan", "arguments": arguments_json}}]}
        checkpoint = {
            "instructions": instructions, "history": history,
            "profile_id": "demo", "profile": profile,
            "protocol": "mock", "fingerprint": "fixture",
            "project_revision": info["project_revision"],
            "epoch_steps": 0, "epoch_id": "runtime-bridge-fixture",
            "runtime_mode": "core-v1",
            "pending": {"items": [native], "calls": [{
                "id": call_id, "name": "update_plan",
                "arguments": arguments_json}], "text": "", "results": [],
                "next": 0, "step": 0, "finish": "tool_calls",
                "runtime_core": True},
        }
        workbench.store.update_run(run["id"], checkpoint=checkpoint)
        return run, f"{run['id']}:0:{call_id}"

    def test_core_mode_runs_research_turns_through_shared_journal(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                project = workbench.store.create_project(
                    "shared-runtime fixture", "Keep evidence scope explicit.", False)
                workbench.store.add_source(
                    project["id"], "fixture", "Preserve source scope.\nKeep limitations.\n",
                    "fixture:aovs-core")
                created = workbench.engine.create(
                    project["id"], "exercise the shared research runtime", ["demo"], "demo",
                    max_calls=16, max_budget=500000, max_seconds=60)

                with patch("brain.aovs.runtime_bridge.AgentRuntime",
                           wraps=AgentRuntime) as runtime_constructor:
                    completed = workbench.engine.wait(created["id"], timeout=60)

                self.assertEqual(completed["status"], "needs_review", completed["error"])
                self.assertEqual(completed["calls"], 6)
                session_id = f"aovs-{created['id']}-0-demo"
                session = workbench.runtime_store.get_session(session_id)
                metadata = session["metadata"]
                self.assertEqual(metadata["domain"], "research")
                self.assertEqual(metadata["contract_version"], 1)
                self.assertEqual(metadata["model_config_id"], "demo")
                self.assertEqual(metadata["execution_profile"], "local")
                expected_window = (workbench.config.profile("demo")["context_window"]
                                   - workbench.config.profile("demo")["context_safety_margin"])
                self.assertEqual(metadata["context_window_tokens"], expected_window)
                self.assertTrue(runtime_constructor.call_args_list)
                self.assertTrue(all(
                    call.kwargs["context_window_tokens"] == expected_window
                    for call in runtime_constructor.call_args_list
                ))
                self.assertIn("research.read", metadata["capabilities"])
                with workbench.runtime_store._lock:
                    runtime_run = workbench.runtime_store._db.execute(
                        "SELECT id,status FROM runs WHERE session_id=?", (session_id,)
                    ).fetchone()
                    runtime_statuses = {row["status"] for row in workbench.runtime_store._db.execute(
                        "SELECT r.status FROM runs r JOIN sessions s ON s.id=r.session_id "
                        "WHERE s.id LIKE ?", (f"aovs-{created['id']}-%",)
                    ).fetchall()}
                self.assertIsNotNone(runtime_run)
                self.assertEqual(runtime_run["status"], "max_turns")
                self.assertIn("waiting_approval", runtime_statuses)
                bindings = workbench.runtime_store.domain_operation_bindings(runtime_run["id"])
                self.assertTrue(bindings)
                self.assertTrue(all(item["domain"] == "research" for item in bindings))
                self.assertTrue(all(item["operation_id"].startswith(f"{created['id']}:0:")
                                    for item in bindings))
                receipts = [event for event in workbench.runtime_store.list_events(session_id)
                            if event["kind"] == "domain_receipt_recorded"]
                self.assertEqual(len(receipts), len(bindings))
                self.assertTrue(all(event["payload"]["receipt_status"] == "done"
                                    for event in receipts))
                domain_events = workbench.runtime_store.list_domain_events(
                    "research", created["id"])
                drafts = [event for event in domain_events
                          if event["kind"] == "report_draft"]
                self.assertEqual(len(drafts), 1)
                self.assertEqual(drafts[0]["payload"]["report_sha256"],
                                 digest(completed["report"]))
            finally:
                workbench.close()

    def test_core_mode_records_a_durable_task_queryable_by_operation_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                project = workbench.store.create_project(
                    "task fixture", "Keep evidence scope explicit.", False)
                workbench.store.add_source(
                    project["id"], "fixture", "Preserve source scope.\n",
                    "fixture:aovs-core")
                created = workbench.engine.create(
                    project["id"], "exercise durable task identity", ["demo"], "demo",
                    max_calls=16, max_budget=500000, max_seconds=60)
                workbench.engine.wait(created["id"], timeout=60)

                rid = created["id"]
                run_session = f"aovs-run-{rid}"
                task = workbench.runtime_store.task_by_request(
                    run_session, rid)
                self.assertIsNotNone(task)
                self.assertEqual(task["task_id"], run_session)
                # The run-level task is an orchestration identity; each step
                # runtime stays in its own session (results never cross
                # sessions), so the driven step runs are verified there.
                step_run_count = 0
                for step in range(5):
                    step_session = f"aovs-{rid}-{step}-demo"
                    step_runs = workbench.runtime_store.list_runs(step_session)
                    self.assertTrue(step_runs)
                    step_run_count += len(step_runs)
                self.assertEqual(step_run_count, 5)
            finally:
                workbench.close()

    def test_core_mode_drives_the_whole_run_through_one_task_driver(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                project = workbench.store.create_project(
                    "driver fixture", "Keep evidence scope explicit.", False)
                workbench.store.add_source(
                    project["id"], "fixture", "Preserve source scope.\n",
                    "fixture:aovs-driver")
                created = workbench.engine.create(
                    project["id"], "exercise the shared task driver", ["demo"],
                    "demo", max_calls=16, max_budget=500000, max_seconds=60)
                workbench.engine.wait(created["id"], timeout=60)

                rid = created["id"]
                with workbench.runtime_store._lock:
                    task_rows = workbench.runtime_store._db.execute(
                        "SELECT id,status FROM tasks ORDER BY id").fetchall()
                task_ids = [row["id"] for row in task_rows]
                # The new path keeps one run-level orchestration task and drives
                # it to its terminal state; step runtimes no longer create their
                # own per-step tasks.
                run_session = f"aovs-run-{rid}"
                self.assertIn(run_session, task_ids)
                run_task = next(row for row in task_rows
                                if row["id"] == run_session)
                self.assertEqual(run_task["status"], "waiting_approval")
                self.assertFalse(
                    any(tid.startswith(f"aovs-{rid}-") and "review" not in tid
                        for tid in task_ids))
                # The independent reviewer keeps its own work-unit task.
                self.assertTrue(
                    any(f"aovs-{rid}-review" in tid for tid in task_ids))
            finally:
                workbench.close()

    def test_core_mode_replays_saved_response_through_shared_executor(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            try:
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-recovery", "saved checkpoint plan")

                workbench.engine.start(run["id"])
                recovered = workbench.engine.wait(run["id"], timeout=60)

                with workbench.store.connect() as db:
                    operation = db.execute(
                        "SELECT status FROM operations WHERE id=?", (operation_id,)
                    ).fetchone()
                self.assertEqual(operation["status"], "done")
                self.assertEqual(recovered["plan"], "saved checkpoint plan")
                with workbench.runtime_store._lock:
                    bindings = workbench.runtime_store._db.execute(
                        "SELECT domain_operation_id,state FROM tool_invocations "
                        "WHERE domain_operation_id=?", (operation_id,)
                    ).fetchall()
                self.assertEqual([row["state"] for row in bindings], ["result_committed"])
            finally:
                workbench.close()

    def test_core_mode_recovers_after_shared_tool_result_journal_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_finish = workbench.runtime_store.finish_tool_call
            original_dispatch = workbench.engine.tools._dispatch
            failure = {"raised": False}
            dispatched = []

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            def fail_first_shared_result(run_id, result):
                if not failure["raised"]:
                    failure["raised"] = True
                    raise OSError("injected shared tool-result journal failure")
                return original_finish(run_id, result)

            try:
                workbench.runtime_store.finish_tool_call = fail_first_shared_result
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-journal-failure", "recovered plan")

                workbench.engine.start(run["id"])
                failed = workbench.engine.wait(run["id"], timeout=60)

                self.assertTrue(failure["raised"])
                self.assertEqual(failed["status"], "error")
                self.assertFalse(failed["checkpoint"]["pending"].get("core_history_committed"))
                with workbench.store.connect() as db:
                    operation = db.execute(
                        "SELECT status FROM operations WHERE id=?", (operation_id,)
                    ).fetchone()
                self.assertEqual(operation["status"], "done")
                self.assertEqual(dispatched, [operation_id])

                workbench.runtime_store.finish_tool_call = original_finish
                workbench.engine.resume(run["id"])
                resumed = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(resumed["plan"], "recovered plan")
                self.assertEqual(dispatched.count(operation_id), 1)
                with workbench.runtime_store._lock:
                    bindings = workbench.runtime_store._db.execute(
                        "SELECT state FROM tool_invocations WHERE domain_operation_id=?",
                        (operation_id,),
                    ).fetchall()
                self.assertIn("result_committed", [row["state"] for row in bindings])
            finally:
                workbench.runtime_store.finish_tool_call = original_finish
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_core_mode_quarantines_runtime_ledger_mismatch_before_resume(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_list = workbench.runtime_store.list_tool_invocations
            original_dispatch = workbench.engine.tools._dispatch
            corrupted = {"done": False}
            dispatched = []

            def corrupt_first_runtime_receipt(run_id):
                rows = original_list(run_id)
                if rows and not corrupted["done"]:
                    rows[0]["result"]["output"] = '{"status":"corrupted"}'
                    corrupted["done"] = True
                return rows

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            try:
                workbench.runtime_store.list_tool_invocations = corrupt_first_runtime_receipt
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-ledger-mismatch", "quarantine mismatched receipt")

                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)

                self.assertTrue(corrupted["done"])
                self.assertEqual(stopped["status"], "needs_reconciliation")
                details = workbench.store.reconciliation_details(run["id"])
                self.assertEqual([item["operation_id"] for item in details], [operation_id])
                self.assertTrue(details[0]["matched"])
                with workbench.store.connect() as db:
                    operation = db.execute(
                        "SELECT status,result FROM operations WHERE id=?", (operation_id,)
                    ).fetchone()
                self.assertEqual(operation["status"], "unknown")
                quarantined = json.loads(operation["result"])
                self.assertEqual(quarantined["reason"], "runtime_ledger_mismatch")
                self.assertEqual(
                    json.loads(quarantined["previous_result_json"])["saved"], True,
                )
                with self.assertRaises(AppError):
                    workbench.engine.resume(run["id"])
                self.assertEqual(dispatched, [operation_id])
            finally:
                workbench.runtime_store.list_tool_invocations = original_list
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_core_mode_quarantines_unreadable_runtime_ledger_before_resume(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_list = workbench.runtime_store.list_tool_invocations
            original_dispatch = workbench.engine.tools._dispatch
            dispatched = []

            def fail_to_read_runtime_receipts(_run_id):
                raise RuntimeStoreError("injected corrupt runtime receipt")

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            try:
                workbench.runtime_store.list_tool_invocations = fail_to_read_runtime_receipts
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-ledger-unreadable", "quarantine unreadable receipt")

                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(stopped["status"], "needs_reconciliation")
                details = workbench.store.reconciliation_details(run["id"])
                self.assertEqual([item["operation_id"] for item in details], [operation_id])
                self.assertTrue(details[0]["matched"])
                with self.assertRaises(AppError):
                    workbench.engine.resume(run["id"])
                self.assertEqual(dispatched, [operation_id])
            finally:
                workbench.runtime_store.list_tool_invocations = original_list
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_core_mode_recovers_after_domain_checkpoint_commit_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_update = workbench.store.update_run
            original_dispatch = workbench.engine.tools._dispatch
            failure = {"raised": False}
            dispatched = []

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            def fail_domain_checkpoint(run_id, **fields):
                pending = (fields.get("checkpoint") or {}).get("pending") or {}
                if pending.get("core_history_committed") and not failure["raised"]:
                    failure["raised"] = True
                    raise OSError("injected AOVS checkpoint failure")
                return original_update(run_id, **fields)

            try:
                workbench.store.update_run = fail_domain_checkpoint
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-domain-checkpoint-failure", "once only plan")

                workbench.engine.start(run["id"])
                failed = workbench.engine.wait(run["id"], timeout=60)

                self.assertTrue(failure["raised"])
                self.assertEqual(failed["status"], "error")
                with workbench.store.connect() as db:
                    operation = db.execute(
                        "SELECT status FROM operations WHERE id=?", (operation_id,)
                    ).fetchone()
                self.assertEqual(operation["status"], "done")
                self.assertEqual(dispatched, [operation_id])

                workbench.store.update_run = original_update
                workbench.engine.resume(run["id"])
                resumed = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(resumed["plan"], "once only plan")
                self.assertEqual(dispatched.count(operation_id), 1)
                self.assertEqual(resumed["status"], "budget")
            finally:
                workbench.store.update_run = original_update
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_core_mode_commits_domain_receipt_when_cancelled_after_tool_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_dispatch = workbench.engine.tools._dispatch
            dispatched = []

            def dispatch_then_cancel(run_id, name, arguments, operation_id, project_id,
                                     project, project_revision):
                dispatched.append(operation_id)
                result = original_dispatch(run_id, name, arguments, operation_id,
                                           project_id, project, project_revision)
                workbench.engine.pause(run_id, cancel=True)
                return result

            try:
                workbench.engine.tools._dispatch = dispatch_then_cancel
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-cancel-after-execution", "cancel after durable update")

                workbench.engine.start(run["id"])
                cancelled = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(cancelled["status"], "cancelled")
                self.assertEqual(dispatched, [operation_id])
                pending = cancelled["checkpoint"]["pending"]
                self.assertTrue(pending.get("core_history_committed"))
                self.assertTrue(pending["results"][0]["result"]["saved"])
                invocations = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)
                self.assertEqual(len(invocations), 1)
                receipt = workbench.runtime_store.domain_receipt_head(
                    invocations[0]["run_id"], invocations[0]["call_id"])
                self.assertEqual(receipt["receipt_status"], "done")
            finally:
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_core_mode_requires_reconciliation_when_cancelled_result_is_unknown(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_dispatch = workbench.engine.tools._dispatch
            original_finish = workbench.store.finish_operation

            def mark_domain_result_unknown(opid, result):
                original_finish(opid, result)
                with workbench.store.transaction() as db:
                    db.execute(
                        "UPDATE operations SET status='unknown',result=? WHERE id=?",
                        (json.dumps({"status": "outcome_unknown",
                                     "side_effect_unknown": True,
                                     "error": "injected uncertain result"}), opid),
                    )

            def dispatch_then_cancel(run_id, name, arguments, opid, project_id,
                                     project, project_revision):
                result = original_dispatch(run_id, name, arguments, opid, project_id,
                                           project, project_revision)
                workbench.engine.pause(run_id, cancel=True)
                return result

            try:
                workbench.store.finish_operation = mark_domain_result_unknown
                workbench.engine.tools._dispatch = dispatch_then_cancel
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-cancel-unknown", "cancel with uncertain result")

                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(stopped["status"], "needs_reconciliation")
                pending = stopped["checkpoint"]["pending"]
                self.assertTrue(pending.get("core_history_committed"))
                self.assertTrue(pending["results"][0]["result"]["side_effect_unknown"])
                operation = workbench.store.operation_snapshot(operation_id)
                self.assertEqual(operation["status"], "unknown")
                invocations = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id)
                receipt = workbench.runtime_store.domain_receipt_head(
                    invocations[0]["run_id"], invocations[0]["call_id"])
                self.assertEqual(receipt["receipt_status"], "unknown")
            finally:
                workbench.store.finish_operation = original_finish
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_core_mode_cancel_before_saved_tool_batch_keeps_call_unexecuted(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_prepare = workbench.engine.core_bridge.prepare_step
            dispatched = []
            cancellation_requested = []

            def cancel_before_saved_response(*args, **kwargs):
                if kwargs.get("saved_response"):
                    cancellation_requested.append(True)
                    workbench.engine.pause(args[0]["id"], cancel=True)
                return original_prepare(*args, **kwargs)

            original_dispatch = workbench.engine.tools._dispatch

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            try:
                workbench.engine.core_bridge.prepare_step = cancel_before_saved_response
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-cancel-before-execution", "cancel before execution")

                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(stopped["status"], "cancelled")
                self.assertEqual(cancellation_requested, [True])
                self.assertEqual(dispatched, [])
                self.assertFalse(stopped["checkpoint"]["pending"].get(
                    "core_history_committed"))
                self.assertIsNone(workbench.store.operation_snapshot(operation_id))
            finally:
                workbench.engine.core_bridge.prepare_step = original_prepare
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_unknown_domain_receipt_overrides_shared_success_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_finish = workbench.runtime_store.finish_tool_call
            original_dispatch = workbench.engine.tools._dispatch
            expected_operation = {"id": ""}
            dispatched = []

            def persist_then_mark_domain_unknown(run_id, result):
                original_finish(run_id, result)
                with workbench.store.transaction() as db:
                    db.execute(
                        "UPDATE operations SET status='unknown',result=? WHERE id=?",
                        (json.dumps({"status": "outcome_unknown",
                                     "side_effect_unknown": True}),
                         expected_operation["id"]),
                    )

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            try:
                workbench.runtime_store.finish_tool_call = persist_then_mark_domain_unknown
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-domain-unknown", "domain receipt wins")
                expected_operation["id"] = operation_id

                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(stopped["status"], "needs_reconciliation")
                self.assertTrue(stopped["checkpoint"]["pending"]["results"][0]
                                ["result"]["side_effect_unknown"])
                details = workbench.store.reconciliation_details(run["id"])
                self.assertEqual([item["operation_id"] for item in details], [operation_id])
                self.assertTrue(details[0]["matched"])
                binding = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id,
                )[0]
                original_head = workbench.runtime_store.domain_receipt_head(
                    binding["run_id"], binding["call_id"],
                )
                self.assertEqual(original_head["receipt_status"], "unknown")

                reconciled = workbench.engine.reconcile(
                    run["id"], operation_id, "completed", "检查研究操作记录", True,
                )

                self.assertEqual(reconciled["status"], "paused")
                invocation = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id,
                )
                self.assertEqual(len(invocation), 1)
                head = workbench.runtime_store.domain_receipt_head(
                    invocation[0]["run_id"], invocation[0]["call_id"],
                )
                self.assertEqual(head["receipt_status"], "reconciled")
                self.assertEqual(head["supersedes_sha256"],
                                 original_head["receipt_sha256"])
                self.assertEqual(dispatched, [operation_id])
            finally:
                workbench.runtime_store.finish_tool_call = original_finish
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_failed_shared_reconciliation_sync_can_be_retried_without_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_finish = workbench.runtime_store.finish_tool_call
            original_record = workbench.runtime_store.record_domain_receipt
            expected_operation = {"id": ""}
            dispatched = []

            def mark_domain_unknown_after_shared_result(run_id, result):
                original_finish(run_id, result)
                with workbench.store.transaction() as db:
                    db.execute(
                        "UPDATE operations SET status='unknown',result=? WHERE id=?",
                        (json.dumps({"status": "outcome_unknown",
                                     "side_effect_unknown": True}), expected_operation["id"]),
                    )

            def track_dispatch(run_id, name, arguments, operation_id, project_id,
                               project, project_revision):
                dispatched.append(operation_id)
                return original_dispatch(run_id, name, arguments, operation_id,
                                         project_id, project, project_revision)

            original_dispatch = workbench.engine.tools._dispatch
            fail_sync = {"active": False}

            def fail_reconciliation_ack(*args, **kwargs):
                if fail_sync["active"] and len(args) >= 6 and args[5] == "reconciled":
                    raise RuntimeStoreError("injected shared reconciliation journal failure")
                return original_record(*args, **kwargs)

            try:
                workbench.runtime_store.finish_tool_call = mark_domain_unknown_after_shared_result
                workbench.runtime_store.record_domain_receipt = fail_reconciliation_ack
                workbench.engine.tools._dispatch = track_dispatch
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-reconcile-sync", "sync both ledgers")
                expected_operation["id"] = operation_id
                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)
                self.assertEqual(stopped["status"], "needs_reconciliation")
                fail_sync["active"] = True

                with self.assertRaises(AppError) as raised:
                    workbench.engine.reconcile(
                        run["id"], operation_id, "completed", "核对外部记录", True,
                    )

                self.assertEqual(raised.exception.code, "runtime_reconciliation_sync")
                self.assertEqual(workbench.store.run(run["id"])["status"], "paused")
                with workbench.store.connect() as db:
                    operation = db.execute(
                        "SELECT status FROM operations WHERE id=?", (operation_id,),
                    ).fetchone()
                self.assertEqual(operation["status"], "reconciled")
                self.assertEqual(dispatched, [operation_id])
                binding = workbench.runtime_store.domain_operation_invocations(
                    "research", operation_id,
                )[0]
                self.assertEqual(workbench.runtime_store.domain_receipt_head(
                    binding["run_id"], binding["call_id"],
                )["receipt_status"], "unknown")

                fail_sync["active"] = False
                starts = []

                def verify_ack_before_resume_start(run_id):
                    invocation = workbench.runtime_store.domain_operation_invocations(
                        "research", operation_id,
                    )[0]
                    head = workbench.runtime_store.domain_receipt_head(
                        invocation["run_id"], invocation["call_id"],
                    )
                    self.assertEqual(head["receipt_status"], "reconciled")
                    starts.append(run_id)

                workbench.engine.start = verify_ack_before_resume_start
                retried = workbench.engine.resume(run["id"])

                self.assertEqual(retried["status"], "queued")
                self.assertEqual(starts, [run["id"]])
                self.assertEqual(dispatched, [operation_id])
                self.assertEqual(sum(
                    event["kind"] == "domain_receipt_recorded"
                    for event in workbench.runtime_store.list_events(binding["session_id"])
                ), 2)
            finally:
                workbench.runtime_store.finish_tool_call = original_finish
                workbench.runtime_store.record_domain_receipt = original_record
                workbench.engine.tools._dispatch = original_dispatch
                workbench.close()

    def test_missing_domain_receipt_is_recreated_as_reconciliation_work(self):
        with tempfile.TemporaryDirectory() as temporary:
            workbench = Workbench(Path(temporary), lock=False, runtime_mode="core")
            original_finish = workbench.runtime_store.finish_tool_call
            expected_operation = {"id": ""}

            def persist_then_drop_domain_receipt(run_id, result):
                original_finish(run_id, result)
                with workbench.store.transaction() as db:
                    db.execute("DELETE FROM operations WHERE id=?", (expected_operation["id"],))

            try:
                workbench.runtime_store.finish_tool_call = persist_then_drop_domain_receipt
                run, operation_id = self._set_pending_update_plan(
                    workbench, "call-missing-domain-receipt", "receipt recovered as unknown")
                expected_operation["id"] = operation_id

                workbench.engine.start(run["id"])
                stopped = workbench.engine.wait(run["id"], timeout=60)

                self.assertEqual(stopped["status"], "needs_reconciliation")
                self.assertEqual(stopped["plan"], "receipt recovered as unknown")
                with workbench.store.connect() as db:
                    operation = db.execute(
                        "SELECT status,result FROM operations WHERE id=?", (operation_id,)
                    ).fetchone()
                self.assertEqual(operation["status"], "unknown")
                self.assertTrue(json.loads(operation["result"])["side_effect_unknown"])
                details = workbench.store.reconciliation_details(run["id"])
                self.assertEqual([item["operation_id"] for item in details], [operation_id])
                self.assertTrue(details[0]["matched"])
            finally:
                workbench.runtime_store.finish_tool_call = original_finish
                workbench.close()


if __name__ == "__main__":
    unittest.main()
