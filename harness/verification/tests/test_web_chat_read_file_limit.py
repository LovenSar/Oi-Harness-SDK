"""read_file 大文件输出上限与避免重复落盘的回归测试。"""
from __future__ import annotations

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
