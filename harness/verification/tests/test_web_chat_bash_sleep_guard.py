"""前台 bash 长 sleep 拦截的行为测试。"""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.web_chat.tools import (
    FOREGROUND_SLEEP_GUARD_ENV,
    WebToolExecutor,
    _foreground_sleep_seconds,
)
from oi_core.contracts import ToolCall


class ForegroundSleepParserTests(unittest.TestCase):
    def test_detects_common_foreground_sleep_patterns(self):
        cases = {
            "sleep 45; tail -n 5 build.log": 45.0,
            "cd $TMPDIR && (docker pull img > pull.log 2>&1) & sleep 25; tail pull.log": 25.0,
            "for i in 1 2 3; do sleep 8; done": 8.0,
            "timeout 60 sleep 25": 25.0,
            "sleep 1m": 60.0,
            "sleep 1 10": 11.0,
            "env -u FOO sleep 30": 30.0,
            "nice -n 10 sleep 40": 40.0,
            "sleep infinity": math.inf,
        }
        for command, expected in cases.items():
            with self.subTest(command=command):
                self.assertEqual(_foreground_sleep_seconds(command), expected)

    def test_ignores_quoted_comments_and_heredoc_data(self):
        cases = [
            'echo "sleep 60"',
            "echo 'sleep 60'",
            "grep -n 'sleep 30' build.log",
            "# sleep 60\necho ok",
            "cat > run.sh <<'EOF'\nsleep 60\nEOF\necho done",
            "python3 - <<EOF\nimport time\ntime.sleep(30)\nEOF",
        ]
        for command in cases:
            with self.subTest(command=command):
                self.assertEqual(_foreground_sleep_seconds(command), 0.0)


class ForegroundSleepExecutorTests(unittest.TestCase):
    def _executor(self, root: Path) -> WebToolExecutor:
        return WebToolExecutor(root)

    def test_rejects_long_sleep_before_spawning_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            executor = self._executor(Path(tmp))
            with patch.dict(os.environ, {FOREGROUND_SLEEP_GUARD_ENV: ""}), \
                    patch("harness.tools.web_chat.tools._run_process") as run:
                result = executor.execute(ToolCall(
                    "c1", "bash", {"command": "sleep 45; tail -n 5 build.log"}))
            run.assert_not_called()
            self.assertEqual(result.status, "rejected")
            self.assertEqual(result.exit_code, 2)
            self.assertIn("job action=start", result.output)
            self.assertIn("sleep 45s", result.output)

    def test_allows_short_sleep_and_runs_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            executor = self._executor(Path(tmp))
            with patch.dict(os.environ, {FOREGROUND_SLEEP_GUARD_ENV: ""}), \
                    patch("harness.tools.web_chat.tools._run_process",
                          return_value=(b"ok", b"", 0, False, False)) as run:
                result = executor.execute(ToolCall(
                    "c1", "bash", {"command": "sleep 5; echo ok"}))
            run.assert_called_once()
            self.assertEqual(result.status, "completed")
            self.assertIn("ok", result.output)

    def test_env_threshold_and_disable_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            executor = self._executor(Path(tmp))
            with patch.dict(os.environ, {FOREGROUND_SLEEP_GUARD_ENV: "6"}), \
                    patch("harness.tools.web_chat.tools._run_process") as run:
                result = executor.execute(ToolCall(
                    "c1", "bash", {"command": "sleep 6"}))
            run.assert_not_called()
            self.assertEqual(result.status, "rejected")
            self.assertIn("6s guard", result.output)

            with patch.dict(os.environ, {FOREGROUND_SLEEP_GUARD_ENV: "0"}), \
                    patch("harness.tools.web_chat.tools._run_process",
                          return_value=(b"ok", b"", 0, False, False)) as run:
                result = executor.execute(ToolCall(
                    "c2", "bash", {"command": "sleep 60"}))
            run.assert_called_once()
            self.assertEqual(result.status, "completed")