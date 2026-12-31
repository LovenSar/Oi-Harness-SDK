"""Focused tests for the SQLite engineer batch metadata ledger."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from oi_core.engineer_envelope import BinaryGrade, BinaryScore, EngineerReceipt
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from oi_core.storage.engineer_batches import _aggregate_engineer_batch_status


class _FixedSnapshotCursor:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FixedSnapshotConnection:
    def __init__(self, db, row):
        self._db = db
        self._row = row
        self._served = False

    def execute(self, sql, parameters=()):
        if (not self._served
                and sql.lstrip().startswith(
                    "SELECT * FROM engineer_batches WHERE batch_id=?")):
            self._served = True
            return _FixedSnapshotCursor(self._row)
        return self._db.execute(sql, parameters)


class EngineerBatchStorageTests(unittest.TestCase):
    def test_aggregate_keeps_live_batch_running_until_all_children_settle(self):
        self.assertEqual(
            _aggregate_engineer_batch_status(
                ["needs_reconciliation", "running"], metadata_complete=True),
            "running",
        )
        self.assertEqual(
            _aggregate_engineer_batch_status(
                ["needs_reconciliation", "failed"], metadata_complete=True),
            "recovery_required",
        )

    def test_terminal_marker_requires_persisted_child_binding(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                child = self._children("running")[0]
                child["envelope_hash"] = "e" * 64
                child.update({"generation": 2})
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running", children=[child],
                    expected_status="starting")
                marker = {
                    "session_id": "web-chat", "batch_id": "batch-1",
                    "child_id": child["child_id"], "task_id": child["task_id"],
                    "generation": 2, "envelope_hash": child["envelope_hash"],
                    "status": "failed", "run_id": "child-run",
                }
                self.assertEqual(
                    store.record_engineer_terminal_marker(**marker)["child_id"],
                    child["child_id"],
                )
                for field, value in (
                        ("child_id", "orphan"),
                        ("task_id", "other-task"),
                        ("generation", 3),
                        ("envelope_hash", "f" * 64)):
                    altered = dict(marker, **{field: value})
                    with self.subTest(field=field), self.assertRaises(RuntimeStoreError):
                        store.record_engineer_terminal_marker(**altered)
            finally:
                store.close()

    def test_legacy_child_without_generation_accepts_zero_marker_once(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                child = self._children("running")[0]
                child["envelope_hash"] = "e" * 64
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running", children=[child],
                    expected_status="starting")
                marker = {
                    "session_id": "web-chat", "batch_id": "batch-1",
                    "child_id": child["child_id"], "task_id": child["task_id"],
                    "generation": 0, "envelope_hash": child["envelope_hash"],
                    "status": "failed", "run_id": "child-run",
                }
                first = store.record_engineer_terminal_marker(**marker)
                self.assertTrue(first["needs_reconciliation"])
                self.assertEqual(
                    first["reason_code"], "legacy_child_generation_missing")
                self.assertEqual(store.record_engineer_terminal_marker(**marker), first)
                with self.assertRaisesRegex(
                        RuntimeStoreError,
                        "^engineer terminal marker child binding mismatch$"):
                    store.record_engineer_terminal_marker(
                        **{**marker, "generation": 1})
            finally:
                store.close()

    @staticmethod
    def _create_session(store: SQLiteRuntimeStore, session_id: str = "web-chat") -> None:
        store.create_session(session_id, {"kind": "web-chat"})

    @staticmethod
    def _create(store: SQLiteRuntimeStore, *, batch_id: str = "batch-1",
                goal_id: str = "goal-1", status: str = "starting",
                runtime_config: dict | None = None) -> dict:
        return store.create_engineer_batch(
            "web-chat", batch_id, goal_id, "run-1", "proposal-1", "bundle-1",
            ["task-1"], status=status, runtime_config=runtime_config,
        )

    @staticmethod
    def _create_two(store: SQLiteRuntimeStore, *, status: str = "starting") -> dict:
        return store.create_engineer_batch(
            "web-chat", "batch-2", "goal-1", "run-1", "proposal-1", "bundle-1",
            ["task-1", "task-2"], status=status,
        )

    @staticmethod
    def _children(*statuses: str) -> list[dict[str, str]]:
        return [
            {
                "child_id": f"child-{index}",
                "task_id": f"task-{index}",
                "envelope_hash": f"envelope-{index}",
                "prompt_profile_id": f"profile-{index}",
                "status": "running",
            }
            for index, _status in enumerate(statuses, 1)
        ]

    @staticmethod
    def _reconcile_children(*statuses: str) -> list[dict[str, str]]:
        return [
            {"child_id": f"child-{index}", "status": status}
            for index, status in enumerate(statuses, 1)
        ]

    def test_create_is_idempotent_and_binding_conflicts_are_rejected(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                first = self._create(store)
                reopened = self._create(store)
                self.assertEqual(reopened, first)
                with self.assertRaises(RuntimeStoreError):
                    store.create_engineer_batch(
                        "web-chat", "batch-1", "different-goal", "run-1",
                        "proposal-1", "bundle-1", ["task-1"],
                    )
                with self.assertRaises(RuntimeStoreError):
                    store.create_engineer_batch(
                        "web-chat", "batch-1", "goal-1", "run-1",
                        "proposal-1", "bundle-1", ["task-2"],
                    )
            finally:
                store.close()

    def test_runtime_config_is_persisted_and_reopened_in_get_and_list(self):
        config = {
            "max_turns": 3,
            "max_request_attempts": 2,
            "max_model_tokens": 1024,
        }
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            first = SQLiteRuntimeStore(database)
            self._create_session(first)
            created = self._create(first, runtime_config=config)
            self.assertEqual(created["runtime_config"], config)
            self.assertEqual(
                first._db.execute(
                    "SELECT runtime_config_json FROM engineer_batches "
                    "WHERE batch_id=?", ("batch-1",)
                ).fetchone()[0],
                '{"max_model_tokens":1024,"max_request_attempts":2,"max_turns":3}',
            )
            first.close()

            second = SQLiteRuntimeStore(database)
            try:
                loaded = second.get_engineer_batch("batch-1")
                self.assertEqual(loaded["runtime_config"], config)
                self.assertEqual(second.list_engineer_batches("web-chat"), [loaded])
            finally:
                second.close()

    def test_runtime_config_is_an_immutable_idempotent_binding(self):
        config = {
            "max_turns": 3,
            "max_request_attempts": None,
            "max_model_tokens": 1024,
        }
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                first = self._create(store, runtime_config=config)
                same = self._create(store, runtime_config=dict(reversed(tuple(config.items()))))
                self.assertEqual(same, first)
                with self.assertRaises(RuntimeStoreError):
                    self._create(store, runtime_config={**config, "max_turns": 4})
                with self.assertRaises(RuntimeStoreError):
                    self._create(store, runtime_config={**config, "secret": "must not persist"})
            finally:
                store.close()

    def test_runtime_config_rejects_invalid_values(self):
        invalid_configs = (
            {"max_turns": -1},
            {"max_turns": 1.5},
            {"max_request_attempts": True},
            {"max_model_tokens": "1024"},
            {"prompt": "not an allowed field"},
        )
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                for runtime_config in invalid_configs:
                    with self.subTest(runtime_config=runtime_config):
                        with self.assertRaises(RuntimeStoreError):
                            self._create(store, runtime_config=runtime_config)
                accepted = self._create(
                    store,
                    runtime_config={
                        "max_turns": None,
                        "max_request_attempts": None,
                        "max_model_tokens": None,
                    },
                )
                self.assertEqual(
                    accepted["runtime_config"],
                    {
                        "max_turns": None,
                        "max_request_attempts": None,
                        "max_model_tokens": None,
                    },
                )
            finally:
                store.close()

    def test_legacy_engineer_batch_table_gets_empty_runtime_config(self):
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript("""
                CREATE TABLE schema_meta (version INTEGER NOT NULL);
                INSERT INTO schema_meta(version) VALUES (12);
                CREATE TABLE sessions (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT INTO sessions
                    (id,status,metadata_json,created_at,updated_at)
                    VALUES ('web-chat','active','{}',0,0);
                CREATE TABLE engineer_batches (
                    batch_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    goal_id TEXT NOT NULL,
                    parent_run_id TEXT NOT NULL,
                    proposal_id TEXT NOT NULL,
                    bundle_set_hash TEXT NOT NULL,
                    task_ids_json TEXT NOT NULL,
                    children_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('starting','running','completed','failed','recovery_required')),
                    outcome_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    recovery_reason TEXT NOT NULL DEFAULT ''
                );
                INSERT INTO engineer_batches
                    (batch_id,session_id,goal_id,parent_run_id,proposal_id,
                     bundle_set_hash,task_ids_json,children_json,status,outcome_json,
                     created_at,updated_at,recovery_reason)
                    VALUES ('legacy-batch','web-chat','goal-1','run-1','proposal-1',
                            'bundle-1','["task-1"]','[]','starting',NULL,0,0,'');
            """)
            connection.commit()
            connection.close()

            store = SQLiteRuntimeStore(database)
            try:
                loaded = store.get_engineer_batch("legacy-batch")
                self.assertEqual(
                    loaded["runtime_config"],
                    {
                        "max_turns": None,
                        "max_request_attempts": None,
                        "max_model_tokens": None,
                    },
                )
                self.assertEqual(
                    store._db.execute(
                        "SELECT runtime_config_json FROM engineer_batches "
                        "WHERE batch_id=?", ("legacy-batch",)
                    ).fetchone()[0],
                    "{}",
                )
            finally:
                store.close()

    def test_conditional_update_closes_terminal_batches(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                running = store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=[{
                        "child_id": "child-1", "task_id": "task-1",
                        "envelope_hash": "envelope-1",
                        "prompt_profile_id": "profile-1", "status": "running",
                    }],
                    expected_status="starting",
                )
                self.assertEqual(running["status"], "running")
                completed = store.update_engineer_batch(
                    "web-chat", "batch-1", "completed",
                    outcome={"status": "completed", "result_code": "ok"},
                )
                self.assertEqual(completed["status"], "completed")
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch("web-chat", "batch-1", "failed")
                self.assertEqual(store.get_engineer_batch("batch-1")["status"], "completed")
            finally:
                store.close()

    def test_update_persists_recovery_reason_for_budget_binding_failure(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store, status="running")
                updated = store.update_engineer_batch(
                    "web-chat", "batch-1", "recovery_required",
                    outcome={"error_code": "engineer_batch_budget_contract_mismatch"},
                    expected_status="running",
                    recovery_reason="engineer_batch_budget_contract_mismatch",
                )
                self.assertEqual(
                    updated["recovery_reason"],
                    "engineer_batch_budget_contract_mismatch",
                )
                self.assertEqual(
                    store.get_engineer_batch("batch-1")["recovery_reason"],
                    "engineer_batch_budget_contract_mismatch",
                )
            finally:
                store.close()

    def test_update_rejects_grade_without_allowlist_and_keeps_ledger_clean(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                envelope_hash = "e" * 64
                malicious_child = {
                    "child_id": "child-1",
                    "task_id": "task-1",
                    "envelope_hash": envelope_hash,
                    "prompt_profile_id": "profile-1",
                    "status": "running",
                    "grade": {
                        "task_id": "task-1",
                        "goal_id": "goal-1",
                        "generation": 1,
                        "envelope_hash": envelope_hash,
                        "rubric_hash": "a" * 64,
                        "item_scores": [{
                            "rubric_id": "TOKEN_SECRET",
                            "score": 0,
                            "evidence_refs": [],
                        }],
                        "authority": "advisor",
                        "status": "rejected",
                        "evidence_refs": [],
                    },
                }
                with self.assertRaisesRegex(
                        RuntimeStoreError,
                        r"^engineer batch update does not accept grade$"):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running",
                        children=[malicious_child], expected_status="starting")

                record = store.get_engineer_batch("batch-1")
                self.assertNotIn("TOKEN_SECRET", json.dumps(record, ensure_ascii=False))
                self.assertEqual(record["status"], "starting")
                self.assertEqual(record["children"], [])
                raw = store._db.execute(
                    "SELECT children_json,outcome_json FROM engineer_batches "
                    "WHERE batch_id=?", ("batch-1",)
                ).fetchone()
                self.assertNotIn("TOKEN_SECRET", json.dumps(tuple(raw), ensure_ascii=False))

                running = store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=self._children("running"), expected_status="starting")
                self.assertEqual(running["status"], "running")
                self.assertNotIn("TOKEN_SECRET", json.dumps(running, ensure_ascii=False))
            finally:
                store.close()

    def test_update_rejects_forged_receipt_and_keeps_ledger_clean(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                forged_child = {
                    "child_id": "child-1", "task_id": "task-1",
                    "generation": 1, "envelope_hash": "a" * 64,
                    "prompt_profile_id": "profile-1", "status": "completed",
                    "receipt_hash": "b" * 64,
                    "receipt_authority": "oi_supervisor",
                }
                with self.assertRaisesRegex(
                        RuntimeStoreError,
                        r"^engineer child receipt binding mismatch$"):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running",
                        children=[forged_child], expected_status="starting")
                record = store.get_engineer_batch("batch-1")
                self.assertEqual(record["status"], "starting")
                self.assertEqual(record["children"], [])
            finally:
                store.close()

    def test_reconcile_rejects_generation_mismatch_before_persisting_grade(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                envelope_hash = "a" * 64
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running", children=[{
                        "child_id": "child-1", "task_id": "task-1",
                        "envelope_hash": envelope_hash,
                        "prompt_profile_id": "profile-1", "status": "running",
                    }], expected_status="starting")
                grade = {
                    "task_id": "task-1", "goal_id": "goal-1", "generation": 999,
                    "envelope_hash": envelope_hash, "rubric_hash": "b" * 64,
                    "item_scores": [{
                        "rubric_id": "exists", "score": 0,
                        "evidence_refs": ["TOKEN_SECRET"],
                    }],
                    "authority": "advisor", "status": "rejected",
                    "evidence_refs": [],
                }
                with self.assertRaisesRegex(
                        RuntimeStoreError,
                        r"^engineer child grade generation binding mismatch$"):
                    store.reconcile_engineer_batch(
                        "web-chat", "batch-1", [{
                            "child_id": "child-1", "status": "completed",
                            "grade": grade,
                        }], expected_status="running",
                        evidence_allowlist={"child-1": ("TOKEN_SECRET",)},
                        rubric_hashes={"child-1": "b" * 64},
                        expected_generations={"child-1": 1},
                    )
                record = store.get_engineer_batch("batch-1")
                self.assertEqual(record["status"], "running")
                self.assertNotIn("grade", record["children"][0])
                self.assertNotIn("TOKEN_SECRET", json.dumps(record, ensure_ascii=False))
                raw = store._db.execute(
                    "SELECT children_json FROM engineer_batches WHERE batch_id=?",
                    ("batch-1",),
                ).fetchone()
                self.assertNotIn("TOKEN_SECRET", json.dumps(tuple(raw), ensure_ascii=False))
            finally:
                store.close()

    def test_reconcile_rejects_grade_without_bindings_before_persisting(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                envelope_hash = "c" * 64
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running", children=[{
                        "child_id": "child-1", "task_id": "task-1",
                        "envelope_hash": envelope_hash,
                        "prompt_profile_id": "profile-1", "status": "running",
                    }], expected_status="starting")
                grade = {
                    "task_id": "task-1", "goal_id": "goal-1", "generation": 1,
                    "envelope_hash": envelope_hash, "rubric_hash": "d" * 64,
                    "item_scores": [{
                        "rubric_id": "TOKEN_SECRET", "score": 0,
                        "evidence_refs": [],
                    }],
                    "authority": "advisor", "status": "rejected",
                    "evidence_refs": [],
                }
                with self.assertRaisesRegex(
                        RuntimeStoreError,
                        r"^engineer child grade evidence allowlists are required$"):
                    store.reconcile_engineer_batch(
                        "web-chat", "batch-1", [{
                            "child_id": "child-1", "status": "completed",
                            "grade": grade,
                        }], expected_status="running")
                record = store.get_engineer_batch("batch-1")
                self.assertEqual(record["status"], "running")
                self.assertNotIn("grade", record["children"][0])
                self.assertNotIn("TOKEN_SECRET", json.dumps(record, ensure_ascii=False))
                raw = store._db.execute(
                    "SELECT children_json FROM engineer_batches WHERE batch_id=?",
                    ("batch-1",),
                ).fetchone()
                self.assertNotIn("TOKEN_SECRET", json.dumps(tuple(raw), ensure_ascii=False))
            finally:
                store.close()

    def test_expected_status_mismatch_does_not_change_state(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running",
                        expected_status="running",
                    )
                self.assertEqual(
                    store.get_engineer_batch("batch-1")["status"], "starting")
            finally:
                store.close()

    def test_recovery_required_cannot_transition_back_to_running(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store, status="recovery_required")
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running",
                        expected_status="recovery_required",
                    )
                self.assertEqual(
                    store.get_engineer_batch("batch-1")["status"],
                    "recovery_required",
                )
            finally:
                store.close()

    def test_starting_cannot_transition_directly_to_completed(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "completed",
                        expected_status="starting",
                    )
                self.assertEqual(
                    store.get_engineer_batch("batch-1")["status"], "starting")
            finally:
                store.close()

    def test_reconcile_aggregates_failed_recovery_and_completed_states(self):
        cases = (
            (("running", "completed"), "running"),
            (("completed", "failed"), "failed"),
            (("completed", "cancelled"), "failed"),
            (("unknown", "completed"), "recovery_required"),
            (("timed_out", "completed"), "recovery_required"),
            (("killed", "completed"), "recovery_required"),
        )
        for statuses, expected in cases:
            with self.subTest(statuses=statuses):
                with TemporaryDirectory() as root:
                    store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
                    try:
                        self._create_session(store)
                        self._create_two(store)
                        store.update_engineer_batch(
                            "web-chat", "batch-2", "running",
                            children=self._children(*statuses),
                            expected_status="starting",
                        )
                        record = store.reconcile_engineer_batch(
                            "web-chat", "batch-2",
                            self._reconcile_children(*statuses),
                            expected_status="running",
                        )
                        self.assertEqual(record["status"], expected)
                        self.assertEqual(
                            [child["status"] for child in record["children"]],
                            [status if status in {
                                "running", "completed", "failed", "cancelled",
                                "timed_out", "killed", "needs_reconciliation",
                            } else "needs_reconciliation" for status in statuses],
                        )
                    finally:
                        store.close()

    def test_reconcile_all_completed_reaches_completed(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=self._children("running"), expected_status="starting")
                first = store.reconcile_engineer_batch(
                    "web-chat", "batch-1", self._reconcile_children("completed"),
                    expected_status="running",
                )
                self.assertEqual(first["status"], "completed")
            finally:
                store.close()

    def test_reconcile_starting_without_persisted_children_cannot_complete(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                record = store.reconcile_engineer_batch(
                    "web-chat", "batch-1", [], expected_status="starting")
                self.assertEqual(record["status"], "recovery_required")
                self.assertNotEqual(record["status"], "completed")
            finally:
                store.close()

    def test_reconcile_rejects_stale_children_snapshot_across_sqlite_connections(self):
        for initial_status in ("running", "recovery_required"):
            with self.subTest(initial_status=initial_status):
                with TemporaryDirectory() as root:
                    database = Path(root) / "runtime.sqlite3"
                    first = SQLiteRuntimeStore(database)
                    second = None
                    original_transaction = None
                    try:
                        self._create_session(first)
                        batch_status = (
                            "starting" if initial_status == "running"
                            else "recovery_required"
                        )
                        self._create_two(first, status=batch_status)
                        if initial_status == "running":
                            first.update_engineer_batch(
                                "web-chat", "batch-2", "running",
                                children=self._children("running", "running"),
                                expected_status="starting",
                            )
                        else:
                            first.update_engineer_batch(
                                "web-chat", "batch-2", "recovery_required",
                                children=self._children("running", "running"),
                                expected_status="recovery_required",
                            )

                        second = SQLiteRuntimeStore(database)
                        stale_row = second._db.execute(
                            "SELECT * FROM engineer_batches WHERE batch_id=?",
                            ("batch-2",),
                        ).fetchone()
                        first_partial = first.reconcile_engineer_batch(
                            "web-chat", "batch-2",
                            self._reconcile_children("completed", "running"),
                            expected_status=initial_status,
                        )
                        self.assertEqual(first_partial["status"], initial_status)
                        self.assertEqual(
                            [child["status"] for child in first_partial["children"]],
                            ["completed", "running"],
                        )
                        self.assertNotEqual(
                            stale_row["children_json"],
                            first._db.execute(
                                "SELECT children_json FROM engineer_batches "
                                "WHERE batch_id=?", ("batch-2",)
                            ).fetchone()[0],
                        )

                        same_snapshot = first.reconcile_engineer_batch(
                            "web-chat", "batch-2",
                            self._reconcile_children("completed", "running"),
                            expected_status=initial_status,
                        )
                        self.assertEqual(same_snapshot, first_partial)

                        original_transaction = second._transaction

                        @contextmanager
                        def stale_transaction():
                            with original_transaction() as db:
                                yield _FixedSnapshotConnection(db, stale_row)

                        second._transaction = stale_transaction
                        with self.assertRaisesRegex(
                                RuntimeStoreError,
                                "^engineer batch expected status mismatch$"):
                            second.reconcile_engineer_batch(
                                "web-chat", "batch-2",
                                self._reconcile_children("running", "completed"),
                                expected_status=initial_status,
                            )

                        preserved = first.get_engineer_batch("batch-2")
                        self.assertEqual(preserved["status"], initial_status)
                        self.assertEqual(
                            [child["status"] for child in preserved["children"]],
                            ["completed", "running"],
                        )
                    finally:
                        if second is not None:
                            if original_transaction is not None:
                                second._transaction = original_transaction
                            second.close()
                        first.close()

    def test_reconcile_cas_rejects_old_state_and_terminal_is_idempotent(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=self._children("running"), expected_status="starting")
                with self.assertRaises(RuntimeStoreError):
                    store.reconcile_engineer_batch(
                        "web-chat", "batch-1", self._reconcile_children("completed"),
                        expected_status="starting")
                completed = store.reconcile_engineer_batch(
                    "web-chat", "batch-1", self._reconcile_children("completed"),
                    expected_status="running")
                self.assertEqual(completed["status"], "completed")
                same = store.reconcile_engineer_batch(
                    "web-chat", "batch-1", self._reconcile_children("completed"),
                    expected_status="completed")
                self.assertEqual(same, completed)
                with self.assertRaises(RuntimeStoreError):
                    store.reconcile_engineer_batch(
                        "web-chat", "batch-1", self._reconcile_children("failed"),
                        expected_status="completed")
                self.assertEqual(
                    store.get_engineer_batch("batch-1")["children"][0]["status"],
                    "completed")
                self._create(store, batch_id="batch-recovery", status="recovery_required")
                store.update_engineer_batch(
                    "web-chat", "batch-recovery", "recovery_required",
                    children=self._children("running"),
                    expected_status="recovery_required",
                )
                preserved = store.reconcile_engineer_batch(
                    "web-chat", "batch-recovery",
                    self._reconcile_children("completed"),
                    expected_status="recovery_required",
                )
                self.assertEqual(preserved["status"], "completed")
                self.assertEqual(preserved["children"][0]["status"], "completed")
            finally:
                store.close()

    def test_reconcile_recovery_clears_prior_receipt_and_grade(self):
        for recovery_status in ("needs_reconciliation", "timed_out", "killed"):
            with self.subTest(status=recovery_status), TemporaryDirectory() as root:
                store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
                try:
                    self._create_session(store)
                    self._create_two(store)
                    children = self._children("running", "running")
                    children[0]["envelope_hash"] = "a" * 64
                    store.update_engineer_batch(
                        "web-chat", "batch-2", "running", children=children,
                        expected_status="starting")
                    grade = BinaryGrade(
                        task_id="task-1", goal_id="goal-1", generation=1,
                        envelope_hash="a" * 64, rubric_hash="b" * 64,
                        item_scores=(BinaryScore("rubric-1", 1, ()),),
                        authority="advisor", status="accepted", evidence_refs=(),
                    )
                    receipt = EngineerReceipt(
                        batch_id="batch-2", child_id="child-1", goal_id="goal-1",
                        generation=1, task_id="task-1", envelope_hash="a" * 64,
                        status="completed", authority="oi_supervisor", grade=grade,
                    )
                    completed = store.reconcile_engineer_batch(
                        "web-chat", "batch-2", [{
                            "child_id": "child-1", "status": "completed",
                            "generation": 1, "grade": grade.to_dict(),
                            "receipt_hash": receipt.receipt_hash,
                            "receipt_authority": receipt.authority,
                        }], expected_status="running",
                        evidence_allowlist={"child-1": ()},
                        rubric_hashes={"child-1": "b" * 64},
                        expected_generations={"child-1": 1},
                    )
                    persisted = completed["children"][0]
                    self.assertIn("receipt_hash", persisted)
                    self.assertIn("grade", persisted)

                    downgraded = store.reconcile_engineer_batch(
                        "web-chat", "batch-2", [{
                            "child_id": "child-1", "status": recovery_status,
                        }], expected_status="running")
                    child = downgraded["children"][0]
                    self.assertEqual(child["status"], recovery_status)
                    self.assertNotIn("receipt_hash", child)
                    self.assertNotIn("receipt_authority", child)
                    self.assertNotIn("grade", child)
                    self.assertEqual(downgraded["status"], "running")
                finally:
                    store.close()

    def test_child_task_ids_must_match_batch_task_ids(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running",
                        children=[{
                            "child_id": "child-1", "task_id": "task-2",
                            "envelope_hash": "envelope-1",
                            "prompt_profile_id": "profile-1", "status": "running",
                        }],
                        expected_status="starting",
                    )
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running", children=[],
                        expected_status="starting",
                    )
                record = store.get_engineer_batch("batch-1")
                self.assertEqual(record["status"], "starting")
                self.assertEqual(record["children"], [])
            finally:
                store.close()

    def test_batch_is_visible_after_a_new_sqlite_connection(self):
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            first = SQLiteRuntimeStore(database)
            self._create_session(first)
            self._create(first)
            first.close()

            second = SQLiteRuntimeStore(database)
            try:
                loaded = second.get_engineer_batch("batch-1")
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["task_ids"], ["task-1"])
                self.assertEqual(second.list_engineer_batches("web-chat"), [loaded])
                schema_version = second._db.execute(
                    "SELECT version FROM schema_meta"
                ).fetchone()[0]
                self.assertEqual(schema_version, 12)
                self.assertIsNotNone(second._db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='engineer_batches'"
                ).fetchone())
            finally:
                second.close()

    def test_reconciled_status_is_visible_after_a_new_sqlite_connection(self):
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            first = SQLiteRuntimeStore(database)
            self._create_session(first)
            self._create(first)
            first.update_engineer_batch(
                "web-chat", "batch-1", "running",
                children=self._children("running"), expected_status="starting")
            first.reconcile_engineer_batch(
                "web-chat", "batch-1", self._reconcile_children("failed"),
                expected_status="running")
            first.close()
            second = SQLiteRuntimeStore(database)
            try:
                loaded = second.get_engineer_batch("batch-1")
                self.assertEqual(loaded["status"], "failed")
                self.assertEqual(loaded["children"][0]["status"], "failed")
            finally:
                second.close()

    def test_prompt_profile_fingerprint_fields_round_trip_after_reopen(self):
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            first = SQLiteRuntimeStore(database)
            self._create_session(first)
            self._create(first)
            child = {
                "child_id": "child-1",
                "task_id": "task-1",
                "envelope_hash": "envelope-1",
                "prompt_profile_id": "profile-1",
                "prompt_profile_version": "7",
                "prompt_profile_model_id": "model-1",
                "prompt_profile_template_sha256": "a" * 64,
                "status": "running",
            }
            first.update_engineer_batch(
                "web-chat", "batch-1", "running", children=[child],
                expected_status="starting")
            first.close()

            second = SQLiteRuntimeStore(database)
            try:
                loaded = second.get_engineer_batch("batch-1")
                self.assertEqual(loaded["children"], [child])
            finally:
                second.close()

    def test_prompt_profile_template_hash_must_be_lowercase_sha256(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                child = self._children("running")[0]
                child["prompt_profile_template_sha256"] = "G" * 64
                with self.assertRaises(RuntimeStoreError):
                    store.update_engineer_batch(
                        "web-chat", "batch-1", "running", children=[child],
                        expected_status="starting")
                self.assertEqual(store.get_engineer_batch("batch-1")["children"], [])
            finally:
                store.close()

    def test_prompt_profile_optional_fingerprint_fields_must_appear_together(self):
        for field, value in (
                ("prompt_profile_version", "7"),
                ("prompt_profile_model_id", "model-1"),
                ("prompt_profile_template_sha256", "a" * 64),
        ):
            with self.subTest(field=field):
                with TemporaryDirectory() as root:
                    store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
                    try:
                        self._create_session(store)
                        self._create(store)
                        child = self._children("running")[0]
                        child[field] = value
                        with self.assertRaises(RuntimeStoreError):
                            store.update_engineer_batch(
                                "web-chat", "batch-1", "running",
                                children=[child], expected_status="starting")
                        record = store.get_engineer_batch("batch-1")
                        self.assertEqual(record["status"], "starting")
                        self.assertEqual(record["children"], [])
                    finally:
                        store.close()

    def test_legacy_child_without_prompt_profile_fingerprint_remains_reconcilable(self):
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            first = SQLiteRuntimeStore(database)
            self._create_session(first)
            self._create(first)
            first.update_engineer_batch(
                "web-chat", "batch-1", "running",
                children=self._children("running"), expected_status="starting")
            first.close()

            second = SQLiteRuntimeStore(database)
            try:
                loaded = second.get_engineer_batch("batch-1")
                self.assertNotIn("prompt_profile_version", loaded["children"][0])
                reconciled = second.reconcile_engineer_batch(
                    "web-chat", "batch-1",
                    self._reconcile_children("completed"),
                    expected_status="running")
                self.assertEqual(reconciled["status"], "completed")
                self.assertEqual(reconciled["children"][0]["status"], "completed")
            finally:
                second.close()

    def test_recovery_marks_only_starting_and_running_batches(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store, batch_id="starting", goal_id="goal-1")
                statuses = (
                    "running", "completed", "failed", "cancelled", "timed_out",
                    "killed", "needs_reconciliation",
                )
                task_ids = [f"task-{index}" for index in range(1, len(statuses) + 1)]
                children = [{
                    "child_id": f"child-{index}",
                    "task_id": task_id,
                    "envelope_hash": f"envelope-{index}",
                    "prompt_profile_id": f"profile-{index}",
                    "status": status,
                } for index, (task_id, status) in enumerate(
                    zip(task_ids, statuses), 1)]
                store.create_engineer_batch(
                    "web-chat", "running", "goal-1", "run-1", "proposal-1",
                    "bundle-1", task_ids,
                )
                store.update_engineer_batch(
                    "web-chat", "running", "running", children=children,
                    expected_status="starting",
                )
                self._create(store, batch_id="completed", goal_id="goal-1", status="completed")
                self._create(store, batch_id="other-goal", goal_id="goal-2", status="running")
                completed_before = store.get_engineer_batch("completed")
                other_goal_before = store.get_engineer_batch("other-goal")
                marked = store.mark_engineer_batches_recovery("web-chat", "goal-1")
                records = {item["batch_id"]: item for item in marked}
                self.assertEqual(records["starting"]["status"], "recovery_required")
                self.assertEqual(records["starting"]["children"], [])
                self.assertEqual(records["running"]["status"], "recovery_required")
                self.assertEqual(
                    [child["status"] for child in records["running"]["children"]],
                    ["needs_reconciliation", "completed", "failed", "cancelled",
                     "timed_out", "killed", "needs_reconciliation"],
                )
                self.assertEqual(records["completed"]["status"], "completed")
                self.assertEqual(records["completed"]["children"], completed_before["children"])
                self.assertEqual(records["completed"]["updated_at"], completed_before["updated_at"])
                self.assertEqual(records["other-goal"]["status"], "running")
                self.assertEqual(records["other-goal"]["children"], other_goal_before["children"])
                self.assertEqual(
                    records["other-goal"]["recovery_reason"],
                    other_goal_before["recovery_reason"],
                )
                self.assertEqual(
                    records["other-goal"]["updated_at"], other_goal_before["updated_at"])
                self.assertEqual(
                    store.get_engineer_batch("starting")["recovery_reason"],
                    "restarted_before_engineer_recovery",
                )
                first_fields = {
                    batch_id: {
                        key: records[batch_id][key]
                        for key in ("status", "children", "recovery_reason", "updated_at")
                    }
                    for batch_id in records
                }
                repeated = store.mark_engineer_batches_recovery("web-chat", "goal-1")
                repeated_records = {item["batch_id"]: item for item in repeated}
                second_fields = {
                    batch_id: {
                        key: repeated_records[batch_id][key]
                        for key in ("status", "children", "recovery_reason", "updated_at")
                    }
                    for batch_id in first_fields
                }
                self.assertEqual(second_fields, first_fields)
            finally:
                store.close()

    def test_safe_projection_drops_prompt_tool_and_credential_fields(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                record = store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=[{
                        "child_id": "child-1", "task_id": "task-1",
                        "envelope_hash": "envelope-1",
                        "prompt_profile_id": "profile-1", "status": "running",
                        "raw_prompt": "PROMPT_SECRET",
                        "tool_output": "TOOL_OUTPUT_SECRET",
                        "token": "CREDENTIAL_SECRET",
                    }],
                    outcome={
                        "status": "running", "raw_prompt": "PROMPT_SECRET",
                        "tool_output": "TOOL_OUTPUT_SECRET",
                        "token": "CREDENTIAL_SECRET",
                    },
                )
                serialized = json.dumps(record, ensure_ascii=False)
                for secret in ("PROMPT_SECRET", "TOOL_OUTPUT_SECRET", "CREDENTIAL_SECRET"):
                    self.assertNotIn(secret, serialized)
                self.assertNotIn("raw_prompt", record["children"][0])
                self.assertNotIn("tool_output", record["outcome"])
            finally:
                store.close()

    def test_reconcile_projection_drops_snapshot_sensitive_fields(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=self._children("running"), expected_status="starting")
                record = store.reconcile_engineer_batch(
                    "web-chat", "batch-1", [{
                        "child_id": "child-1", "status": "completed",
                        "task": "PROMPT_SECRET", "summary": "SUMMARY_SECRET",
                        "tool_output": "TOOL_OUTPUT_SECRET", "credential": "TOKEN_SECRET",
                        "run_id": "CHILD_RUN_SECRET", "usage": {"tokens": 9},
                    }], expected_status="running")
                serialized = json.dumps(record, ensure_ascii=False)
                for secret in (
                        "PROMPT_SECRET", "SUMMARY_SECRET", "TOOL_OUTPUT_SECRET",
                        "TOKEN_SECRET", "CHILD_RUN_SECRET"):
                    self.assertNotIn(secret, serialized)
                self.assertEqual(record["children"][0]["status"], "completed")
                self.assertNotIn("task", record["children"][0])
            finally:
                store.close()

    def test_reconcile_persists_failure_projection_and_marks_once(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                store.update_engineer_batch(
                    "web-chat", "batch-1", "running",
                    children=self._children("running"),
                    expected_status="starting")
                pending_outcome = {
                    "classification": "MODEL_REFUSAL",
                    "classifications": [
                        "TRANSPORT_ERROR", "MODEL_REFUSAL",
                    ],
                    "error_code": "unknown",
                    "parent_projection": "pending",
                }
                failed = store.reconcile_engineer_batch(
                    "web-chat", "batch-1",
                    self._reconcile_children("failed"),
                    expected_status="running",
                    outcome=pending_outcome,
                )
                self.assertEqual(failed["status"], "failed")
                self.assertEqual(failed["outcome"], {
                    **pending_outcome,
                    "classifications": [
                        "MODEL_REFUSAL", "TRANSPORT_ERROR",
                    ],
                })

                repeated = store.reconcile_engineer_batch(
                    "web-chat", "batch-1",
                    self._reconcile_children("failed"),
                    expected_status="failed",
                    outcome={
                        "classification": "FORMAT_ERROR",
                        "parent_projection": "pending",
                    },
                )
                self.assertEqual(repeated["outcome"], failed["outcome"])

                applied = store.mark_engineer_batch_parent_projection(
                    "web-chat", "batch-1", failed["outcome"], "applied")
                self.assertEqual(
                    applied["outcome"]["parent_projection"], "applied")
                self.assertEqual(
                    store.mark_engineer_batch_parent_projection(
                        "web-chat", "batch-1", failed["outcome"], "applied"
                    )["outcome"]["parent_projection"],
                    "applied",
                )
                with self.assertRaises(RuntimeStoreError):
                    store.mark_engineer_batch_parent_projection(
                        "web-chat", "batch-1", applied["outcome"], "rejected")
            finally:
                store.close()

    def test_strict_goal_snapshot_cas_rejects_same_revision_and_hash_mismatch(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                state = {"revision": 3, "status": "running", "marker": "a"}
                store.create_task_with_goal_snapshot(
                    "web-chat", "task-1", "request-1",
                    {"max_tokens": 8}, state, status="running")
                snapshot = store.get_goal_snapshot("task-1")
                self.assertIsNotNone(snapshot)
                self.assertFalse(store.commit_task_turn_with_goal_snapshot(
                    "task-1", 1, "failed", "",
                    {"revision": 3, "status": "failed", "marker": "b"},
                    expected_snapshot_revision=snapshot["revision"],
                    expected_snapshot_sha256=snapshot["state_sha256"],
                    expected_task_status="running",
                ))
                self.assertFalse(store.commit_task_turn_with_goal_snapshot(
                    "task-1", 1, "failed", "",
                    {"revision": 4, "status": "failed", "marker": "b"},
                    expected_snapshot_revision=snapshot["revision"],
                    expected_snapshot_sha256="0" * 64,
                    expected_task_status="running",
                ))
                self.assertTrue(store.commit_task_turn_with_goal_snapshot(
                    "task-1", 1, "failed", "",
                    {"revision": 4, "status": "failed", "marker": "b"},
                    expected_snapshot_revision=snapshot["revision"],
                    expected_snapshot_sha256=snapshot["state_sha256"],
                    expected_task_status="running",
                ))
                committed = store.get_goal_snapshot("task-1")
                self.assertEqual(committed["revision"], 4)
                self.assertEqual(committed["state"]["marker"], "b")
                self.assertEqual(store.get_task("task-1")["status"], "failed")
            finally:
                store.close()

    def test_corrupt_outcome_is_revalidated_before_projection(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store)
                with store._transaction() as db:
                    db.execute(
                        "UPDATE engineer_batches SET outcome_json=? "
                        "WHERE batch_id=?",
                        (json.dumps({
                            "classification": "MODEL_REFUSAL",
                            "parent_projection": "executed",
                        }), "batch-1"),
                    )
                with self.assertRaisesRegex(
                        RuntimeStoreError,
                        "^engineer batch parent_projection is not supported$"):
                    store.get_engineer_batch("batch-1")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
