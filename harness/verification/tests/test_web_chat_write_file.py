"""write_file 的 expected_sha256 契约测试（Web 控制台工具）。"""
from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
