"""Judgement boundaries of the approval resume and domain receipt splits."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from oi_core.approval_resume import ApprovalResumer
from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.engine import AgentRuntime
from oi_core.policy import CapabilityPolicy, PolicyRequest, arguments_digest
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from oi_core.storage_common import encode_json
from oi_core.tools import TOOL_SPECS, ToolEffect, ToolSpec


APPROVAL_TOOL = ToolSpec("write_sample", required=("entry",),
                         capabilities=("sample.write",), effect=ToolEffect.WRITE)
APPROVAL_ARGS = {"entry": "candidate"}
READ_FILES_TOOL = ToolSpec("read_files", required=("paths",),
                           capabilities=("file.read",), effect=ToolEffect.READ)


class _UnusedModel:
    def complete(self, _messages):
        raise AssertionError("the approved continuation must not call the model")

    def format_tool_results(self, _results):
        raise AssertionError("the approved continuation must not format results")


class _UnusedTools:
    def execute(self, _call):
        raise AssertionError("the approved continuation must not execute tools")


class _SyntheticToolModel:
    def __init__(self, call=None):
        self.call = call

    def complete(self, _messages):
        if self.call is None:
            raise AssertionError("the approved continuation must not call the model")
        return ModelResponse(
            tool_calls=(self.call,),
            history_items=({"role": "assistant", "tool_call_id": self.call.id},),
        )

    def format_tool_results(self, results):
        return [{"role": "tool", "tool_call_id": result.call_id,
                 "content": result.output} for result in results]


class _CaptureReadFiles:
    def __init__(self):
        self.calls = []

    def execute(self, call):
        self.calls.append(dict(call.arguments))
        return ToolResult(call.id, call.name, "captured files", "completed")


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
            policy=CapabilityPolicy(
                set(), workspace="C:/work", version="policy-7"),
            workspace="C:/work", session_id=session_id, journal=self.store,
        )

    def _events(self, kind):
        return [event for event in self.store.list_events("s1")
                if event["kind"] == kind]

    def test_normalized_approval_preserves_original_and_resumes_approved_arguments(self):
        original_arguments = {"paths": "README.md"}
        approved_arguments = {"paths": ["README.md"]}
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        original_call = ToolCall("c-read-files", READ_FILES_TOOL.name, original_arguments)
        response = ModelResponse(
            tool_calls=(original_call,),
            history_items=({"role": "assistant", "tool_call_id": original_call.id},),
        )
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [original_call])

        approved_call = ToolCall(original_call.id, READ_FILES_TOOL.name, approved_arguments)
        policy = CapabilityPolicy(
            set(), approval_required=set(READ_FILES_TOOL.capabilities),
            workspace="C:/work", version="policy-7",
        )
        decision = policy.authorize(PolicyRequest(
            "s1", "r1", "C:/work", approved_call, READ_FILES_TOOL))
        self.store.record_approval_request(
            "s1", "r1", approved_call, decision,
            original_arguments=original_arguments,
        )
        self.store.record_approval_request(
            "s1", "r1", approved_call, decision,
            original_arguments=original_arguments,
        )

        changed_call = ToolCall(original_call.id, READ_FILES_TOOL.name,
                                {"paths": ["other.md"]})
        changed_decision = policy.authorize(PolicyRequest(
            "s1", "r1", "C:/work", changed_call, READ_FILES_TOOL))
        with self.assertRaisesRegex(RuntimeStoreError, "conflicting approval request"):
            self.store.record_approval_request(
                "s1", "r1", changed_call, changed_decision,
                original_arguments=original_arguments,
            )
        with self.assertRaisesRegex(RuntimeStoreError, "does not match a pending tool invocation"):
            self.store.record_approval_request(
                "s1", "r1", approved_call, decision,
                original_arguments={"paths": "different.md"},
            )
        changed_context = CapabilityPolicy(
            set(), approval_required=set(READ_FILES_TOOL.capabilities),
            workspace="C:/other", version="policy-8",
        )
        context_decision = changed_context.authorize(PolicyRequest(
            "s1", "r1", "C:/other", approved_call, READ_FILES_TOOL))
        with self.assertRaisesRegex(RuntimeStoreError, "conflicting approval request"):
            self.store.record_approval_request(
                "s1", "r1", approved_call, context_decision,
                original_arguments=original_arguments,
            )

        result = ToolResult(
            original_call.id, READ_FILES_TOOL.name,
            "Approval required; tool was not executed", "approval_required",
            "explicit approval required",
        )
        self.store.finish_tool_call("r1", result)
        self.store.commit_tool_results("s1", "r1", [result], [{
            "role": "tool", "tool_call_id": original_call.id, "content": result.output,
        }])
        self.store.finish_run("s1", "r1", "waiting_approval", {"turns": 1})

        approval = self.store.list_approval_requests("r1")[0]
        self.assertEqual(approval["original_arguments"], original_arguments)
        self.assertEqual(approval["arguments"], approved_arguments)
        self.assertEqual(approval["arguments_sha256"], arguments_digest(approved_call))
        stored_original = self.store._db.execute(
            "SELECT arguments_json FROM tool_invocations WHERE run_id=? AND call_id=?",
            ("r1", original_call.id),
        ).fetchone()["arguments_json"]
        self.assertEqual(json.loads(stored_original), original_arguments)

        continuation = self.store.begin_approval_resume(
            "s1", "r1", original_call.id, "resume-r1", "reviewer",
            "C:/work", "policy-7",
        )
        self.assertEqual(continuation["call"], {
            "id": original_call.id, "name": READ_FILES_TOOL.name,
            "arguments": approved_arguments,
        })

    def test_runtime_approval_resume_executes_saved_normalized_arguments(self):
        self.store.create_session("s1", {})
        original_arguments = {"paths": "README.md"}
        approved_arguments = {"paths": ["README.md"]}
        spec = TOOL_SPECS["read_files"]
        call = ToolCall("c-read-files-e2e", spec.name, original_arguments)
        tools = _CaptureReadFiles()
        policy = CapabilityPolicy(
            set(), approval_required=set(spec.capabilities),
            workspace="C:/work", version="policy-7")
        runtime = AgentRuntime(
            _SyntheticToolModel(call), tools,
            [{"role": "user", "content": "Read README.md"}],
            tool_specs={spec.name: spec}, policy=policy, workspace="C:/work",
            session_id="s1", journal=self.store, max_turns=1, diagnostics=False,
        )

        pending = runtime.run()

        self.assertEqual(pending.status.value, "waiting_approval")
        self.assertEqual(tools.calls, [])
        approval = self.store.list_approval_requests(pending.run_id)[0]
        self.assertEqual(approval["original_arguments"], original_arguments)
        self.assertEqual(approval["arguments"], approved_arguments)
        self.assertEqual(approval["arguments_sha256"], arguments_digest(
            ToolCall(call.id, spec.name, approved_arguments)))

        resume_runtime = AgentRuntime(
            _SyntheticToolModel(), tools, [],
            tool_specs={spec.name: spec},
            policy=CapabilityPolicy(
                set(), approval_required=set(spec.capabilities),
                workspace="C:/work", version="policy-7"),
            workspace="C:/work", session_id="s1", journal=self.store,
            diagnostics=False,
        )
        resumed = ApprovalResumer(resume_runtime).resume(
            pending.run_id, call.id, "reviewer")

        self.assertEqual(resumed.status.value, "completed")
        self.assertEqual(tools.calls, [approved_arguments])
        self.assertEqual(self.store.list_approval_requests(pending.run_id)[0]["status"],
                         "consumed")

    def test_schema_v11_migration_keeps_legacy_approval_resumable(self):
        legacy_path = Path(self.temp.name) / "schema11.sqlite3"
        arguments = {"paths": "README.md"}
        call = ToolCall("c-old", "read_files", arguments)
        db = sqlite3.connect(legacy_path)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript("""
                CREATE TABLE schema_meta (version INTEGER NOT NULL);
                INSERT INTO schema_meta VALUES (11);
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,status TEXT NOT NULL,metadata_json TEXT NOT NULL,
                    created_at REAL NOT NULL,updated_at REAL NOT NULL);
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES sessions(id),
                    task_id TEXT NOT NULL DEFAULT '',status TEXT NOT NULL,
                    started_at REAL NOT NULL,ended_at REAL,outcome_json TEXT);
                CREATE TABLE tool_invocations (
                    run_id TEXT NOT NULL REFERENCES runs(id),call_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,turn_id TEXT NOT NULL,name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,arguments_parse_status TEXT,
                    domain TEXT NOT NULL DEFAULT '',domain_operation_id TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,result_json TEXT,started_at REAL,completed_at REAL,
                    PRIMARY KEY(run_id,call_id));
                CREATE TABLE approval_requests (
                    session_id TEXT NOT NULL REFERENCES sessions(id),run_id TEXT NOT NULL,
                    call_id TEXT NOT NULL,tool_name TEXT NOT NULL,
                    arguments_sha256 TEXT NOT NULL,workspace TEXT NOT NULL,
                    policy_version TEXT NOT NULL,required_capabilities_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('pending','approved','rejected','consumed','invalidated')),
                    approved_by TEXT,resumed_run_id TEXT REFERENCES runs(id),
                    created_at REAL NOT NULL,updated_at REAL NOT NULL,
                    PRIMARY KEY(run_id,call_id),
                    FOREIGN KEY(run_id,call_id)
                        REFERENCES tool_invocations(run_id,call_id));
            """)
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                       ("s1", "waiting_approval", "{}", 1.0, 1.0))
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)",
                       ("r1", "s1", "", "waiting_approval", 1.0, None, None))
            db.execute("""INSERT INTO tool_invocations
                (run_id,call_id,ordinal,turn_id,name,arguments_json,arguments_parse_status,
                 domain,domain_operation_id,state,result_json,started_at,completed_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       ("r1", call.id, 0, "t1", call.name, encode_json(arguments),
                        "success", "", "", "not_started_result_committed",
                        encode_json({"status": "approval_required"}), None, 1.0))
            db.execute("""INSERT INTO approval_requests
                (session_id,run_id,call_id,tool_name,arguments_sha256,workspace,
                 policy_version,required_capabilities_json,status,approved_by,resumed_run_id,
                 created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       ("s1", "r1", call.id, call.name, arguments_digest(call),
                        "C:/work", "policy-7", '["file.read"]', "pending", None,
                        None, 1.0, 1.0))
            db.commit()
        finally:
            db.close()

        legacy_store = SQLiteRuntimeStore(legacy_path)
        try:
            version = legacy_store._db.execute(
                "SELECT version FROM schema_meta").fetchone()[0]
            columns = {row["name"] for row in legacy_store._db.execute(
                "PRAGMA table_info(approval_requests)").fetchall()}
            saved = legacy_store._db.execute(
                "SELECT approved_arguments_json FROM approval_requests "
                "WHERE run_id=? AND call_id=?", ("r1", call.id)).fetchone()
            self.assertEqual(version, 12)
            self.assertIn("approved_arguments_json", columns)
            self.assertIsNone(saved["approved_arguments_json"])
            approval = legacy_store.list_approval_requests("r1")[0]
            self.assertEqual(approval["original_arguments"], arguments)
            self.assertEqual(approval["arguments"], arguments)
            continuation = legacy_store.begin_approval_resume(
                "s1", "r1", call.id, "resume-r1", "reviewer", "C:/work", "policy-7")
            self.assertEqual(continuation["call"], {
                "id": call.id, "name": call.name, "arguments": arguments,
            })
        finally:
            legacy_store.close()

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
