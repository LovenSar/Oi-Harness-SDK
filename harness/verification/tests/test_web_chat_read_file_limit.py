"""read_file 大文件输出上限与避免重复落盘的回归测试。"""
from __future__ import annotations

import hashlib
import re
import tempfile
import unittest
from pathlib import Path

from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.contracts import ToolCall
from oi_core.tools import TOOL_SPECS


class WebReadFileLimitTests(unittest.TestCase):
    def test_small_file_is_returned_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "small.txt").write_text("hello", encoding="utf-8")
            result = WebToolExecutor(root).execute(
                ToolCall("c1", "read_file", {"path": "small.txt"}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual(result.output, "hello")

    def test_include_version_returns_current_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "small.txt"
            path.write_text("hello", encoding="utf-8")
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "read_file", {"path": "small.txt", "include_version": True}))
            expected = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(result.status, "completed", result.error)
            self.assertIn("hello", result.output)
            self.assertIn(f"[file-version sha256={expected}]", result.output)

    def test_include_version_respects_max_chars(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "large.txt"
            path.write_text("x" * 5000, encoding="utf-8")
            result = WebToolExecutor(root).execute(ToolCall(
                "c1", "read_file", {
                    "path": "large.txt", "include_version": True,
                    "max_chars": 120}))
            expected = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(result.status, "completed", result.error)
            self.assertLessEqual(len(result.output), 120)
            self.assertIn(f"[file-version sha256={expected}]", result.output)

    def test_include_version_hash_drives_conditional_write_and_rejects_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "versioned.txt"
            path.write_text("old", encoding="utf-8")
            executor = WebToolExecutor(root)
            observed = executor.execute(ToolCall(
                "c1", "read_file", {"path": "versioned.txt", "include_version": True}))
            match = re.search(r"\[file-version sha256=([0-9a-f]{64})\]", observed.output)
            self.assertIsNotNone(match)
            version = match.group(1)
            updated = executor.execute(ToolCall(
                "c2", "write_file", {
                    "path": "versioned.txt", "content": "new",
                    "expected_sha256": version}))
            self.assertEqual(updated.status, "completed", updated.error)
            stale = executor.execute(ToolCall(
                "c3", "write_file", {
                    "path": "versioned.txt", "content": "stale",
                    "expected_sha256": version}))
            self.assertEqual(stale.status, "rejected")
            self.assertEqual(path.read_text(encoding="utf-8"), "new")

    def test_large_file_is_bounded_with_bash_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            content = "HEAD-" + ("x" * 20_000) + "-TAIL"
            (root / "big.txt").write_text(content, encoding="utf-8")
            limit = TOOL_SPECS["read_file"].max_output_chars
            result = WebToolExecutor(root).execute(
                ToolCall("c1", "read_file", {"path": "big.txt", "max_chars": 100_000}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertLessEqual(len(result.output), limit)
            self.assertTrue(result.output.startswith("HEAD-"))
            self.assertIn("output truncated", result.output)
            self.assertIn("Use bash head/tail/sed", result.output)
            self.assertFalse((root / "artifacts").exists())

    def test_requested_max_chars_is_honored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "big.txt").write_text("y" * 5000, encoding="utf-8")
            result = WebToolExecutor(root).execute(
                ToolCall("c1", "read_file", {"path": "big.txt", "max_chars": 500}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertLessEqual(len(result.output), 500)
            self.assertIn("output truncated", result.output)

    def test_reopening_spilled_file_does_not_create_new_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts = root / "artifacts"
            artifacts.mkdir()
            spilled = artifacts / "full.txt"
            spilled.write_text("z" * 30_000, encoding="utf-8")
            result = WebToolExecutor(root).execute(
                ToolCall("c1", "read_file", {"path": str(spilled)}))
            self.assertEqual(result.status, "completed", result.error)
            self.assertLessEqual(len(result.output), TOOL_SPECS["read_file"].max_output_chars)
            self.assertEqual([item.name for item in artifacts.iterdir()], ["full.txt"])


if __name__ == "__main__":
    unittest.main()
