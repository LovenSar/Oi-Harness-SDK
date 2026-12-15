from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

import local_chat_tools
from agent_runtime.contracts import ToolCall
from agent_runtime.tools import (
    is_abnormal_termination,
    parse_exit_code,
    shell_exit_code,
    split_status_marker,
)


class ShellStatusTests(unittest.TestCase):
    def test_exit_code_is_read_from_the_trailing_marker(self):
        self.assertEqual(parse_exit_code("output\n[exit 3]"), 3)
        self.assertEqual(parse_exit_code("output\n[exit 0]"), 0)
        self.assertIsNone(parse_exit_code("output"))

    def test_abnormal_termination_has_no_exit_code(self):
        self.assertTrue(is_abnormal_termination("partial\n[TIMEOUT 60s]"))
        self.assertTrue(is_abnormal_termination("partial\n[CANCELLED]"))
        self.assertTrue(is_abnormal_termination("partial\n[OUTPUT LIMIT]"))
        self.assertFalse(is_abnormal_termination("output\n[exit 1]"))

    def test_shell_exit_code_separates_clean_runs_from_killed_runs(self):
        self.assertEqual(shell_exit_code("all good"), 0)
        self.assertEqual(shell_exit_code("boom\n[exit 1]"), 1)
        self.assertIsNone(shell_exit_code("partial\n[TIMEOUT 60s]"))
        self.assertIsNone(shell_exit_code("partial\n[CANCELLED]"))

    def test_status_marker_is_split_from_the_body(self):
        body, marker = split_status_marker("output\n[exit 2]")
        self.assertEqual(body, "output")
        self.assertEqual(marker, "[exit 2]")
        self.assertEqual(split_status_marker("output"), ("output", ""))

    def test_clipping_keeps_the_exit_marker_visible(self):
        clipped = local_chat_tools._clip_output(
            "x" * 5000 + "\n[exit 1]", 4000, preserve_status=True)
        self.assertTrue(clipped.endswith("[exit 1]"))
        self.assertLessEqual(len(clipped), 4000 + 64)

    def test_clipping_keeps_the_timeout_marker_visible(self):
        clipped = local_chat_tools._clip_output(
            "x" * 5000 + "\n[TIMEOUT 60s]", 4000, preserve_status=True)
        self.assertTrue(clipped.endswith("[TIMEOUT 60s]"))

    def test_executor_records_the_exit_code_before_clipping(self):
        class Chat:
            def _execute_tool(self, call, cancel_event=None):
                return "y" * 6000 + "\n[exit 2]"

        result = local_chat_tools.ChatToolExecutor(Chat()).execute(
            ToolCall("call-1", "bash", {"command": "check"}))
        self.assertEqual(result.exit_code, 2)
        self.assertTrue(result.output.endswith("[exit 2]"))

    def test_executor_marks_a_killed_run_as_unknown(self):
        class Chat:
            def _execute_tool(self, call, cancel_event=None):
                return "partial\n[TIMEOUT 60s]"

        result = local_chat_tools.ChatToolExecutor(Chat()).execute(
            ToolCall("call-1", "bash", {"command": "check"}))
        self.assertIsNone(result.exit_code)


if __name__ == "__main__":
    unittest.main()
