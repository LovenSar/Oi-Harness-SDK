from __future__ import annotations

import json
from concurrent.futures import Future
from unittest.mock import patch

from aovs.context import profile_fingerprint
from aovs.providers import ModelResult
from aovs.tools import SPECS, operation_outcome_unknown
from aovs.util import AppError, digest
from test_runtime import Base


class OperationRecoveryTests(Base):
    runtime_mode="legacy"
    def test_mutating_ctf_protocol_failures_are_unknown_but_rejections_are_known(self):
        self.assertTrue(operation_outcome_unknown(
            "ctfy_action", {"action": "submit"}, AppError("malformed response", 502, "protocol")))
        self.assertTrue(operation_outcome_unknown(
            "ctfy_action", {"action": "champion", "payload_json": '{"action":"curate"}'},
            AppError("gateway timeout", 502, "network")))
        self.assertTrue(operation_outcome_unknown(
            "ctfy_action", {"action": "submit"}, AppError("redirect after mutation", 303, "http_303")))
        self.assertFalse(operation_outcome_unknown(
            "ctfy_action", {"action": "submit"}, AppError("rate limited", 502, "http_429")))
        self.assertFalse(operation_outcome_unknown(
            "ctfy_action", {"action": "submit"}, AppError("invalid challenge id")))

    def test_started_operation_is_never_treated_as_safe_to_replay(self):
        run = self.run_record()
        self.s.operation("operation-1", run["id"], "external_submit", {"answer": "x"})

        with self.assertRaises(AppError) as caught:
            self.s.operation("operation-1", run["id"], "external_submit", {"answer": "x"})

        self.assertEqual(caught.exception.code, "needs_reconciliation")
        self.assertEqual(caught.exception.operation_id, "operation-1")

    def test_completed_operation_still_returns_its_saved_result(self):
        run = self.run_record()
        self.s.operation("operation-1", run["id"], "record", {"value": 1})
        self.s.finish_operation("operation-1", {"saved": True})

        self.assertEqual(self.s.operation("operation-1", run["id"], "record", {"value": 1}),
                         {"saved": True})

    def test_process_recovery_marks_started_side_effects_unknown_and_stops_the_run(self):
        run = self.run_record()
        rid = run["id"]
        self.s.update_run(rid, status="running")
        self.s.operation("operation-1", rid, "external_submit", {"answer": "x"})

        self.s.recovery()

        self.assertEqual(self.s.run(rid)["status"], "needs_reconciliation")
        with self.s.connect() as connection:
            operation = connection.execute(
                "SELECT status,result FROM operations WHERE id='operation-1'"
            ).fetchone()
        self.assertEqual(operation["status"], "unknown")
        self.assertTrue(json.loads(operation["result"])["side_effect_unknown"])

    def test_reconciliation_status_cannot_be_cancelled_over(self):
        run = self.run_record()
        self.s.update_run(run["id"], status="needs_reconciliation")

        with self.assertRaises(AppError):
            self.app.engine.pause(run["id"], cancel=True)

        self.assertEqual(self.s.run(run["id"])["status"], "needs_reconciliation")

    def test_live_unknown_tool_result_stops_remaining_research_calls(self):
        run = self.run_record()
        rid = run["id"]
        self.s.update_run(rid, status="running")
        args = {"action": "submit", "payload_json": json.dumps({
            "challenge_id": "C1", "instance_id": "I1", "question_id": "Q1", "answer": "x",
        })}
        checkpoint = {
            "project_revision": self.s.project(run["project_id"])["revision"],
            "protocol": "chat", "history": [],
            "pending": {
                "items": [], "calls": [
                    {"id": "call-1", "name": "ctfy_action", "arguments": json.dumps(args)},
                    {"id": "call-2", "name": "update_plan", "arguments": json.dumps({
                        "plan": "must not run", "open_questions": ""}),
                    },
                ],
                "text": "", "results": [], "next": 0, "step": 0,
                "finish": "tool_calls",
            },
        }

        with patch.object(self.app.engine.tools, "_network"), \
                patch("aovs.ctfy.dispatch", side_effect=AppError("remote state unknown", 502, "network")):
            self.app.engine._pending(rid, checkpoint)

        saved = self.s.run(rid)
        self.assertEqual(saved["status"], "needs_reconciliation")
        self.assertEqual(saved["checkpoint"]["pending"]["next"], 1)
        self.assertEqual(len(saved["checkpoint"]["pending"]["results"]), 1)
        self.assertEqual(self.s.run(rid)["plan"], "")
        result = saved["checkpoint"]["pending"]["results"][0]["result"]
        self.assertTrue(result["side_effect_unknown"])
        self.assertEqual(result["status"], "outcome_unknown")

    def test_reviewer_unknown_operation_does_not_accept_or_finish_report(self):
        run = self.s.create_run(self.p["id"], "review report", ["demo"], reviewer="demo")
        rid = run["id"]
        report = "candidate report"
        state = {
            "history": [], "turn": 0, "summaries": [], "report_sha": digest(report),
            "profile_id": "demo", "pending": {
                "native_items": [], "calls": [
                    {"id": "call-1", "name": "review_action", "arguments": json.dumps({
                                                      "action": "finish",
                                                      "payload_json": json.dumps({"summary": "done"}),
                                                  })},
                    {"id": "call-2", "name": "review_action", "arguments": json.dumps({
                        "action": "finish", "payload_json": json.dumps({"summary": "must not run"}),
                    })},
                ],
                "results": [],
            },
        }
        opid = f"{rid}:review:0:call-1"
        self.s.operation(opid, rid, "review_action", json.loads(state["pending"]["calls"][0]["arguments"]))
        self.s.mark_operation_unknown(opid, "result uncertain")
        self.s.update_run(rid, status="running", report=report,
                          checkpoint={"review_state": state})
        uncertain = AppError("result uncertain", 409, "needs_reconciliation")
        uncertain.operation_id = opid

        with patch.object(self.app.engine.reviewer, "_tool", side_effect=uncertain):
            self.app.engine.reviewer.run(rid)

        self.assertEqual(self.s.run(rid)["status"], "needs_reconciliation")
        saved = self.app.engine.reconcile(rid, opid, "not_executed", "审查操作日志中未发现完成记录", True)
        results = saved["checkpoint"]["review_state"]["pending"]["results"]
        self.assertEqual(saved["status"], "paused")
        self.assertEqual(results[0]["human_reported_outcome"], "not_executed")
        self.assertEqual(results[1]["code"], "batch_aborted")

    def test_human_reconciliation_records_evidence_and_aborts_batch_without_replay(self):
        run = self.run_record()
        rid = run["id"]
        args = {"action": "submit", "payload_json": json.dumps({
            "challenge_id": "C1", "instance_id": "I1", "question_id": "Q1", "answer": "x",
        })}
        opid = f"{rid}:0:call-1"
        checkpoint = {
            "project_revision": self.s.project(run["project_id"])["revision"],
            "protocol": "chat", "history": [],
            "pending": {
                "items": [], "calls": [
                    {"id": "call-1", "name": "ctfy_action", "arguments": json.dumps(args)},
                    {"id": "call-2", "name": "update_plan", "arguments": json.dumps({
                        "plan": "must not run", "open_questions": ""})},
                ],
                "text": "", "results": [{"call_id": "call-1", "name": "ctfy_action", "result": {
                    "status": "outcome_unknown", "side_effect_unknown": True, "error": "timeout",
                }}], "next": 1, "step": 0,
            },
        }
        self.s.operation(opid, rid, "ctfy_action", args)
        self.s.mark_operation_unknown(opid, "timeout")
        self.s.update_run(rid, status="needs_reconciliation", checkpoint=checkpoint)

        with patch.object(self.app.engine.tools, "execute", side_effect=AssertionError("reconcile replayed a tool")):
            saved = self.app.engine.reconcile(rid, opid, "completed", "平台记录显示提交已接受", True)

        self.assertEqual(saved["status"], "paused")
        pending = saved["checkpoint"]["pending"]
        self.assertEqual(pending["next"], 2)
        self.assertEqual(pending["results"][0]["result"]["human_reported_outcome"], "completed")
        self.assertFalse(pending["results"][0]["result"]["authoritative_receipt"])
        self.assertEqual(pending["results"][1]["result"]["code"], "batch_aborted")
        with self.s.connect() as connection:
            operation = connection.execute("SELECT status,result FROM operations WHERE id=?", (opid,)).fetchone()
        self.assertEqual(operation["status"], "reconciled")
        self.assertIn("平台记录显示提交已接受", json.loads(operation["result"])["evidence"])
        _, rebuilt_history, _ = self.app.engine.context.build(
            self.s.run(rid), self.app.config.profile("demo"), SPECS)
        self.assertIn("human_reported_outcome", rebuilt_history[0]["content"])
        self.assertIn("平台记录显示提交已接受", rebuilt_history[0]["content"])

    def test_human_reconciliation_supports_missing_main_result_checkpoint(self):
        run = self.run_record()
        rid = run["id"]
        args = {"action": "submit", "payload_json": "{}"}
        opid = f"{rid}:0:call-1"
        checkpoint = {"project_revision": 1, "pending": {
            "items": [], "calls": [{"id": "call-1", "name": "ctfy_action", "arguments": json.dumps(args)}],
            "text": "", "results": [], "next": 0, "step": 0,
        }}
        self.s.operation(opid, rid, "ctfy_action", args)
        self.s.mark_operation_unknown(opid, "process interrupted")
        self.s.update_run(rid, status="needs_reconciliation", checkpoint=checkpoint)

        saved = self.app.engine.reconcile(rid, opid, "not_executed", "平台操作记录中没有该请求", True)

        self.assertEqual(saved["status"], "paused")
        result = saved["checkpoint"]["pending"]["results"][0]["result"]
        self.assertEqual(result["human_reported_outcome"], "not_executed")

    def test_explicit_resume_replans_from_human_result_without_replaying_old_batch(self):
        run = self.run_record()
        rid = run["id"]
        args = {"action": "submit", "payload_json": "{}"}
        profile = self.app.config.profile("demo")
        calls = [
            {"id": "call-1", "name": "ctfy_action", "arguments": json.dumps(args)},
            {"id": "call-2", "name": "update_plan", "arguments": json.dumps({
                "plan": "old batch tail", "open_questions": ""})},
        ]
        native = [{"role": "assistant", "content": None, "tool_calls": [
            {"id": call["id"], "type": "function", "function": {
                "name": call["name"], "arguments": call["arguments"],
            }} for call in calls
        ]}]
        opid = f"{rid}:0:call-1"
        checkpoint = {
            "project_revision": self.s.project(run["project_id"])["revision"],
            "protocol": profile["protocol"], "history": [], "instructions": "test instructions",
            "profile_id": profile["id"], "profile": profile,
            "fingerprint": profile_fingerprint(profile), "epoch_steps": 0,
            "pending": {"items": native, "calls": calls, "text": "", "results": [],
                        "next": 0, "step": 0, "finish": "tool_calls"},
        }
        self.s.operation(opid, rid, "ctfy_action", args)
        self.s.mark_operation_unknown(opid, "timeout")
        self.s.update_run(rid, status="needs_reconciliation", checkpoint=checkpoint)
        self.app.engine.reconcile(rid, opid, "not_executed", "平台查询确认没有执行", True)
        sent = []

        def reply(_profile, _key, payload, _meta):
            sent.append(payload)
            return ModelResult("重新规划中", [], [], "length", 1, 1, True)

        with patch.object(self.app.engine.adapter, "complete", side_effect=reply), \
                patch.object(self.app.engine.tools, "execute", side_effect=AssertionError("old batch replayed")):
            self.app.engine.resume(rid)
            resumed = self.app.engine.wait(rid)

        self.assertEqual(resumed["status"], "incomplete")
        tool_results = [json.loads(item["content"]) for item in sent[0]["messages"] if item["role"] == "tool"]
        self.assertEqual(tool_results[0]["human_reported_outcome"], "not_executed")
        self.assertEqual(tool_results[1]["code"], "batch_aborted")

    def test_reconciliation_requires_confirmation_matching_call_and_inactive_worker(self):
        run = self.run_record()
        rid = run["id"]
        args = {"value": 1}
        opid = f"{rid}:0:call-1"
        self.s.operation(opid, rid, "update_plan", args)
        self.s.mark_operation_unknown(opid, "interrupted")
        self.s.update_run(rid, status="needs_reconciliation", checkpoint={"pending": {
            "items": [], "calls": [{"id": "call-1", "name": "update_plan", "arguments": json.dumps(args)}],
            "text": "", "results": [], "next": 0, "step": 0,
        }})

        with self.assertRaises(AppError):
            self.app.engine.reconcile(rid, opid, "completed", "checked", False)
        with self.assertRaises(AppError):
            self.app.engine.reconcile(rid, "wrong-id", "completed", "checked", True)
        active = Future()
        self.app.engine.active[rid] = active
        try:
            with self.assertRaises(AppError):
                self.app.engine.reconcile(rid, opid, "completed", "checked", True)
        finally:
            active.set_result(None)
            self.app.engine.active.pop(rid, None)

        self.s.update_run(rid, checkpoint={"pending": {"calls": [], "results": [], "next": 0}})
        with self.assertRaises(AppError) as caught:
            self.app.engine.reconcile(rid, opid, "completed", "checked", True)
        self.assertEqual(caught.exception.code, "unmatched_operation")

        self.assertEqual(self.s.run(rid)["status"], "needs_reconciliation")

    def test_reconciled_operation_reuse_returns_saved_result_without_execution(self):
        run = self.run_record()
        rid = run["id"]
        args = {"value": 1}
        opid = f"{rid}:0:call-1"
        self.s.operation(opid, rid, "update_plan", args)
        self.s.mark_operation_unknown(opid, "interrupted")
        self.s.update_run(rid, status="needs_reconciliation", checkpoint={"pending": {
            "items": [], "calls": [{"id": "call-1", "name": "update_plan", "arguments": json.dumps(args)}],
            "text": "", "results": [], "next": 0, "step": 0,
        }})
        self.app.engine.reconcile(rid, opid, "completed", "reviewed event log", True)

        result = self.s.operation(opid, rid, "update_plan", args)

        self.assertEqual(result["human_reported_outcome"], "completed")
        self.assertTrue(result["human_reconciliation"])


if __name__ == "__main__":
    import unittest
    unittest.main()
