"""write_file 的 expected_sha256 契约测试（Web 控制台工具）。"""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.contracts import ToolCall


class WebWriteFileTests(unittest.TestCase):
    def test_missing_sentinel_creates_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "write_file",
                {"path": "new.txt", "content": "fresh", "expected_sha256": "missing"}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual((root / "new.txt").read_text(encoding="utf-8"), "fresh")

    def test_unversioned_write_preserves_input_newlines_as_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "write_file",
                {"path": "newlines.txt", "content": "A\nB\n"}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual((root / "newlines.txt").read_bytes(), b"A\nB\n")

    def test_missing_sentinel_rejects_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "old.txt"
            target.write_text("keep", encoding="utf-8")
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "write_file",
                {"path": "old.txt", "content": "new", "expected_sha256": "missing"}))
            self.assertEqual(result.status, "rejected")
            self.assertIn("expected_sha256", result.error)
            self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_explicit_digest_matches_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "old.txt"
            target.write_text("before", encoding="utf-8")
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "write_file",
                {"path": "old.txt", "content": "after",
                 "expected_sha256": digest}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual(target.read_text(encoding="utf-8"), "after")

    def test_wrong_digest_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "old.txt"
            target.write_text("before", encoding="utf-8")
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "write_file",
                {"path": "old.txt", "content": "after",
                 "expected_sha256": "0" * 64}))
            self.assertEqual(result.status, "rejected")
            self.assertEqual(target.read_text(encoding="utf-8"), "before")

    def test_file_tools_allow_task_tmpdir_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "ws"
            task_tmp = base / "task-tmp"
            root.mkdir()
            task_tmp.mkdir()
            with patch.dict(os.environ, {"TMPDIR": str(task_tmp)}):
                executor = WebToolExecutor(root)
                written = executor.execute(ToolCall(
                    "c1", "write_file",
                    {"path": str(task_tmp / "note.txt"), "content": "hello"}))
                read = executor.execute(ToolCall(
                    "c2", "read_file", {"path": str(task_tmp / "note.txt")}))
                listed = executor.execute(ToolCall(
                    "c3", "list_dir", {"path": str(task_tmp)}))
            self.assertEqual(written.status, "completed", written.error)
            self.assertEqual(read.status, "completed", read.error)
            self.assertEqual(read.output, "hello")
            self.assertEqual(listed.status, "completed", listed.error)
            self.assertIn("note.txt", listed.output)

    def test_ancestor_tmpdir_does_not_open_workspace_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "ws"
            root.mkdir()
            outside = base / "outside.txt"
            outside.write_text("secret", encoding="utf-8")
            with patch.dict(os.environ, {"TMPDIR": str(base)}):
                executor = WebToolExecutor(root)
                read = executor.execute(ToolCall(
                    "c1", "read_file", {"path": "../outside.txt"}))
            self.assertEqual(read.status, "failed")
            self.assertIn("path escapes workspace", read.error)

    def test_symlink_inside_tmpdir_cannot_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "ws"
            task_tmp = base / "task-tmp"
            root.mkdir()
            task_tmp.mkdir()
            outside = base / "secret.txt"
            outside.write_text("secret", encoding="utf-8")
            link = task_tmp / "escape.txt"
            try:
                link.symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("symlink not supported")
            with patch.dict(os.environ, {"TMPDIR": str(task_tmp)}):
                executor = WebToolExecutor(root)
                read = executor.execute(ToolCall(
                    "c1", "read_file", {"path": str(link)}))
            self.assertEqual(read.status, "failed")
            self.assertIn("path escapes workspace", read.error)


if __name__ == "__main__":
    unittest.main()
