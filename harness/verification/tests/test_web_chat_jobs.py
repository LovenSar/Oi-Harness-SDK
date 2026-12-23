"""Background shell job tool: start/status/wait/stop, bounds and cleanup."""
from __future__ import annotations

import os
import re
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from oi_core.contracts import ToolCall

from harness.tools.web_chat.jobs import (
    MAX_RUNNING_JOBS,
    TAIL_CHARS_MAX,
    ShellJobManager,
)
from harness.tools.web_chat.tools import WebToolExecutor, _bash_executable


def _call(action: str, **args) -> ToolCall:
    return ToolCall(id=f"c-{action}", name="job",
                    arguments={"action": action, **args})


@unittest.skipIf(_bash_executable() is None, "bash is unavailable")
class ShellJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.manager = ShellJobManager(self.workspace, max_seconds=60)

    def tearDown(self) -> None:
        self.manager.cancel_all()
        self._tmp.cleanup()

    def _handle(self, action: str, cancel=None, **args):
        return self._handle_on(self.manager, action, cancel=cancel, **args)

    def _handle_on(self, manager, action: str, cancel=None, **args):
        call = _call(action, **args)
        return manager.handle(call, call.arguments, cancel=cancel)

    def _start(self, command: str) -> str:
        result = self._handle("start", command=command)
        self.assertEqual(result.status, "completed", result.error)
        job_id = re.search(r"\bjob ([0-9a-f]{12}) started", result.output).group(1)
        return job_id

    def _wait(self, job_id: str, seconds: int = 15):
        return self._handle("status", job_id=job_id, wait_seconds=seconds)

    def test_start_wait_returns_rc_and_output(self) -> None:
        job_id = self._start("echo JOB_MARKER_OK")
        result = self._wait(job_id)
        self.assertEqual(result.status, "completed")
        self.assertIn("exited rc=0", result.output)
        self.assertIn("JOB_MARKER_OK", result.output)

    def test_failing_command_keeps_real_exit_code(self) -> None:
        job_id = self._start("echo before; exit 3")
        result = self._wait(job_id)
        self.assertIn("exited rc=3", result.output)
        self.assertIn("before", result.output)

    def test_wait_blocks_until_completion_in_one_call(self) -> None:
        job_id = self._start("sleep 1; echo DONE_WAIT")
        started = time.monotonic()
        result = self._wait(job_id, seconds=15)
        self.assertGreaterEqual(time.monotonic() - started, 0.9)
        self.assertIn("exited rc=0", result.output)
        self.assertIn("DONE_WAIT", result.output)

    def test_status_without_wait_reports_running(self) -> None:
        job_id = self._start("sleep 5")
        result = self._handle("status", job_id=job_id)
        self.assertIn("running", result.output)
        self._handle("stop", job_id=job_id)

    def test_stop_terminates_running_job(self) -> None:
        job_id = self._start("sleep 30")
        result = self._handle("stop", job_id=job_id)
        self.assertIn("stopped", result.output)
        again = self._handle("status", job_id=job_id)
        self.assertIn("stopped", again.output)

    def test_timeout_state_when_lifetime_expires(self) -> None:
        manager = ShellJobManager(self.workspace, max_seconds=60)
        try:
            result = self._handle_on(manager, "start", command="sleep 30")
            job_id = result.output.split()[1]
            job = manager._jobs[job_id]
            job.deadline = time.monotonic() - 1
            status = self._handle_on(manager, "status", job_id=job_id, wait_seconds=5)
            self.assertIn("timeout", status.output)
        finally:
            manager.cancel_all()

    def test_cancel_all_kills_running_jobs(self) -> None:
        first = self._start("sleep 30")
        second = self._start("sleep 30")
        self.assertEqual(self.manager.cancel_all(), 2)
        for job_id in (first, second):
            result = self._handle("status", job_id=job_id)
            self.assertIn("stopped", result.output)

    def test_running_job_limit(self) -> None:
        for _ in range(MAX_RUNNING_JOBS):
            self._start("sleep 30")
        result = self._handle("start", command="echo overflow")
        self.assertEqual(result.status, "failed")
        self.assertIn("too many running jobs", result.error)

    def test_unknown_job_and_bad_action_fail(self) -> None:
        unknown = self._handle("status", job_id="nope")
        self.assertEqual(unknown.status, "failed")
        bad = self._handle("restart")
        self.assertEqual(bad.status, "failed")
        empty = self._handle("start")
        self.assertEqual(empty.status, "failed")

    def test_log_tail_is_bounded_and_points_to_full_log(self) -> None:
        job_id = self._start(
            "i=0; while [ $i -lt 400 ]; do "
            "echo line-$i-012345678901234567890123456789; i=$((i+1)); done")
        result = self._wait(job_id)
        self.assertIn("exited rc=0", result.output)
        self.assertIn("[log tail:", result.output)
        self.assertIn("line-399", result.output)
        self.assertNotIn("line-0-", result.output)
        tail_body = result.output.split("[log tail:", 1)[1]
        self.assertLessEqual(len(tail_body), TAIL_CHARS_MAX + 300)

    def test_jobs_live_under_workspace_and_list_summary(self) -> None:
        job_id = self._start("echo CONFINE")
        self._wait(job_id)
        self.assertTrue((self.workspace / ".jobs" / job_id / "output.log").is_file())
        summary = self._handle("status")
        self.assertIn(job_id, summary.output)
        self.assertIn("exited", summary.output)

    def test_wait_respects_cancel_event(self) -> None:
        job_id = self._start("sleep 30")
        cancel = threading.Event()
        cancel.set()
        result = self._handle("status", job_id=job_id, wait_seconds=30, cancel=cancel)
        self.assertEqual(result.status, "cancelled")
        self._handle("stop", job_id=job_id)

    def test_job_outputs_include_remaining_clock_when_deadline_exposed(self) -> None:
        with mock.patch.dict(
                os.environ, {"OI_RUN_DEADLINE_EPOCH": str(time.time() + 180)}):
            started = self._handle("start", command="echo CLOCK_JOB")
            self.assertEqual(started.status, "completed", started.error)
            self.assertRegex(
                started.output.splitlines()[0],
                r"^\[clock \d\d:\d\d:\d\d, \d+s left\]$")
            job_id = re.search(
                r"\bjob ([0-9a-f]{12}) started", started.output).group(1)
            result = self._wait(job_id)
            self.assertIn("CLOCK_JOB", result.output)
            self.assertRegex(
                result.output.splitlines()[0],
                r"^\[clock \d\d:\d\d:\d\d, \d+s left\]$")

    def test_executor_dispatches_job_with_cancel(self) -> None:
        executor = WebToolExecutor(self.workspace)
        try:
            started = executor.execute(_call("start", command="echo VIA_EXEC"))
            self.assertEqual(started.status, "completed", started.error)
            job_id = started.output.split()[1]
            result = executor.execute_with_cancel(
                _call("status", job_id=job_id, wait_seconds=15), threading.Event())
            self.assertIn("VIA_EXEC", result.output)
        finally:
            executor.jobs.cancel_all()

    def test_job_preserves_custom_path_marker(self) -> None:
        marker = "oi_path_probe_job_7c1f"
        bin_dir = self.workspace / marker
        bin_dir.mkdir()
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        with mock.patch.dict(os.environ, env, clear=False):
            job_id = self._start(
                'case "$PATH" in *oi_path_probe_job_7c1f*) '
                'echo PATH_HAS_MARKER;; *) echo PATH_MISSING;; esac')
            result = self._wait(job_id)
        self.assertEqual(result.status, "completed", result.error)
        self.assertIn("PATH_HAS_MARKER", result.output)


if __name__ == "__main__":
    unittest.main()
