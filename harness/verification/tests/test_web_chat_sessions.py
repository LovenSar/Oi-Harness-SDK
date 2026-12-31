"""Session manager: one directory per session, switching and index reload."""
from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from harness.tools.web_chat.sessions import SessionManager, _open_readonly_sqlite
from harness.tools.web_chat.verifier_registry import (
    VerifierDescriptor, VerifierFactoryRegistry, VerifierRegistry,
)


class SessionManagerTests(unittest.TestCase):
    def _manager(self, tmp: str) -> SessionManager:
        return SessionManager(Path(tmp))

    def test_first_start_creates_one_session_with_its_own_directory(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                snapshot = manager.snapshot()
                self.assertEqual(len(snapshot["sessions"]), 1)
                record = snapshot["sessions"][0]
                workspace = Path(record["workspace"])
                self.assertTrue(workspace.is_dir())
                self.assertTrue((workspace / "journal").is_dir())
                self.assertEqual(snapshot["active"], record["id"])
            finally:
                manager.close_all()

    def test_create_adds_a_directory_and_switches_active(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                first = manager.active_id
                manager.create("测试会话")
                snapshot = manager.snapshot()
                self.assertEqual(len(snapshot["sessions"]), 2)
                self.assertNotEqual(snapshot["active"], first)
                names = {item["name"] for item in snapshot["sessions"]}
                self.assertIn("测试会话", names)
                workspaces = {item["workspace"] for item in snapshot["sessions"]}
                self.assertEqual(len(workspaces), 2)
            finally:
                manager.close_all()

    def test_select_switch_back_and_messages_stay_separate(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                first = manager.active_id
                manager.active.messages.append({"role": "user", "content": "hello"})
                manager.create("second")
                second = manager.active_id
                manager.active.messages.append({"role": "user", "content": "other"})

                manager.select(first)
                self.assertEqual(manager.active_id, first)
                self.assertTrue(any(message.get("content") == "hello"
                                    for message in manager.active.messages))
                self.assertFalse(any(message.get("content") == "other"
                                     for message in manager.active.messages))

                manager.select(second)
                self.assertTrue(any(message.get("content") == "other"
                                    for message in manager.active.messages))
            finally:
                manager.close_all()

    def test_session_model_stays_separate_from_provider_default(self):
        with TemporaryDirectory() as tmp:
            manager = SessionManager(
                Path(tmp), model="qa-a", base_url="http://mock.invalid/v1")
            try:
                first_id = manager.active_id
                first = manager.active
                second = manager.create("second")
                second.select_model("qa-b")

                manager.select(first_id)
                state = manager.active.snapshot()
                self.assertEqual(state["model"], "qa-a")
                self.assertEqual(state["default_model"], "qa-b")
                self.assertEqual(first.adapter.model, "qa-a")
                self.assertEqual(second.adapter.model, "qa-b")
            finally:
                manager.close_all()

    def test_session_models_restore_independently_after_restart(self):
        with TemporaryDirectory() as tmp:
            manager = SessionManager(
                Path(tmp), model="qa-default", base_url="http://mock.invalid/v1")
            try:
                first_id = manager.active_id
                first = manager.active
                second = manager.create("second")
                second_id = second.session_id
                first.select_model("qa-a")
                second.select_model("qa-b")
                self.assertEqual(first.adapter.model, "qa-a")
                self.assertEqual(second.adapter.model, "qa-b")
                index = json.loads(manager.index_path.read_text(encoding="utf-8"))
                models = {item["id"]: item["model"] for item in index["sessions"]}
                self.assertEqual(models[first_id], "qa-a")
                self.assertEqual(models[second_id], "qa-b")
            finally:
                manager.close_all()

            again = SessionManager(
                Path(tmp), model="qa-default", base_url="http://mock.invalid/v1")
            try:
                restored_first = again.select(first_id)
                restored_second = again.select(second_id)
                self.assertEqual(restored_first.adapter.model, "qa-a")
                self.assertEqual(restored_second.adapter.model, "qa-b")
                self.assertEqual(restored_first.adapter.model, "qa-a")
            finally:
                again.close_all()

    def test_old_index_without_model_is_compatible(self):
        with TemporaryDirectory() as tmp:
            manager = SessionManager(
                Path(tmp), model="qa-default", base_url="http://mock.invalid/v1")
            manager.close_all()
            index_path = Path(tmp) / "sessions" / "index.json"
            index = json.loads(index_path.read_text(encoding="utf-8"))
            for item in index["sessions"]:
                item.pop("model", None)
            index_path.write_text(json.dumps(index), encoding="utf-8")

            again = SessionManager(
                Path(tmp), model="qa-default", base_url="http://mock.invalid/v1")
            try:
                self.assertEqual(again.active.adapter.model, "qa-default")
            finally:
                again.close_all()

    def test_session_index_never_contains_provider_credentials(self):
        with TemporaryDirectory() as tmp:
            manager = SessionManager(Path(tmp), model="qa-a")
            try:
                raw = manager.index_path.read_text(encoding="utf-8")
                for key in ("key", "api_key", "token"):
                    self.assertNotIn(key, raw)
            finally:
                manager.close_all()

    def test_delete_moves_workspace_to_trash_and_switches_active(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                first = manager.active_id
                first_workspace = Path(manager._record(first)["workspace"])
                manager.create("second")
                manager.select(first)

                refused = manager.delete(first, "wrong-name")
                self.assertFalse(refused["ok"])
                self.assertTrue(first_workspace.exists())

                result = manager.delete(first, "会话 1")

                self.assertTrue(result["ok"])
                self.assertNotEqual(manager.active_id, first)
                self.assertFalse(first_workspace.exists())
                trashed = list((Path(tmp) / "trash").iterdir())
                self.assertEqual(len(trashed), 1)
                self.assertEqual(len(manager.snapshot()["sessions"]), 1)
            finally:
                manager.close_all()

    def test_rename_and_unknown_operations(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                session_id = manager.active_id
                self.assertTrue(manager.rename(session_id, "改名了"))
                names = {item["name"] for item in manager.snapshot()["sessions"]}
                self.assertIn("改名了", names)
                self.assertIsNone(manager.select("missing"))
                self.assertFalse(manager.rename("missing", "x"))
            finally:
                manager.close_all()

    def test_sidebar_counts_messages_of_a_not_yet_open_session(self):
        with TemporaryDirectory() as tmp:
            first = self._manager(tmp)
            try:
                first_id = first.active_id
                first.active.store.append_messages(
                    first_id, [{"role": "user", "content": "kept"}])
                first.create("second")
            finally:
                first.close_all()

            again = self._manager(tmp)
            try:
                record = next(item for item in again.snapshot()["sessions"]
                              if item["id"] == first_id)
                # System prompt plus the appended user turn.
                self.assertEqual(record["messages"], 2)
                self.assertEqual(record["conversation_messages"], 1)
            finally:
                again.close_all()

    def test_sidebar_preserves_status_of_an_inactive_journal_session(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            first_id = manager.active_id
            manager.create("second")
            manager.close_all()
            db_path = Path(tmp) / "sessions" / first_id / "journal" / "runtime.db"
            connection = sqlite3.connect(db_path)
            try:
                connection.execute("UPDATE sessions SET status='interrupted' WHERE id=?",
                                   (first_id,))
                connection.commit()
            finally:
                connection.close()

            again = self._manager(tmp)
            try:
                record = next(item for item in again.snapshot()["sessions"]
                              if item["id"] == first_id)
                self.assertEqual(record["status"], "interrupted")
                self.assertFalse(record["busy"])
            finally:
                again.close_all()

    def test_sidebar_conversation_count_excludes_system_prompt(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                record = manager.snapshot()["sessions"][0]
                self.assertEqual(record["messages"], 1)
                self.assertEqual(record["conversation_messages"], 0)
                manager.active.messages.append({"role": "user", "content": "hi"})
                manager.active.messages.append({"role": "assistant", "content": "yo"})
                record = manager.snapshot()["sessions"][0]
                self.assertEqual(record["messages"], 3)
                self.assertEqual(record["conversation_messages"], 2)
            finally:
                manager.close_all()

    def test_index_survives_a_restart(self):
        with TemporaryDirectory() as tmp:
            first = self._manager(tmp)
            try:
                first.rename(first.active_id, "持久化会话")
                first.create("第二会话")
                active = first.active_id
                count = len(first.snapshot()["sessions"])
            finally:
                first.close_all()

            again = self._manager(tmp)
            try:
                snapshot = again.snapshot()
                self.assertEqual(snapshot["active"], active)
                self.assertEqual(len(snapshot["sessions"]), count)
                names = {item["name"] for item in snapshot["sessions"]}
                self.assertIn("持久化会话", names)
            finally:
                again.close_all()

            index = json.loads(
                (Path(tmp) / "sessions" / "index.json").read_text(encoding="utf-8"))
            self.assertIn("sessions", index)

    def test_save_index_is_atomic_and_leaves_no_temp_files(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            try:
                self.assertIsInstance(manager._lock, type(threading.RLock()))
                manager.create("atomic-one")
                manager.rename(manager.active_id, "atomic-renamed")
                sessions_dir = Path(tmp) / "sessions"
                tmp_files = list(sessions_dir.glob("*.tmp")) + list(sessions_dir.glob(".save-*"))
                self.assertEqual(tmp_files, [])
                data = json.loads((sessions_dir / "index.json").read_text(encoding="utf-8"))
                self.assertEqual(data["active"], manager.active_id)
                self.assertTrue(any(item["name"] == "atomic-renamed"
                                    for item in data["sessions"]))
            finally:
                manager.close_all()

    def test_concurrent_operations_keep_index_and_state_consistent(self):
        with TemporaryDirectory() as tmp:
            manager = self._manager(tmp)
            errors: list[BaseException] = []
            try:
                def worker(idx: int) -> None:
                    try:
                        for step in range(5):
                            s = manager.create(f"w{idx}-{step}")
                            manager.rename(s.session_id, f"w{idx}-{step}-r")
                            manager.select(s.session_id)
                            snap = manager.snapshot()
                            self.assertIn("sessions", snap)
                            # Always keep valid JSON on disk during concurrent saves.
                            raw = manager.index_path.read_text(encoding="utf-8")
                            parsed = json.loads(raw)
                            self.assertIn("sessions", parsed)
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
                snapshot = manager.snapshot()
                self.assertEqual(len(snapshot["sessions"]), 1 + 4 * 5)
            finally:
                manager.close_all()

    def test_open_readonly_sqlite_preserves_rollback_journal_without_writing(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "journal.sqlite"
            writer = sqlite3.connect(db_path)
            writer.execute("PRAGMA journal_mode=DELETE")
            writer.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
            writer.execute("INSERT INTO items (val) VALUES ('ok')")
            writer.commit()
            writer.close()

            ro = _open_readonly_sqlite(db_path)
            try:
                rows = ro.execute("SELECT val FROM items").fetchall()
                self.assertEqual([r[0] for r in rows], ["ok"])
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO items (val) VALUES ('fail')")
            finally:
                ro.close()

    def test_goal_verifier_injection_is_forwarded_to_every_session(self):
        def goal_verifier(result):
            return {"verified": True}

        def batch_verifier(result):
            return {"verified": True}

        goal_descriptor = VerifierDescriptor("tests.goal", "1", "a" * 64)
        batch_descriptor = VerifierDescriptor("tests.batch", "1", "b" * 64)
        goal_registry = VerifierRegistry()
        goal_registry.register(goal_descriptor, goal_verifier)
        batch_registry = VerifierRegistry()
        batch_registry.register(batch_descriptor, batch_verifier)
        with TemporaryDirectory() as tmp:
            manager = SessionManager(
                Path(tmp), model="qa-a", base_url="http://mock.invalid/v1",
                goal_verifier=goal_verifier,
                goal_verifier_descriptor=goal_descriptor,
                goal_verifier_registry=goal_registry,
                engineer_batch_verifier=batch_verifier,
                engineer_batch_verifier_descriptor=batch_descriptor,
                engineer_batch_verifier_registry=batch_registry)
            try:
                first = manager.active
                second = manager.create("second")
                for session in (first, second):
                    self.assertIs(session.goal_verifier, goal_verifier)
                    self.assertEqual(
                        session.goal_verifier_descriptor, goal_descriptor)
                    self.assertIs(session.goal_verifier_registry, goal_registry)
                    self.assertIs(
                        session.engineer_batch_verifier, batch_verifier)
                    self.assertEqual(
                        session.engineer_batch_verifier_descriptor,
                        batch_descriptor)
                    self.assertIs(
                        session.engineer_batch_verifier_registry,
                        batch_registry)
            finally:
                manager.close_all()

    def test_only_factories_injected_keeps_per_session_registries(self):
        factories = VerifierFactoryRegistry()
        factories.register(
            verifier_id="tests.session_factory", version="1",
            evidence_refs=("verifier:session-marker",),
            factory=lambda: (lambda _result: {
                "verified": True,
                "evidence_refs": ["verifier:session-marker"],
            }),
        )
        with TemporaryDirectory() as tmp:
            manager = SessionManager(
                Path(tmp), model="qa-a", base_url="http://mock.invalid/v1",
                goal_verifier_factories=factories)
            try:
                first = manager.active
                second = manager.create("second")
                self.assertIs(first.goal_verifier_factories, factories)
                self.assertIs(second.goal_verifier_factories, factories)
                self.assertIsNot(
                    first.goal_verifier_registry,
                    second.goal_verifier_registry)
            finally:
                manager.close_all()

    def test_invalid_goal_verifier_factory_injection_fails_closed(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(
                    TypeError, "goal_verifier_factories must expose build"):
                SessionManager(
                    Path(tmp), model="qa-a", base_url="http://mock.invalid/v1",
                    goal_verifier_factories=object())


if __name__ == "__main__":
    unittest.main()
