"""Judgement boundaries of the approval resume and domain receipt splits."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_runtime.approval_resume import ApprovalResumer
from agent_runtime.contracts import ModelResponse, ToolCall, ToolResult
from agent_runtime.engine import AgentRuntime
from agent_runtime.policy import CapabilityPolicy, PolicyRequest
from agent_runtime.storage import RuntimeStoreError, SQLiteRuntimeStore
from agent_runtime.storage_common import encode_json
from agent_runtime.tools import ToolEffect, ToolSpec


APPROVAL_TOOL = ToolSpec("write_sample", required=("entry",),
                         capabilities=("sample.write",), effect=ToolEffect.WRITE)
APPROVAL_ARGS = {"entry": "candidate"}


class _UnusedModel:
    def complete(self, _messages):
        raise AssertionError("the approved continuation must not call the model")

    def format_tool_results(self, _results):
        raise AssertionError("the approved continuation must not format results")


class _UnusedTools:
    def execute(self, _call):
        raise AssertionError("the approved continuation must not execute tools")


class ApprovalReceiptSplitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteRuntimeStore(Path(self.temp.name) / "runtime.sqlite3")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _waiting_approval(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", APPROVAL_TOOL.name, APPROVAL_ARGS)
        response = ModelResponse(tool_calls=(call,),
                                 history_items=({"role": "assistant", "tool_call_id": "c1"},))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [call])
        policy = CapabilityPolicy(set(), approval_required=set(APPROVAL_TOOL.capabilities),
                                  workspace="C:/work", version="policy-7")
        decision = policy.authorize(PolicyRequest(
            "s1", "r1", "C:/work", call, APPROVAL_TOOL))
        self.store.record_approval_request("s1", "r1", call, decision)
        result = ToolResult("c1", APPROVAL_TOOL.name,
                            "Approval required; tool was not executed",
                            "approval_required", "explicit approval required")
        self.store.finish_tool_call("r1", result)
        self.store.commit_tool_results("s1", "r1", [result],
                                       [{"role": "tool", "tool_call_id": "c1",
                                         "content": result.output}])
        self.store.finish_run("s1", "r1", "waiting_approval", {"turns": 1})

    def _domain_invocation(self, tool_result):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", "propose_file", {"path": "draft.txt"},
                        domain="research", domain_operation_id="op-1")
        response = ModelResponse(tool_calls=(call,),
                                 history_items=({"role": "assistant", "tool_call_id": "c1"},))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [call])
        self.store.finish_tool_call("r1", tool_result)
        self.store.commit_tool_results("s1", "r1", [tool_result], [
            {"role": "tool", "tool_call_id": "c1", "content": tool_result.output},
        ])
        self.store.finish_run("s1", "r1", "completed", {})
        return call

    def _domain_approval_fixture(self):
        output = json.dumps({"approval_id": "ap-1", "status": "pending_user_approval"})
        self._domain_invocation(
            ToolResult("c1", "propose_file", output, "approval_required"))
        self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "op-1", "done",
            {"domain": "research", "operation_id": "op-1", "status": "done",
             "result": {"saved": True}},
        )

    def _runtime(self, session_id="s1"):
        return AgentRuntime(
            _UnusedModel(), _UnusedTools(), [],
            policy=CapabilityPolicy(set(), workspace="C:/work", version="policy-7"),
            workspace="C:/work", session_id=session_id, journal=self.store,
        )

    def _events(self, kind):
        return [event for event in self.store.list_events("s1")
                if event["kind"] == kind]

    def test_domain_approval_replay_is_idempotent_and_a_running_run_defers(self):
        self._domain_approval_fixture()
        first = self.store.record_domain_approval(
            "s1", "r1", "c1", "op-1", "ap-1", "approved", "a" * 64)
        repeated = self.store.record_domain_approval(
            "s1", "r1", "c1", "op-1", "ap-1", "approved", "a" * 64)

        self.assertFalse(first["idempotent"])
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(repeated["sequence"], first["sequence"])
        self.assertEqual(len(self._events("domain_approval_resolved")), 1)
        with self.assertRaisesRegex(RuntimeStoreError, "conflicts"):
            self.store.record_domain_approval(
                "s1", "r1", "c1", "op-1", "ap-1", "rejected", "b" * 64)

        self.store.create_session("s2", {})
        self.store.begin_run("s2", "r2")
        deferred = self.store.record_domain_approval(
            "s2", "r2", "call-x", "op-x", "ap-x", "approved", "a" * 64)
        self.assertTrue(deferred["deferred"])
        self.assertEqual(self.store.list_events("s2")[-1]["kind"], "run_started")

    def test_duplicate_domain_receipt_is_idempotent(self):
        self._domain_invocation(ToolResult("c1", "propose_file", "saved", "executed"))
        payload = {"domain": "research", "operation_id": "op-1",
                   "status": "unknown", "result": {"reason": "missing receipt"}}
        first = self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "op-1", "unknown", payload)
        repeated = self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "op-1", "unknown", payload)

        self.assertFalse(first["idempotent"])
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(repeated["receipt_sha256"], first["receipt_sha256"])
        self.assertEqual(len(self._events("domain_receipt_recorded")), 1)

    def test_domain_receipt_head_rejects_a_broken_chain(self):
        self._domain_invocation(ToolResult("c1", "propose_file", "saved", "executed"))
        first = self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "op-1", "unknown",
            {"domain": "research", "operation_id": "op-1", "status": "unknown"})

        with self.store._transaction() as db:
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE session_id=?",
                ("s1",)).fetchone()[0]
            broken = {"call_id": "c1", "domain": "research", "operation_id": "op-1",
                      "receipt_status": "reconciled", "receipt_sha256": "f" * 64,
                      "supersedes_sha256": "e" * 64}
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                "s1", sequence, "broken-event", "r1", "",
                "domain_receipt_recorded", encode_json(broken), 1.0))
        self.assertNotEqual(first["receipt_sha256"], "f" * 64)
        with self.assertRaisesRegex(RuntimeStoreError, "does not supersede its head"):
            self.store.domain_receipt_head("r1", "c1")

        with self.store._transaction() as db:
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE session_id=?",
                ("s1",)).fetchone()[0]
            orphan = {"call_id": "c2", "domain": "research", "operation_id": "op-2",
                      "receipt_status": "reconciled", "receipt_sha256": "d" * 64,
                      "supersedes_sha256": "c" * 64}
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                "s1", sequence, "orphan-event", "r1", "",
                "domain_receipt_recorded", encode_json(orphan), 1.0))
        with self.assertRaisesRegex(RuntimeStoreError, "has no predecessor"):
            self.store.domain_receipt_head("r1", "c2")

        with self.store._transaction() as db:
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE session_id=?",
                ("s1",)).fetchone()[0]
            corrupt = {"call_id": "c3", "domain": "research", "operation_id": "op-3",
                       "receipt_status": [], "receipt_sha256": "b" * 64}
            db.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                "s1", sequence, "corrupt-event", "r1", "",
                "domain_receipt_recorded", encode_json(corrupt), 1.0))
        with self.assertRaisesRegex(RuntimeStoreError, "corrupt"):
            self.store.domain_receipt_head("r1", "c3")

    def test_rejected_approval_refuses_resume_begin_and_releases_the_lease(self):
        self._waiting_approval()
        outcome = self.store.reject_approval_request("s1", "r1", "c1", "reviewer")
        self.assertEqual(outcome["session_status"], "idle")

        with self.assertRaisesRegex(RuntimeStoreError, "not waiting for approval"):
            self.store.begin_approval_resume(
                "s1", "r1", "c1", "resume-r1", "reviewer", "C:/work", "policy-7")
        self.store.begin_run("s1", "r2")
        self.assertEqual(self.store.list_approval_requests("r1")[0]["status"], "rejected")

    def test_begin_resume_rejects_policy_drift_and_frees_the_lease(self):
        self._waiting_approval()
        with self.assertRaisesRegex(RuntimeStoreError, "active policy"):
            self.store.begin_approval_resume(
                "s1", "r1", "c1", "resume-r1", "reviewer", "C:/work", "policy-8")
        self.assertEqual(self.store.list_approval_requests("r1")[0]["status"], "pending")

        continuation = self.store.begin_approval_resume(
            "s1", "r1", "c1", "resume-r1", "reviewer", "C:/work", "policy-7")
        self.assertEqual(continuation["call"]["id"], "c1")
        self.assertEqual(self.store.list_approval_requests("r1")[0]["status"], "approved")

    def test_approval_resumer_refuses_rejected_and_missing_approvals(self):
        self._waiting_approval()
        self.store.reject_approval_request("s1", "r1", "c1", "reviewer")
        with self.assertRaisesRegex(RuntimeStoreError, "approval request is not pending"):
            ApprovalResumer(self._runtime()).resume("r1", "c1", "reviewer")

        self.store.create_session("s2", {})
        self.store.begin_run("s2", "r2")
        self.store.finish_run("s2", "r2", "completed", {})
        with self.assertRaisesRegex(RuntimeStoreError, "approval request is not pending"):
            ApprovalResumer(self._runtime(session_id="s2")).resume(
                "r2", "missing-call", "reviewer")


if __name__ == "__main__":
    unittest.main()
