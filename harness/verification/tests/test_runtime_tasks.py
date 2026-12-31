from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from oi_core.contracts import ModelResponse, ToolCall
from oi_core.goal import GoalState
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore


class RuntimeTaskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "runtime.sqlite3"
        self.store = SQLiteRuntimeStore(self.path)
        self.store.create_session("s1", {"domain": "chat"})

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def _budget(self):
        return {"max_turns": 4, "max_model_tokens": 1000}

    def test_create_task_persists_identity_and_starts_at_generation_one(self):
        task = self.store.create_task(
            "s1", "task-1", "request-1", self._budget(),
            deadline=1000.0, checkpoint_ref="cp-1",
        )
        self.assertTrue(task["created"])
        self.assertEqual(task["task_id"], "task-1")
        self.assertEqual(task["request_id"], "request-1")
        self.assertEqual(task["status"], "queued")
        self.assertEqual(task["generation"], 1)
        self.assertEqual(task["budget"], self._budget())
        self.assertEqual(task["deadline"], 1000.0)
        self.assertEqual(task["checkpoint_ref"], "cp-1")

        loaded = self.store.get_task("task-1")
        self.assertEqual(loaded["request_id"], "request-1")
        self.assertEqual(loaded["generation"], 1)

    def test_create_task_is_idempotent_by_request_identity(self):
        first = self.store.create_task("s1", "task-1", "request-1", self._budget())
        second = self.store.create_task("s1", "task-1", "request-1", self._budget())
        self.assertTrue(first["created"])
        self.assertNotIn("created", second)

    def test_reusing_task_id_with_a_different_request_fails(self):
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        with self.assertRaises(RuntimeStoreError):
            self.store.create_task("s1", "task-1", "request-2", self._budget())

    def test_same_request_id_cannot_bind_two_tasks(self):
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        with self.assertRaises(RuntimeStoreError):
            self.store.create_task("s1", "task-2", "request-1", self._budget())

    def test_create_task_with_goal_snapshot_is_atomic_and_idempotent(self):
        state = GoalState(
            status="running", goal_id="goal-1", objective="objective",
            acceptance="acceptance", revision=3, task_id="task-1",
            task_generation=1,
        )
        first = self.store.create_task_with_goal_snapshot(
            "s1", "task-1", "request-1", self._budget(),
            state.to_dict(), deadline=1000.0, checkpoint_ref="cp-1",
        )
        self.assertTrue(first["created"])
        self.assertTrue(first["snapshot_created"])
        snapshot = self.store.get_goal_snapshot("task-1")
        self.assertEqual(snapshot["generation"], 1)
        self.assertEqual(snapshot["revision"], 3)
        self.assertEqual(snapshot["state"], state.to_dict())
        self.assertEqual(len(snapshot["state_sha256"]), 64)

        again = self.store.create_task_with_goal_snapshot(
            "s1", "task-1", "request-1", self._budget(),
            state.to_dict(), deadline=1000.0, checkpoint_ref="cp-1",
        )
        self.assertFalse(again["created"])
        self.assertNotIn("snapshot_created", again)
        self.assertEqual(
            self.store.get_goal_snapshot("task-1")["updated_at"],
            snapshot["updated_at"],
        )

    def test_task_snapshot_creation_recovers_missing_snapshot_and_rejects_conflicts(self):
        self.store.create_task(
            "s1", "task-1", "request-1", self._budget(),
            deadline=1000.0, checkpoint_ref="cp-1",
        )
        state = GoalState(
            status="running", goal_id="goal-1", objective="objective",
            acceptance="acceptance", revision=3, task_id="task-1",
            task_generation=1,
        )
        recovered = self.store.create_task_with_goal_snapshot(
            "s1", "task-1", "request-1", self._budget(),
            state.to_dict(), deadline=1000.0, checkpoint_ref="cp-1",
        )
        self.assertFalse(recovered["created"])
        self.assertTrue(recovered["snapshot_created"])
        self.assertEqual(
            self.store.get_goal_snapshot("task-1")["state"],
            state.to_dict(),
        )

        changed = state.to_dict()
        changed["revision"] = 4
        with self.assertRaises(RuntimeStoreError):
            self.store.create_task_with_goal_snapshot(
                "s1", "task-1", "request-1", self._budget(),
                changed, deadline=1000.0, checkpoint_ref="cp-1",
            )
        with self.assertRaises(RuntimeStoreError):
            self.store.create_task_with_goal_snapshot(
                "s1", "task-1", "request-1", {"max_turns": 5},
                state.to_dict(), deadline=1000.0, checkpoint_ref="cp-1",
            )
        with self.assertRaises(RuntimeStoreError):
            self.store.create_task_with_goal_snapshot(
                "s1", "task-2", "request-1", self._budget(),
                state.to_dict(), deadline=1000.0, checkpoint_ref="cp-1",
            )

    def test_run_and_tool_call_are_linked_through_the_task(self):
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        self.store.begin_run("s1", "r1", task_id="task-1")
        call = ToolCall("c1", "read_file", {"path": "a.txt"})
        response = ModelResponse(
            tool_calls=(call,),
            history_items=({"role": "assistant", "tool_call_id": "c1"},))
        self.store.commit_model_response("s1", "r1", "turn-1", response)

        runs = self.store.list_task_runs("task-1")
        self.assertEqual([item["run_id"] for item in runs], ["r1"])
        invocations = self.store.list_tool_invocations("r1")
        self.assertEqual([item["call_id"] for item in invocations], ["c1"])

        by_request = self.store.task_by_request("s1", "request-1")
        self.assertEqual(by_request["task_id"], "task-1")

    def test_begin_run_rejects_a_task_from_another_session(self):
        self.store.create_session("s2", {})
        self.store.create_task("s2", "task-2", "request-2", self._budget())
        with self.assertRaises(RuntimeStoreError):
            self.store.begin_run("s1", "r1", task_id="task-2")

    def test_old_generation_cannot_commit_over_a_newer_state(self):
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        renewed = self.store.renew_task_generation("task-1", status="running")
        self.assertEqual(renewed["generation"], 2)

        # The stale worker still holds generation 1; its write is rejected.
        stale = self.store.commit_task_turn("task-1", 1, "completed", "cp-old")
        self.assertFalse(stale)
        self.assertEqual(self.store.get_task("task-1")["status"], "running")

        # The current generation can commit and update the checkpoint reference.
        current = self.store.commit_task_turn("task-1", 2, "completed", "cp-2")
        self.assertTrue(current)
        saved = self.store.get_task("task-1")
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(saved["checkpoint_ref"], "cp-2")

    def test_renew_increments_repeatedly(self):
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        self.assertEqual(self.store.renew_task_generation("task-1")["generation"], 2)
        self.assertEqual(self.store.renew_task_generation("task-1")["generation"], 3)

    def test_finished_task_cannot_start_another_generation(self):
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        self.store.commit_task_turn("task-1", 1, "completed")
        with self.assertRaises(RuntimeStoreError):
            self.store.renew_task_generation("task-1")

    def test_a_domain_may_start_another_generation_of_a_finished_task(self):
        """Several turns may share one task identity.

        A branch that keeps calling tools runs each turn as a new generation
        of the same work unit. The generation check still holds: a result
        from the older generation cannot overwrite the newer state.
        """
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        self.store.commit_task_turn("task-1", 1, "completed")

        renewed = self.store.renew_task_generation("task-1", allow_finished=True)

        self.assertEqual(renewed["generation"], 2)
        stale = self.store.commit_task_turn("task-1", 1, "completed", "cp-old")
        self.assertFalse(stale)
        current = self.store.commit_task_turn("task-1", 2, "completed", "cp-new")
        self.assertTrue(current)
        self.assertEqual(self.store.get_task("task-1")["checkpoint_ref"], "cp-new")

    def test_list_tasks_returns_one_session_only(self):
        self.store.create_session("s2", {})
        self.store.create_task("s1", "task-1", "request-1", self._budget())
        self.store.create_task("s2", "task-2", "request-2", self._budget())
        self.assertEqual(
            [item["task_id"] for item in self.store.list_tasks("s1")],
            ["task-1"])

    def test_schema_v8_database_migrates_and_keeps_its_runs(self):
        self.store.close()
        self.path.unlink()
        db = sqlite3.connect(self.path)
        db.executescript("""
            CREATE TABLE schema_meta (version INTEGER NOT NULL);
            INSERT INTO schema_meta VALUES (8);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, status TEXT NOT NULL, metadata_json TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE runs (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, status TEXT NOT NULL,
                started_at REAL NOT NULL, ended_at REAL, outcome_json TEXT);
            INSERT INTO sessions VALUES ('s1','idle','{}',0,0);
            INSERT INTO runs VALUES ('r1','s1','interrupted',0,NULL,NULL);
        """)
        db.close()

        self.store = SQLiteRuntimeStore(self.path)

        version = self.store._db.execute(
            "SELECT version FROM schema_meta").fetchone()[0]
        self.assertEqual(version, 12)
        run_columns = {row["name"] for row in
                       self.store._db.execute("PRAGMA table_info(runs)").fetchall()}
        self.assertIn("task_id", run_columns)
        tasks_table = self.store._db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
        self.assertIsNotNone(tasks_table)
        old_run = self.store._db.execute(
            "SELECT task_id,status FROM runs WHERE id='r1'").fetchone()
        self.assertEqual(old_run["task_id"], "")
        self.assertEqual(old_run["status"], "interrupted")
