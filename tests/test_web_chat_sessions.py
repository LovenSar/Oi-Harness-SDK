"""Session manager: one directory per session, switching and index reload."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.web_chat.sessions import SessionManager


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
            finally:
                again.close_all()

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


if __name__ == "__main__":
    unittest.main()
