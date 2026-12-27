from __future__ import annotations

import os
import tempfile
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from oi_core.contracts import (ModelResponse, ProtocolError, RunRequest,
                                     RuntimeEvent, ToolCall, ToolResult)
from oi_core.policy import CapabilityPolicy, PolicyRequest, arguments_digest
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from oi_core.storage_common import RequestIdConflict, encode_json
from oi_core.storage.sqlite_util import (
    checkpoint_sqlite, checkpoint_wal, open_sqlite,
)
from oi_core.tools import ToolEffect, ToolSpec


APPROVAL_TOOL = ToolSpec("write_sample", required=("entry",),
                         capabilities=("sample.write",), effect=ToolEffect.WRITE)
APPROVAL_ARGS = {"entry": "candidate"}


def _per_user_data_root(root: Path) -> dict[str, str]:
    """Point the per-user data root at a temporary directory on any platform."""
    if os.name == "nt":
        return {"LOCALAPPDATA": str(root)}
    return {"XDG_DATA_HOME": str(root)}


class RuntimeStorageTests(unittest.TestCase):
    def test_default_path_uses_a_recovered_copy_when_primary_wal_is_unreadable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            primary = root / "oi-core" / "runtime.sqlite3"
            primary.parent.mkdir(parents=True)
            con = sqlite3.connect(primary)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("CREATE TABLE marker(value TEXT)")
            con.execute("INSERT INTO marker VALUES ('wal-only')")
            con.commit()
            real_connect = sqlite3.connect

            def connect(path, *args, **kwargs):
                if Path(path) == primary:
                    raise sqlite3.OperationalError(
                        "unable to open database file")
                return real_connect(path, *args, **kwargs)

            env = {**_per_user_data_root(root), "OI_DATA_DIR": "", "OI_LEGACY_APP_DIR": ""}
            with patch.dict(os.environ, env), \
                    patch("oi_core.storage._core.sqlite3.connect",
                          side_effect=connect):
                path = SQLiteRuntimeStore.default_path()
            con.close()
            self.assertEqual(path, primary.with_name("runtime_recovered.sqlite3"))
            self.assertTrue(path.is_file())
            recovered = sqlite3.connect(path)
            try:
                self.assertEqual(
                    recovered.execute("SELECT value FROM marker").fetchone()[0],
                    "wal-only",
                )
            finally:
                recovered.close()

    def test_default_path_honors_oi_data_dir_and_legacy_app_dir(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            custom = root / "custom-data"
            with patch.dict(os.environ, {"OI_DATA_DIR": str(custom)}):
                self.assertEqual(
                    SQLiteRuntimeStore.default_path(),
                    custom / "runtime.sqlite3",
                )

            legacy_db = root / "legacy-app" / "runtime.sqlite3"
            legacy_db.parent.mkdir(parents=True)
            con = sqlite3.connect(legacy_db)
            con.execute("CREATE TABLE marker(value TEXT)")
            con.commit()
            con.close()
            env = {
                **_per_user_data_root(root),
                "OI_DATA_DIR": "",
                "OI_LEGACY_APP_DIR": "legacy-app",
            }
            with patch.dict(os.environ, env):
                self.assertEqual(SQLiteRuntimeStore.default_path(), legacy_db)

    def test_open_sqlite_configures_wal_and_read_only_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            db_path = Path(temporary) / "sample.sqlite3"
            rw = open_sqlite(db_path, busy_timeout_ms=3210, wal=True, synchronous="FULL")
            try:
                self.assertEqual(rw.execute("PRAGMA busy_timeout").fetchone()[0], 3210)
                self.assertEqual(
                    str(rw.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                    "wal",
                )
                self.assertEqual(
                    rw.execute("PRAGMA journal_size_limit").fetchone()[0], 0)
                self.assertEqual(rw.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                rw.execute("CREATE TABLE items(val TEXT)")
                rw.execute("INSERT INTO items VALUES ('ok')")
                rw.commit()
            finally:
                rw.close()

            ro = open_sqlite(db_path, busy_timeout_ms=1234, read_only=True)
            try:
                self.assertEqual(ro.execute("PRAGMA busy_timeout").fetchone()[0], 1234)
                row = ro.execute("SELECT val FROM items").fetchone()
                self.assertEqual(row["val"], "ok")
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO items VALUES ('blocked')")
            finally:
                ro.close()

    def test_checkpoint_helpers_fail_safely_for_unavailable_databases(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            missing = root / "missing.sqlite3"
            self.assertFalse(checkpoint_sqlite(missing))
            self.assertFalse(missing.exists())

            corrupt = root / "corrupt.sqlite3"
            corrupt.write_bytes(b"not a sqlite database")
            before = corrupt.read_bytes()
            self.assertFalse(checkpoint_sqlite(corrupt))
            self.assertEqual(corrupt.read_bytes(), before)

            database = root / "readonly.sqlite3"
            writer = open_sqlite(database, wal=True)
            try:
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE items(val TEXT)")
                writer.execute("INSERT INTO items VALUES ('pending')")
                writer.commit()
                self.assertGreater(Path(str(database) + "-wal").stat().st_size, 0)
                reader = open_sqlite(database, read_only=True)
                try:
                    self.assertFalse(checkpoint_wal(reader))
                finally:
                    reader.close()
            finally:
                writer.close()

    def test_checkpoint_wal_restores_busy_timeout_after_success_and_busy(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "busy-timeout.sqlite3"
            writer = open_sqlite(database, busy_timeout_ms=3210, wal=True)
            reader = None
            try:
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE items(val TEXT)")
                writer.commit()
                self.assertTrue(checkpoint_wal(writer))
                self.assertEqual(
                    writer.execute("PRAGMA busy_timeout").fetchone()[0], 3210)

                reader = sqlite3.connect(database, timeout=0.1)
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM items").fetchone()
                writer.execute("INSERT INTO items VALUES ('pending')")
                writer.commit()
                self.assertFalse(checkpoint_wal(writer))
                self.assertEqual(
                    writer.execute("PRAGMA busy_timeout").fetchone()[0], 3210)

                reader.close()
                reader = None
                self.assertTrue(checkpoint_wal(writer))
                self.assertEqual(
                    writer.execute("PRAGMA busy_timeout").fetchone()[0], 3210)
            finally:
                if reader is not None:
                    reader.close()
                writer.close()

    def test_checkpoint_sqlite_forwards_timeout_to_checkpoint(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "timeout.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE items(value TEXT)")
            connection.commit()
            connection.close()

            with patch("oi_core.storage.sqlite_util.checkpoint_wal",
                       return_value=False) as checkpoint:
                self.assertFalse(checkpoint_sqlite(database, timeout=0.25))

            self.assertEqual(checkpoint.call_args.kwargs["timeout"], 0.25)

    def test_checkpoint_sqlite_rejects_a_direct_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "target.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute("CREATE TABLE items(value TEXT)")
            connection.commit()
            connection.close()
            link = root / "linked.sqlite3"
            try:
                link.symlink_to(database)
            except (NotImplementedError, OSError) as exc:
                self.skipTest(f"file symlinks are unavailable: {exc}")

            with patch.object(Path, "resolve",
                              side_effect=AssertionError("symlink was resolved")):
                self.assertFalse(checkpoint_sqlite(link))

    def test_close_is_fast_with_a_reader_and_recovers_committed_wal_data(self):
        store = self.store
        connection = store._db
        store._db.execute("PRAGMA wal_autocheckpoint=0")
        store.create_session("before", {})
        reader = sqlite3.connect(self.path, timeout=0.1)
        try:
            reader.execute("BEGIN")
            reader.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            store.create_session("committed-in-wal", {})

            started = time.monotonic()
            store.close()
            self.assertLess(time.monotonic() - started, 1.0)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")
        finally:
            reader.close()

        self.store = SQLiteRuntimeStore(self.path)
        self.assertIsNotNone(self.store.get_session("committed-in-wal"))
        self.assertEqual(
            self.store._db.execute("PRAGMA integrity_check").fetchone()[0],
            "ok")

    def test_checkpoint_sqlite_returns_false_while_a_reader_holds_the_wal(self):
        with tempfile.TemporaryDirectory() as temporary:
            database = Path(temporary) / "busy.sqlite3"
            writer = sqlite3.connect(database, timeout=0.1)
            reader = None
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE items(val TEXT)")
                writer.commit()
                reader = sqlite3.connect(database, timeout=0.1)
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM items").fetchone()
                writer.execute("INSERT INTO items VALUES ('pending')")
                writer.commit()
                self.assertGreater(
                    Path(str(database) + "-wal").stat().st_size, 0)
                self.assertFalse(checkpoint_sqlite(database, timeout=0.01))
                reader.close()
                reader = None
                self.assertTrue(checkpoint_sqlite(database))
            finally:
                if reader is not None:
                    reader.close()
                writer.close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "runtime.sqlite3"
        self.store = SQLiteRuntimeStore(self.path)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _create_waiting_approval(self):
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
        result = ToolResult("c1", APPROVAL_TOOL.name, "Approval required; tool was not executed",
                            "approval_required", "explicit approval required")
        self.store.finish_tool_call("r1", result)
        self.store.commit_tool_results("s1", "r1", [result],
                                       [{"role": "tool", "tool_call_id": "c1",
                                         "content": result.output}])
        self.store.finish_run("s1", "r1", "waiting_approval", {"turns": 1})
        return call

    def test_wal_and_messages_are_durable_in_order(self):
        self.store.create_session("s1", {"domain": "chat"}, [{"role": "system", "content": "p"}])
        self.store.append_messages("s1", [{"role": "user", "content": "first"},
                                           {"role": "user", "content": "second"}])
        wal_path = Path(str(self.path) + "-wal")
        self.assertGreater(wal_path.stat().st_size, 0)
        self.store.close()
        self.assertTrue(
            not wal_path.exists() or wal_path.stat().st_size == 0)
        self.store = SQLiteRuntimeStore(self.path)
        self.assertEqual(self.store._db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.store._db.execute("PRAGMA synchronous").fetchone()[0], 1)
        self.assertEqual(
            self.store._db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual([item["content"] for item in self.store.load_messages("s1")],
                         ["p", "first", "second"])

    def test_ui_events_replay_in_bounded_order_from_a_durable_cursor(self):
        self.store.create_session("s1", {})
        first = self.store.append_ui_event("s1", {"kind": "you", "text": "one"})
        self.store.append_ui_event("s1", {"kind": "tool", "name": "read_file"})
        self.store.append_ui_event("s1", {"kind": "answer", "text": "done"})

        page = self.store.ui_events_after("s1", after=0, limit=2)
        self.assertEqual([event["sequence"] for event in page["events"]], [1, 2])
        self.assertTrue(page["has_more"])
        tail = self.store.ui_events_after("s1", after=page["cursor"], limit=2)
        self.assertEqual([event["kind"] for event in tail["events"]], ["answer"])
        self.assertFalse(tail["has_more"])
        self.assertEqual(first["sequence"], 1)
        self.assertEqual(self.store.ui_events_after("s1", after=99)["events"][0]["sequence"], 1)

    def test_latest_ui_event_sequence_reads_a_durable_high_watermark(self):
        self.store.create_session("s1", {})
        self.assertEqual(self.store.latest_ui_event_sequence("s1"), 0)
        self.store.append_ui_event("s1", {"kind": "error", "text": "old"})
        self.store.append_ui_event("s1", {"kind": "answer", "text": "done"})

        self.assertEqual(self.store.latest_ui_event_sequence("s1"), 2)
        with self.assertRaises(RuntimeStoreError):
            self.store.latest_ui_event_sequence("missing")

    def test_schema_v1_migrates_additively_to_session_input_storage(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            db.execute("INSERT INTO schema_meta VALUES (1)")
            db.commit()
        finally:
            db.close()
        self.store = SQLiteRuntimeStore(self.path)

        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]
        table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='ui_events'").fetchone()
        input_table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='session_inputs'").fetchone()
        approval_table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='approval_requests'").fetchone()
        self.assertEqual(version, 12)
        self.assertIsNotNone(table)
        self.assertIsNotNone(input_table)
        self.assertIsNotNone(approval_table)

    def test_schema_v6_adds_domain_operation_binding_columns(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE schema_meta (version INTEGER NOT NULL);
            INSERT INTO schema_meta VALUES (6);
            CREATE TABLE tool_invocations (
                run_id TEXT NOT NULL, call_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                turn_id TEXT NOT NULL, name TEXT NOT NULL, arguments_json TEXT NOT NULL,
                state TEXT NOT NULL, result_json TEXT, started_at REAL, completed_at REAL,
                PRIMARY KEY(run_id, call_id));
        """)
        db.close()

        self.store = SQLiteRuntimeStore(self.path)

        columns = {row["name"] for row in self.store._db.execute(
            "PRAGMA table_info(tool_invocations)").fetchall()}
        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]
        self.assertIn("domain", columns)
        self.assertIn("domain_operation_id", columns)
        self.assertEqual(version, 12)

    def test_tool_domain_operation_binding_is_durably_saved(self):
        self.store.create_session("s1", {"domain": "research"})
        self.store.begin_run("s1", "r1")
        call = ToolCall("call-1", "read_source", {"source_id": "S1"},
                        domain="research", domain_operation_id="R1:2:call-1")
        response = ModelResponse(tool_calls=(call,),
                                 history_items=({"role": "assistant", "tool_call_id": "call-1"},))

        self.store.commit_model_response("s1", "r1", "turn-1", response)

        bindings = self.store.domain_operation_bindings("r1")
        self.assertEqual(bindings, [{
            "session_id": "s1", "run_id": "r1", "call_id": "call-1",
            "name": "read_source", "domain": "research",
            "operation_id": "R1:2:call-1", "state": "prepared",
        }])

    def test_tool_call_requires_domain_and_operation_id_as_a_pair(self):
        with self.assertRaisesRegex(ValueError, "domain and domain operation id"):
            ToolCall("call-1", "read_source", {}, domain="research")

    def test_schema_v2_migrates_to_pending_input_storage(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            db.execute("INSERT INTO schema_meta VALUES (2)")
            db.commit()
        finally:
            db.close()
        self.store = SQLiteRuntimeStore(self.path)
        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]
        table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='session_inputs'").fetchone()
        self.assertEqual(version, 12)
        self.assertIsNotNone(table)

    def test_schema_v3_migrates_to_durable_approval_requests(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            db.execute("INSERT INTO schema_meta VALUES (3)")
            db.commit()
        finally:
            db.close()
        self.store = SQLiteRuntimeStore(self.path)
        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]
        table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='approval_requests'").fetchone()
        self.assertEqual(version, 12)
        self.assertIsNotNone(table)

    def test_schema_v4_migrates_to_approval_resume_link(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            db.execute("INSERT INTO schema_meta VALUES (4)")
            db.execute("""CREATE TABLE approval_requests (
                session_id TEXT NOT NULL,run_id TEXT NOT NULL,call_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,arguments_sha256 TEXT NOT NULL,workspace TEXT NOT NULL,
                policy_version TEXT NOT NULL,required_capabilities_json TEXT NOT NULL,
                status TEXT NOT NULL,approved_by TEXT,created_at REAL NOT NULL,
                updated_at REAL NOT NULL,PRIMARY KEY(run_id,call_id))""")
            db.commit()
        finally:
            db.close()
        self.store = SQLiteRuntimeStore(self.path)
        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]
        columns = {row["name"] for row in self.store._db.execute(
            "PRAGMA table_info(approval_requests)").fetchall()}
        self.assertEqual(version, 12)
        self.assertIn("resumed_run_id", columns)

    def test_schema_v5_migrates_run_request_fields(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            db.execute("INSERT INTO schema_meta VALUES (5)")
            db.execute("""CREATE TABLE sessions (
                id TEXT PRIMARY KEY,status TEXT NOT NULL,metadata_json TEXT NOT NULL,
                created_at REAL NOT NULL,updated_at REAL NOT NULL)""")
            db.execute("""CREATE TABLE runs (
                id TEXT PRIMARY KEY,session_id TEXT NOT NULL,status TEXT NOT NULL,
                started_at REAL NOT NULL,ended_at REAL,outcome_json TEXT)""")
            db.execute("""CREATE TABLE session_inputs (
                input_id TEXT PRIMARY KEY,session_id TEXT NOT NULL,ordinal INTEGER NOT NULL,
                kind TEXT NOT NULL,text TEXT NOT NULL,status TEXT NOT NULL,
                created_at REAL NOT NULL,updated_at REAL NOT NULL,UNIQUE(session_id,ordinal))""")
            db.commit()
        finally:
            db.close()
        self.store = SQLiteRuntimeStore(self.path)

        columns = {row["name"] for row in self.store._db.execute(
            "PRAGMA table_info(session_inputs)").fetchall()}
        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]

        self.assertEqual(version, 12)
        self.assertIn("request_json", columns)
        self.assertIn("run_id", columns)

    def test_model_response_tool_ledger_events_and_finish_are_linked(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", "read_file", {"path": "README.md"}, ordinal=0)
        response = ModelResponse(text="inspect", tool_calls=(call,),
                                 history_items=({"role": "assistant", "tool_call_id": "c1"},))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [call])
        result = ToolResult("c1", "read_file", "ok", artifact_uri="artifacts/read.txt")
        self.store.finish_tool_call("r1", result)
        self.store.commit_tool_results("s1", "r1", [result],
                                       [{"role": "tool", "content": "ok"}])
        event = RuntimeEvent("e1", "s1", "r1", "t1", 77, "tool_completed", {"call_id": "c1"})
        durable = self.store.append_event(event)
        # begin_run 同事务先写 run_started（seq 1），探针事件续接为 seq 2。
        self.assertEqual(durable.sequence, 2)
        probe = next(item for item in self.store.list_events("s1")
                     if item["kind"] == "tool_completed")
        self.assertEqual(probe["payload"], {"call_id": "c1"})
        self.store.finish_run("s1", "r1", "completed", {"turns": 1})
        self.assertEqual(self.store.get_session("s1")["status"], "idle")
        invocation = self.store.list_tool_invocations("r1")[0]
        self.assertEqual(invocation["state"], "result_committed")
        self.assertEqual(invocation["result"]["artifact_uri"], "artifacts/read.txt")
        self.assertEqual(self.store.load_messages("s1")[0]["role"], "assistant")

    def test_the_ledger_stores_the_same_payload_the_result_exposes(self):
        self.store.create_session("s1", {})
        self.store.create_task("s1", "t1", "req-1", {})
        self.store.begin_run("s1", "r1", [{"role": "user", "content": "go"}],
                             task_id="t1")
        call = ToolCall("c1", "bash", {"command": "pytest"}, ordinal=0)
        self.store.commit_model_response(
            "s1", "r1", "t1",
            ModelResponse(text="run", tool_calls=(call,),
                          history_items=({"role": "assistant", "tool_call_id": "c1"},)))
        self.store.start_tool_calls("r1", [call])
        result = ToolResult("c1", "bash", "3 passed\n[exit 0]", "completed",
                            exit_code=0)
        self.store.finish_tool_call("r1", result)

        invocation = self.store.list_tool_invocations("r1")[0]
        self.assertEqual(invocation["result"], result.to_payload())
        self.assertEqual(invocation["result"]["exit_code"], 0)

    def test_a_tool_result_payload_rejects_a_non_integer_exit_code(self):
        with self.assertRaises(ProtocolError):
            ToolResult("c1", "bash", "out", "completed", exit_code="0")

    def test_approval_wait_is_durable_and_tool_is_recorded_as_not_started(self):
        self._create_waiting_approval()

        self.assertEqual(self.store.get_session("s1")["status"], "waiting_approval")
        self.assertEqual(self.store.list_tool_invocations("r1")[0]["state"],
                         "not_started_result_committed")
        approvals = self.store.list_approval_requests("r1")
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["call_id"], "c1")
        self.assertEqual(approvals[0]["arguments"], APPROVAL_ARGS)
        self.assertEqual(approvals[0]["workspace"], "C:/work")
        self.assertEqual(approvals[0]["policy_version"], "policy-7")
        self.assertEqual(approvals[0]["required_capabilities"], list(APPROVAL_TOOL.capabilities))
        self.assertEqual(approvals[0]["status"], "pending")
        self.assertEqual(approvals[0]["invocation_state"], "not_started_result_committed")
        with self.assertRaisesRegex(RuntimeStoreError, "waiting_approval"):
            self.store.begin_run("s1", "r2")

    def test_approval_record_rejects_a_decision_for_different_arguments(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", APPROVAL_TOOL.name, APPROVAL_ARGS)
        response = ModelResponse(tool_calls=(call,),
                                 history_items=({"role": "assistant", "tool_call_id": "c1"},))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [call])
        policy = CapabilityPolicy(set(), approval_required=set(APPROVAL_TOOL.capabilities),
                                  workspace="C:/work", version="policy-7")
        other_call = ToolCall("c1", APPROVAL_TOOL.name, {"entry": "different"})
        decision = policy.authorize(PolicyRequest(
            "s1", "r1", "C:/work", other_call, APPROVAL_TOOL))
        with self.assertRaisesRegex(RuntimeStoreError, "does not match the tool invocation"):
            self.store.record_approval_request("s1", "r1", call, decision)
        self.assertEqual(self.store.list_approval_requests("r1"), [])

    def test_rejecting_approval_is_durable_and_releases_the_session(self):
        self._create_waiting_approval()
        result = self.store.reject_approval_request("s1", "r1", "c1", "reviewer")

        approval = self.store.list_approval_requests("r1")[0]
        self.assertEqual(result["session_status"], "idle")
        self.assertEqual(approval["status"], "rejected")
        self.assertIn("Approval denied by reviewer", result["message"]["content"])
        self.assertEqual(self.store.get_session("s1")["status"], "idle")
        self.store.begin_run("s1", "r2")
        self.store.finish_run("s1", "r2", "completed", {})

    def test_recovery_reopens_approval_if_crash_precedes_tool_dispatch(self):
        self._create_waiting_approval()
        self.store.begin_approval_resume("s1", "r1", "c1", "resume-r1", "reviewer",
                                         "C:/work", "policy-7")
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)

        recovered = self.store.recover_interrupted("s1")
        approval = self.store.list_approval_requests("r1")[0]
        self.assertEqual(recovered, [{"run_id": "resume-r1", "session_id": "s1",
                                      "status": "waiting_approval"}])
        self.assertEqual(approval["status"], "pending")
        self.assertEqual(approval["resumed_run_id"], "resume-r1")
        self.assertEqual(self.store.get_session("s1")["status"], "waiting_approval")

    def test_recovery_marks_started_approved_tool_as_unknown_and_consumes_grant(self):
        self._create_waiting_approval()
        continuation = self.store.begin_approval_resume(
            "s1", "r1", "c1", "resume-r1", "reviewer", "C:/work", "policy-7")
        call = ToolCall(continuation["call"]["id"], continuation["call"]["name"],
                        continuation["call"]["arguments"])
        response = ModelResponse(tool_calls=(call,),
                                 history_items=({"role": "assistant",
                                                 "content": "approved continuation"},))
        self.store.commit_model_response("s1", "resume-r1", "turn-1", response)
        self.store.start_tool_calls("resume-r1", [call])
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)

        recovered = self.store.recover_interrupted("s1")
        approval = self.store.list_approval_requests("r1")[0]
        invocation = self.store.list_tool_invocations("resume-r1")[0]
        self.assertEqual(recovered[0]["status"], "needs_reconciliation")
        self.assertEqual(approval["status"], "consumed")
        self.assertEqual(invocation["state"], "unknown")
        self.assertEqual(self.store.get_session("s1")["status"], "needs_reconciliation")

    def test_recovery_marks_in_flight_side_effect_unknown_and_blocks_new_run(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", "write_file", {
            "path": "x", "content": "y", "expected_sha256": "missing"})
        response = ModelResponse(tool_calls=(call,), history_items=({"role": "assistant"},))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [call])
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)

        recovered = self.store.recover_interrupted()
        self.assertEqual(recovered, [{"run_id": "r1", "session_id": "s1",
                                      "status": "needs_reconciliation"}])
        invocation = self.store.list_tool_invocations("r1")[0]
        self.assertEqual(invocation["state"], "unknown")
        self.assertEqual(self.store.get_session("s1")["status"], "needs_reconciliation")
        with self.assertRaises(RuntimeStoreError):
            self.store.begin_run("s1", "r2")

    def _unknown_tool_run(self, calls):
        self.store.create_session("s1", {"runtime": "core-v1"}, [
            {"role": "system", "content": "rules"}])
        self.store.begin_run("s1", "r1")
        response = ModelResponse(tool_calls=tuple(calls), history_items=({
            "role": "assistant", "tool_calls": [
                {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}
                for call in calls
            ],
        },))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", calls)
        results = [ToolResult(call.id, call.name, "unknown", "failed", "timeout", True)
                   for call in calls]
        for result in results:
            self.store.finish_tool_call("r1", result)
        self.store.commit_tool_results("s1", "r1", results, [
            {"role": "tool", "tool_call_id": result.call_id, "content": result.output}
            for result in results
        ])
        self.store.finish_run("s1", "r1", "completed", {"turns": 1})

    def test_reconciliation_records_user_evidence_and_unblocks_only_after_all_unknown_calls(self):
        calls = [ToolCall("c1", "bash", {"command": "submit"}),
                 ToolCall("c2", APPROVAL_TOOL.name, APPROVAL_ARGS)]
        self._unknown_tool_run(calls)

        pending = self.store.list_reconciliation_operations("s1")
        first = self.store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "platform event 44", True, "local-user")
        middle = self.store.get_session("s1")
        first_invocation = next(item for item in self.store.list_tool_invocations("r1")
                                if item["call_id"] == "c1")
        second = self.store.reconcile_tool_call(
            "s1", "r1", "c2", "not_executed", "platform has no matching request", True,
            "local-user")

        self.assertEqual(len(pending), 2)
        self.assertEqual(pending[0]["arguments"], {"command": "submit"})
        self.assertEqual(first["session_status"], "needs_reconciliation")
        self.assertEqual(middle["status"], "needs_reconciliation")
        self.assertEqual(first_invocation["state"], "reconciled_result_committed")
        self.assertEqual(first_invocation["result"]["human_reported_outcome"], "completed")
        self.assertFalse(first_invocation["result"]["authoritative_receipt"])
        self.assertEqual(second["session_status"], "idle")
        self.assertEqual(self.store.list_runs("s1")[0]["status"], "reconciled")
        self.assertIn("platform has no matching request",
                      self.store.load_messages("s1")[-1]["content"])

    def test_reconciliation_is_idempotent_and_never_replays_the_tool(self):
        call = ToolCall("c1", "bash", {"command": "submit"})
        self._unknown_tool_run([call])
        outcome = self.store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "event=44", True, "local-user")

        repeated = self.store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "event=44", True, "local-user")

        self.assertEqual(repeated["status"], outcome["status"])
        self.assertTrue(repeated["idempotent"])
        messages = self.store.load_messages("s1")
        self.assertEqual(sum("Human reconciliation" in item.get("content", "")
                             for item in messages), 1)
        self.assertEqual(self.store.list_tool_invocations("r1")[0]["state"],
                         "reconciled_result_committed")

    def test_reconciliation_rejects_unknown_identity_and_unconfirmed_outcome(self):
        call = ToolCall("c1", "bash", {"command": "submit"})
        self._unknown_tool_run([call])
        for args in [("other", "c1", "completed", "evidence", True),
                     ("r1", "missing", "completed", "evidence", True),
                     ("r1", "c1", "completed", "evidence", False),
                     ("r1", "c1", "unknown", "evidence", True)]:
            with self.assertRaises(RuntimeStoreError):
                self.store.reconcile_tool_call("s1", *args, "local-user")
        self.assertEqual(self.store.get_session("s1")["status"], "needs_reconciliation")
        self.assertEqual(self.store.list_tool_invocations("r1")[0]["state"],
                         "unknown_result_committed")

    def test_reconciliation_and_ui_event_roll_back_as_one_transaction(self):
        self._unknown_tool_run([ToolCall("c1", "bash", {"command": "submit"})])

        with self.assertRaises(RuntimeStoreError):
            self.store.reconcile_tool_call(
                "s1", "r1", "c1", "completed", "event 42", True, "local-user",
                ui_state={"queue": [object()]})

        self.assertEqual(self.store.get_session("s1")["status"], "needs_reconciliation")
        self.assertEqual(self.store.list_tool_invocations("r1")[0]["state"],
                         "unknown_result_committed")
        self.assertFalse(any("Human reconciliation" in item.get("content", "")
                             for item in self.store.load_messages("s1")))
        self.assertEqual(self.store.ui_events_after("s1")["events"], [])

    def test_recovery_unknown_operation_can_be_reconciled_after_restart(self):
        self.store.create_session("s1", {}, [{"role": "system", "content": "rules"}])
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", "write_file", {
            "path": "x", "content": "y", "expected_sha256": "missing"})
        self.store.commit_model_response("s1", "r1", "t1", ModelResponse(
            tool_calls=(call,), history_items=({"role": "assistant"},)))
        self.store.start_tool_calls("r1", [call])
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)
        self.store.recover_interrupted()

        reconciled = self.store.reconcile_tool_call(
            "s1", "r1", "c1", "not_executed", "host audit shows no write", True,
            "local-user")

        self.assertEqual(reconciled["session_status"], "idle")
        self.assertEqual(self.store.list_tool_invocations("r1")[0]["state"],
                         "reconciled_result_committed")

    def test_reconciliation_repairs_known_sibling_results_before_unblocking(self):
        self.store.create_session("s1", {"runtime": "core-v1"}, [
            {"role": "system", "content": "rules"}])
        self.store.begin_run("s1", "r1")
        calls = [ToolCall("c1", "bash", {"command": "remote"}),
                 ToolCall("c2", "read_file", {"path": "result.txt"})]
        response = ModelResponse(tool_calls=tuple(calls), history_items=({
            "role": "assistant", "tool_calls": [
                {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}
                for call in calls
            ],
        },))
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", calls)
        self.store.finish_tool_call("r1", ToolResult(
            "c1", "bash", "remote outcome unknown", "failed", "connection lost", True))
        self.store.finish_tool_call("r1", ToolResult("c2", "read_file", "known output"))
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)
        self.store.recover_interrupted("s1")

        # 批未提交的 executed 残留同样改判未决；先收口 c1，c2 仍阻塞会话，
        # 不会被静默提升为已落账终态。
        self.store.reconcile_tool_call(
            "s1", "r1", "c1", "completed", "checked external record", True, "local-user")

        invocations = self.store.list_tool_invocations("r1")
        self.assertEqual([item["state"] for item in invocations], [
            "reconciled_result_committed", "unknown_result_committed"])
        self.assertEqual(self.store.get_session("s1")["status"], "needs_reconciliation")

        self.store.reconcile_tool_call(
            "s1", "r1", "c2", "completed", "read-only output already in ledger", True,
            "local-user")

        invocations = self.store.list_tool_invocations("r1")
        self.assertEqual([item["state"] for item in invocations], [
            "reconciled_result_committed", "reconciled_result_committed"])
        self.assertEqual(self.store.get_session("s1")["status"], "idle")

    def test_interrupted_before_tools_is_not_misreported_as_completed(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        self.store.close()
        self.store = SQLiteRuntimeStore(self.path)
        self.assertEqual(self.store.recover_interrupted()[0]["status"], "interrupted")
        self.assertEqual(self.store.get_session("s1")["status"], "interrupted")

    def test_recovery_skips_a_session_with_a_live_process_lease(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        root = Path(__file__).resolve().parents[3]
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (
            str(root / "harness" / "src"), env.get("PYTHONPATH", ""))))
        child = subprocess.run(
            [sys.executable, "-c",
             "from oi_core.resources.leases import SessionLeaseRegistry; "
             "import sys; r=SessionLeaseRegistry(sys.argv[1]); "
             "print(r.try_acquire(sys.argv[2]))",
             str(self.path) + ".leases", "s1"],
            capture_output=True, text=True, check=True, timeout=10,
            cwd=root, env=env)
        self.assertEqual(child.stdout.strip(), "False")
        other = SQLiteRuntimeStore(self.path)
        try:
            self.assertEqual(other.recover_interrupted("s1"), [])
            self.assertEqual(other.get_session("s1")["status"], "running")
            with self.assertRaisesRegex(RuntimeStoreError, "active process owner"):
                other.begin_run("s1", "r2")
            self.store.close()
            self.assertEqual(other.recover_interrupted("s1")[0]["status"], "interrupted")
        finally:
            other.close()

    def test_invalid_finish_does_not_release_the_live_session_lease(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        other = SQLiteRuntimeStore(self.path)
        try:
            with self.assertRaises(RuntimeStoreError):
                self.store.finish_run("s1", "stale-run", "completed", {})
            self.assertEqual(other.recover_interrupted("s1"), [])
            self.store.finish_run("s1", "r1", "completed", {})
            self.assertEqual(self.store.get_session("s1")["status"], "idle")
        finally:
            other.close()

    def test_starting_user_message_and_run_claim_are_atomic(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1", [{"role": "user", "content": "hello"}])
        self.assertEqual(self.store.load_messages("s1")[0]["content"], "hello")
        with self.assertRaises(RuntimeStoreError):
            self.store.append_messages("s1", [{"role": "user", "content": "racing"}],
                                       source="user")
        with self.assertRaises(RuntimeStoreError):
            self.store.append_messages("s1", [{"role": "user", "content": "wrong owner"}],
                                       run_id="r2", source="steer")

    def test_domain_event_is_durable_and_only_appended_after_run_finishes(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        with self.assertRaisesRegex(RuntimeStoreError, "precede runtime run completion"):
            self.store.append_run_event("s1", "r1", "ctf_tool_results_applied",
                                        {"call_ids": ["call-1"]})
        self.store.finish_run("s1", "r1", "completed", {})

        event = self.store.append_run_event(
            "s1", "r1", "ctf_tool_results_applied", {"call_ids": ["call-1"]})

        # run_started（seq 1）、run_finished（seq 2）同事务先落，域事件续接为 seq 3。
        self.assertEqual(event["sequence"], 3)
        domain_event = next(item for item in self.store.list_events("s1")
                           if item["kind"] == "ctf_tool_results_applied")
        self.assertEqual(domain_event["payload"], {"call_ids": ["call-1"]})

    def test_domain_event_mirror_is_idempotent_and_rejects_identity_reuse(self):
        source_hash = "a" * 64
        payload = {"source_event_id": "event-12",
                   "source_event_sha256": source_hash,
                   "source_kind": "human_accept",
                   "accepted": True, "report_sha256": "b" * 64}
        event = self.store.record_domain_event(
            "research", "research-run-1", "event-12", "human_accept",
            source_hash, payload,
        )

        duplicate = self.store.record_domain_event(
            "research", "research-run-1", "event-12", "human_accept",
            source_hash, payload,
        )

        self.assertEqual(duplicate, event)
        self.assertEqual(self.store.list_domain_events("research", "research-run-1"),
                         [event])
        with self.assertRaisesRegex(RuntimeStoreError, "different content"):
            self.store.record_domain_event(
                "research", "research-run-1", "event-12", "human_accept",
                source_hash, {**payload, "report_sha256": "c" * 64},
            )

    def test_schema_v7_adds_domain_event_mirror(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        try:
            db.execute("CREATE TABLE schema_meta (version INTEGER NOT NULL)")
            db.execute("INSERT INTO schema_meta VALUES (7)")
            db.commit()
        finally:
            db.close()

        self.store = SQLiteRuntimeStore(self.path)

        version = self.store._db.execute("SELECT version FROM schema_meta").fetchone()[0]
        table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='domain_events'").fetchone()
        self.assertEqual(version, 12)
        self.assertIsNotNone(table)

    def test_domain_receipt_ack_is_idempotent_and_requires_a_superseding_hash(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        call = ToolCall("c1", "update_plan", {"plan": "preserve"},
                        domain="research", domain_operation_id="research-op-1")
        response = ModelResponse(
            tool_calls=(call,),
            history_items=({"role": "assistant", "tool_call_id": "c1"},),
        )
        self.store.commit_model_response("s1", "r1", "t1", response)
        self.store.start_tool_calls("r1", [call])
        result = ToolResult("c1", "update_plan", '{"saved":true}', "executed")
        self.store.finish_tool_call("r1", result)
        self.store.commit_tool_results("s1", "r1", [result], [
            {"role": "tool", "tool_call_id": "c1", "content": result.output},
        ])
        self.store.finish_run("s1", "r1", "needs_reconciliation", {})

        first_payload = {"domain": "research", "operation_id": "research-op-1",
                         "status": "unknown", "result": {"reason": "missing receipt"}}
        first = self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "research-op-1", "unknown", first_payload,
        )
        repeated = self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "research-op-1", "unknown", first_payload,
        )
        self.assertFalse(first["idempotent"])
        self.assertTrue(repeated["idempotent"])
        with self.assertRaisesRegex(RuntimeStoreError, "supersede"):
            self.store.record_domain_receipt(
                "s1", "r1", "c1", "research", "research-op-1",
                "reconciled", {"domain": "research", "operation_id": "research-op-1",
                               "status": "reconciled", "result": {"evidence": "checked"}},
            )

        reconciled_payload = {"domain": "research", "operation_id": "research-op-1",
                              "status": "reconciled", "result": {"evidence": "checked"}}
        reconciled = self.store.record_domain_receipt(
            "s1", "r1", "c1", "research", "research-op-1", "reconciled",
            reconciled_payload, supersedes_sha256=first["receipt_sha256"],
        )

        self.assertFalse(reconciled["idempotent"])
        self.assertEqual(reconciled["supersedes_sha256"], first["receipt_sha256"])
        self.assertEqual(self.store.domain_receipt_head("r1", "c1"), {
            "domain": "research", "operation_id": "research-op-1",
            "receipt_status": "reconciled",
            "receipt_sha256": reconciled["receipt_sha256"],
            "supersedes_sha256": first["receipt_sha256"], "call_id": "c1",
        })
        self.assertEqual(sum(event["kind"] == "domain_receipt_recorded"
                             for event in self.store.list_events("s1")), 2)

    def test_accepted_inputs_restore_and_consume_with_their_messages(self):
        self.store.create_session("s1", {}, [{"role": "system", "content": "prompt"}])
        self.store.append_session_input("s1", "queued-1", "queue", "later", {
            "kind": "queued", "text": "later"})
        self.store.promote_session_input("s1", "queued-1", {
            "kind": "steer", "text": "later", "status": "promoted"})
        self.store.append_session_input("s1", "active-1", "active", "hello", {
            "kind": "you", "text": "hello"})

        with self.assertRaisesRegex(RuntimeStoreError, "does not match"):
            self.store.begin_run("s1", "r1", [{"role": "user", "content": "wrong"}],
                                 input_id="active-1")
        self.assertEqual(self.store.pending_session_inputs("s1")[-1]["input_id"], "active-1")

        self.store.begin_run("s1", "r1", [{"role": "user", "content": "hello"}],
                             input_id="active-1")
        self.assertEqual(self.store.pending_session_inputs("s1"), [
            {"input_id": "queued-1", "ordinal": 1, "kind": "steer", "text": "later"}])
        self.store.append_input_message("s1", "r1", "queued-1", {
            "role": "user", "content": "later"})
        self.assertEqual(self.store.pending_session_inputs("s1"), [])
        self.assertEqual([message["content"] for message in self.store.load_messages("s1")],
                         ["prompt", "hello", "later"])
        self.store.finish_run("s1", "r1", "completed", {})

    def test_run_requests_are_idempotent_persisted_and_linked_to_one_run(self):
        self.store.create_session("s1", {})
        request = RunRequest(
            request_id="client-request-1", session_id="s1", operation="send",
            input_text="hello", max_turns=6, max_request_attempts=8,
            max_model_tokens=24000, timeout_seconds=120,
        )
        event, inserted = self.store.append_session_input(
            "s1", request.request_id, "active", request.input_text,
            {"kind": "you", "text": request.input_text}, request=request)
        duplicate, duplicate_inserted = self.store.append_session_input(
            "s1", request.request_id, "queue", request.input_text,
            {"kind": "queued", "text": request.input_text}, request=request)

        self.assertTrue(inserted)
        self.assertEqual(event["sequence"], 1)
        self.assertIsNone(duplicate)
        self.assertFalse(duplicate_inserted)
        self.assertEqual(self.store.pending_session_inputs("s1")[0]["request"],
                         request.to_dict())
        with self.assertRaises(RequestIdConflict):
            changed = RunRequest(
                request_id=request.request_id, session_id="s1", operation="send",
                input_text="different", max_turns=6, max_request_attempts=8,
                max_model_tokens=24000, timeout_seconds=120,
            )
            self.store.append_session_input(
                "s1", changed.request_id, "queue", changed.input_text,
                {"kind": "queued", "text": changed.input_text}, request=changed)

        self.store.begin_run("s1", "r1", [{"role": "user", "content": "hello"}],
                             input_id=request.request_id)
        state = self.store.get_session_input("s1", request.request_id)
        self.assertEqual(state["status"], "consumed")
        self.assertEqual(state["run_id"], "r1")
        self.assertEqual(state["run_status"], "running")
        self.assertEqual(state["request"], request.to_dict())
        self.store.finish_run("s1", "r1", "completed", {})

    def test_input_and_ui_acknowledgement_roll_back_together(self):
        self.store.create_session("s1", {})
        with self.assertRaisesRegex(RuntimeStoreError, "not JSON serializable"):
            self.store.append_session_input("s1", "input-1", "queue", "queued", {
                "kind": "queued", "invalid": object()})
        self.assertEqual(self.store.pending_session_inputs("s1"), [])
        self.assertEqual(self.store.ui_events_after("s1")["events"], [])

    def test_checkpoints_are_versioned_and_non_json_state_fails(self):
        self.store.create_session("s1", {})
        # A3：message_position 由存储层按已落盘条数盖章/夹取。先真实落盘 5 条初始
        # 消息，快照自填的 3、5 才在有效范围内被保留；不落盘时会被夹到 0。
        self.store.begin_run("s1", "r1", [
            {"role": "user", "content": f"m{i}"} for i in range(5)])
        first = _checkpoint(message_position=3)
        second = _checkpoint(message_position=5)
        self.assertEqual(self.store.save_checkpoint("s1", first), 1)
        self.assertEqual(
            self.store.load_latest_checkpoint("s1")["state"]["message_position"], 3)
        self.assertEqual(self.store.save_checkpoint("s1", second), 2)
        self.assertEqual(self.store.load_latest_checkpoint("s1")["state"], second)
        with self.assertRaises(RuntimeStoreError):
            self.store.save_checkpoint("s1", {"bad": object()})
        # save 会为缺省快照补 schema_version 默认值；错版号才命中版本校验分支。
        with self.assertRaisesRegex(RuntimeStoreError, "schema_version"):
            self.store.save_checkpoint("s1", _checkpoint(schema_version=999))

    def test_corrupt_checkpoint_json_fails_closed(self):
        self.store.create_session("s1", {})
        self.store.save_checkpoint("s1", _checkpoint())
        self.store.close()
        db = sqlite3.connect(self.path)
        db.execute("UPDATE checkpoints SET state_json=? WHERE session_id=?", ("{", "s1"))
        db.commit()
        db.close()
        self.store = SQLiteRuntimeStore(self.path)
        with self.assertRaisesRegex(RuntimeStoreError, "corrupt"):
            self.store.load_latest_checkpoint("s1")

    def test_corrupt_database_is_reported_without_resetting_it(self):
        self.store.close()
        self.path.write_bytes(b"not a sqlite database")
        with self.assertRaisesRegex(RuntimeStoreError, "cannot open runtime journal"):
            SQLiteRuntimeStore(self.path)
        self.assertEqual(self.path.read_bytes(), b"not a sqlite database")

    def test_duplicate_event_and_unprepared_tool_result_fail_closed(self):
        self.store.create_session("s1", {})
        self.store.begin_run("s1", "r1")
        event = RuntimeEvent("e1", "s1", "r1", "t1", 1, "model_started", {})
        self.store.append_event(event)
        with self.assertRaises(RuntimeStoreError):
            self.store.append_event(event)
        with self.assertRaises(RuntimeStoreError):
            self.store.finish_tool_call("r1", ToolResult("missing", "bash", "x"))


def _checkpoint(**overrides):
    state = {
        "schema_version": 1,
        "message_position": 0,
        "unfinished_calls": [],
        "pending_approvals": [],
        "budget": {},
        "subtask_refs": [],
    }
    state.update(overrides)
    return state


if __name__ == "__main__":
    unittest.main()
