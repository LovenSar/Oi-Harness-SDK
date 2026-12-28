"""Focused tests for the SQLite engineer batch metadata ledger."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore


class EngineerBatchStorageTests(unittest.TestCase):
    @staticmethod
    def _create_session(store: SQLiteRuntimeStore, session_id: str = "web-chat") -> None:
        store.create_session(session_id, {"kind": "web-chat"})

    @staticmethod
    def _create(store: SQLiteRuntimeStore, *, batch_id: str = "batch-1",
                goal_id: str = "goal-1", status: str = "starting") -> dict:
        return store.create_engineer_batch(
            "web-chat", batch_id, goal_id, "run-1", "proposal-1", "bundle-1",
            ["task-1"], status=status,
        )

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

    def test_recovery_marks_only_starting_and_running_batches(self):
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                self._create_session(store)
                self._create(store, batch_id="starting", goal_id="goal-1")
                self._create(store, batch_id="running", goal_id="goal-1", status="running")
                self._create(store, batch_id="completed", goal_id="goal-1", status="completed")
                self._create(store, batch_id="other-goal", goal_id="goal-2", status="running")
                marked = store.mark_engineer_batches_recovery("web-chat", "goal-1")
                states = {item["batch_id"]: item["status"] for item in marked}
                self.assertEqual(states["starting"], "recovery_required")
                self.assertEqual(states["running"], "recovery_required")
                self.assertEqual(states["completed"], "completed")
                self.assertEqual(states["other-goal"], "running")
                self.assertEqual(
                    store.get_engineer_batch("starting")["recovery_reason"],
                    "restarted_before_engineer_recovery",
                )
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


if __name__ == "__main__":
    unittest.main()
