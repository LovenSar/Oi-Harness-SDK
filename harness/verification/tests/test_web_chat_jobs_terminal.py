"""G0-2：后台 job 终态事件通知、Condition 唤醒与会话内 steer 推送。

覆盖：
- exited/timeout/stopped 终态回调各恰好一次，终态不可被改写；
- ``_status(wait_seconds>0)`` 在 job 提前完成时远小于等待窗口返回；超时仍 running；
- 推送文本含 job id/state/rc；无监听者时 poll 读盘兜底仍能读到终态 rc；
- 事件唤醒延迟基准（计时实测）；Hypothesis 断言终态不可变、回调不重放。
"""
from __future__ import annotations

import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings, strategies as st

from oi_core.contracts import ToolCall

from harness.tools.web_chat.jobs import (
    _Job,
    _POLL_INTERVAL,
    ShellJobManager,
)
from harness.tools.web_chat.tools import WebToolExecutor, _bash_executable
from harness.tools.web_chat.server import ChatSession

NO_BASH = _bash_executable() is None


class _FakeModel:
    output_token_limit = 4096

    def complete(self, messages):
        return None

    def complete_with_context(self, messages, request_context):
        return None

    def estimate_request_tokens(self, messages, output_tokens: int = 0):
        return 16

    def format_tool_results(self, results):
        return []


def _call(action: str, **args) -> ToolCall:
    return ToolCall(id=f"c-{action}", name="job",
                    arguments={"action": action, **args})


@unittest.skipIf(NO_BASH, "bash is unavailable")
class JobTerminalNotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.manager = ShellJobManager(self.workspace, max_seconds=60)

    def tearDown(self) -> None:
        self.manager.cancel_all()
        self._tmp.cleanup()

    def _start(self, command: str) -> str:
        call = _call("start", command=command)
        result = self.manager.handle(call, call.arguments)
        self.assertEqual(result.status, "completed", result.error)
        return result.output.split()[1]

    def _wait(self, job_id: str, seconds: int = 10):
        call = _call("status", job_id=job_id, wait_seconds=seconds)
        return self.manager.handle(call, call.arguments)

    def test_exited_callback_fires_once(self) -> None:
        events: list[tuple[str, str, int | None]] = []
        self.manager.add_terminal_listener(
            lambda j: events.append((j.id, j.state, j.rc)))
        job_id = self._start("echo OK_TERMINAL")
        self._wait(job_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][1], "exited")
        self.assertEqual(events[0][2], 0)
        snap = self.manager.job_snapshot(job_id)
        self.assertEqual(snap["state"], "exited")
        self.assertEqual(snap["rc"], 0)

    def test_timeout_callback_fires_once(self) -> None:
        events: list[tuple[str, int | None]] = []
        self.manager.add_terminal_listener(
            lambda j: events.append((j.state, j.rc)))
        job_id = self._start("sleep 30")
        job = self.manager._jobs[job_id]
        job.deadline = time.monotonic() - 1
        self._wait(job_id, seconds=5)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "timeout")

    def test_stop_callback_fires_once(self) -> None:
        events: list[str] = []
        self.manager.add_terminal_listener(lambda j: events.append(j.state))
        job_id = self._start("sleep 30")
        call = _call("stop", job_id=job_id)
        self.manager.handle(call, call.arguments)
        self.assertEqual(events, ["stopped"])

    def test_status_wakes_far_before_wait_deadline(self) -> None:
        job_id = self._start("sleep 0.4")
        started = time.monotonic()
        result = self._wait(job_id, seconds=10)
        elapsed = time.monotonic() - started
        # 提前完成：返回耗时远小于 10s 等待窗口；事件唤醒不应再睡满轮询周期。
        self.assertLess(elapsed, 1.0)
        self.assertIn("exited rc=0", result.output)

    def test_timeout_wait_still_reports_running(self) -> None:
        job_id = self._start("sleep 30")
        call = _call("status", job_id=job_id, wait_seconds=0.3)
        result = self.manager.handle(call, call.arguments)
        self.assertIn("running", result.output)

    def test_poll_fallback_reaches_rc_without_listener(self) -> None:
        # 不注册任何监听者：poll 读盘兜底，终态 rc 仍可取出。
        job_id = self._start("exit 5")
        result = self._wait(job_id)
        self.assertIn("exited rc=5", result.output)

    def test_event_wake_latency_below_poll_interval(self) -> None:
        # 计时基准：5 个短任务，从启动到 status 返回的端到端唤醒耗时，
        # 中位数应小于两个轮询周期（事件通知路径，不靠睡满轮询）。
        latencies: list[float] = []
        for _ in range(5):
            job_id = self._start("sleep 0.25")
            started = time.monotonic()
            self._wait(job_id, seconds=10)
            latencies.append(time.monotonic() - started)
        latencies.sort()
        median = latencies[len(latencies) // 2]
        self.assertLess(median, 2 * _POLL_INTERVAL)

    def test_session_steer_payload_contains_id_state_rc(self) -> None:
        executor = WebToolExecutor(self.workspace)
        session = ChatSession(
            self.workspace, adapter=_FakeModel(), executor=executor,
            use_journal=False)
        session.busy = True  # 模拟运行中：终态推送才进入 steer 队列
        try:
            started = executor.execute(
                _call("start", command="echo SESSION_PUSH; exit 7"))
            self.assertEqual(started.status, "completed", started.error)
            job_id = started.output.split()[1]
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with session.lock:
                    if session.steers:
                        break
                time.sleep(0.02)
            self.assertTrue(session.steers, "terminal job pushed no steer")
            text = session.steers[-1]["text"]
            self.assertEqual(session.steers[-1]["text"], text)
            self.assertIn(job_id, text)
            self.assertIn("state=exited", text)
            self.assertIn("rc=7", text)
            # 终态通知只是普通 steer，绝不能被边界 checker 当成取消指令。
            self.assertFalse(session._job_interrupt_checker())
        finally:
            session.close()
            executor.jobs.cancel_all()

    def test_only_explicit_interrupt_steer_requests_boundary_cancel(self) -> None:
        session = ChatSession(
            self.workspace, adapter=_FakeModel(), use_journal=False)
        session.busy = True
        try:
            self.assertTrue(session.add_steer("normal guidance")["ok"])
            self.assertFalse(session._job_interrupt_checker())
            self.assertTrue(session.add_steer(
                "stop after this boundary", interrupt=True)["ok"])
            self.assertTrue(session._job_interrupt_checker())
        finally:
            session.close()

    @given(state=st.sampled_from(("exited", "timeout", "stopped")),
           rc=st.integers(min_value=0, max_value=127))
    @settings(max_examples=20, deadline=None)
    def test_terminal_state_does_not_rewrite(self, state: str, rc: int) -> None:
        job = _Job("hyp", "cmd", self.workspace, None, None, 60)
        job.state, job.rc = state, rc
        events: list[str] = []
        self.manager.add_terminal_listener(lambda j: events.append(j.id))
        self.manager._fire_terminal(job)
        self.manager._refresh(job)
        self.manager._refresh(job)
        self.assertEqual(events, ["hyp"])
        self.assertEqual(job.state, state)
        self.assertEqual(job.rc, rc)


if __name__ == "__main__":
    unittest.main()
