"""Native background shell jobs for the web console executor.

Models used to hand-roll ``(cmd > log 2>&1; echo rc=$? > log.rc) &`` and then
burn turns on ``sleep``-polling; one long ``docker commit`` could consume a
whole run without ever reaching the packaging step.  This manager exposes the
same capability as a first-class tool: one call starts the job, one bounded
call waits for its result, and every running job is killed at run end.

States: running -> exited(rc) | timeout | stopped.  Transitions happen in
``_refresh`` (rc file or wrapper exit) and the reaper thread (max lifetime);
``stop``/``cancel_all`` force the stopped state.  Terminal states never change
again, so status output is stable once a job finishes.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Mapping
from uuid import uuid4

from oi_core.contracts import ToolCall, ToolResult
from oi_core.tools import ToolSpec

from .tools import (
    WINDOWS_SHELL_GATE,
    WindowsProcessJob,
    _bash_executable,
    _budget_note,
    _child_environment,
    _kill_process_tree,
)

# 终态（exited/timeout/stopped）结果里的 rc 与状态文本是后续决策依据，
# 丢掉结果就丢掉了状态，不属于可回捞的批量数据；job 输出短且低频，整体
# 标记为不可微压缩，避免旧轮次的终态结果被 micro-compact 折叠清空。
JOB_TOOL_SPEC = ToolSpec(
    "job", ("action",), ("command", "job_id", "wait_seconds", "tail_lines"),
    capabilities=("shell.exec",), concurrent_safe=True,
    micro_compactable=False)

MAX_RUNNING_JOBS = 8
DEFAULT_MAX_SECONDS = 1800
MAX_WAIT_SECONDS = 600
TAIL_LINES_DEFAULT = 40
TAIL_LINES_MAX = 200
TAIL_CHARS_MAX = 4000
_POLL_INTERVAL = 0.5


def _posix_path(path: Path) -> str:
    """Git Bash on Windows accepts forward slashes; POSIX paths pass through."""
    return str(path).replace("\\", "/")


class _Job:
    """One background process group plus its on-disk log and rc marker."""

    def __init__(self, job_id: str, command: str, directory: Path,
                 process: subprocess.Popen, process_job: Any | None,
                 max_seconds: int) -> None:
        self.id = job_id
        self.command = command
        self.dir = directory
        self.log_path = directory / "output.log"
        self.rc_path = directory / "rc"
        self.process = process
        self.process_job = process_job
        self.started = time.monotonic()
        self.deadline = self.started + max_seconds
        self.state = "running"
        self.rc: int | None = None
        # 终态回调只触发一次；终态本身也不可再被改写。
        self.terminal_notified = False

    def elapsed(self) -> int:
        return int(time.monotonic() - self.started)


class ShellJobManager:
    """Dispatch-style ``job`` tool: start / status / stop inside one workspace."""

    def __init__(self, workspace: Path, *,
                 max_seconds: int = DEFAULT_MAX_SECONDS) -> None:
        self.workspace = Path(workspace).resolve()
        self.root = self.workspace / ".jobs"
        self.max_seconds = max(60, int(max_seconds))
        # RLock：终态通知在收割/终止路径内递归取锁；同线程可重入。
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._jobs: dict[str, _Job] = {}
        self._listeners: list[Callable[[_Job], None]] = []
        self._reaper = threading.Thread(
            target=self._reap, name="shell-jobs-reaper", daemon=True)
        self._reaper.start()

    # ---- tool entry ----------------------------------------------------
    def handle(self, call: ToolCall, args: Mapping[str, Any],
               cancel: Any | None = None) -> ToolResult:
        action = str(args.get("action") or "").strip().lower()
        if action == "start":
            result = self._start(call, args)
        elif action == "status":
            result = self._status(call, args, cancel)
        elif action == "stop":
            result = self._stop(call, args)
        else:
            return self._fail(call, "action must be start, status or stop")
        return self._attach_budget(result)

    @staticmethod
    def _attach_budget(result: ToolResult) -> ToolResult:
        """job 也带剩余时间钟：避免异步等待期间模型丢失截止时间感知。"""
        note = _budget_note()
        if not note or not result.output:
            return result
        # 与 bash 工具一致放首行：长输出 spill 预览只保留头部和状态标记，
        # 时钟放末尾在截断时会消失。
        return replace(result, output=f"{note}\n{result.output}")

    @staticmethod
    def _fail(call: ToolCall, error: str) -> ToolResult:
        return ToolResult(call_id=call.id, name=call.name, output="",
                          status="failed", error=error)

    @staticmethod
    def _ok(call: ToolCall, output: str) -> ToolResult:
        return ToolResult(call_id=call.id, name=call.name, output=output,
                          status="completed", error="", exit_code=0)

    # ---- actions -------------------------------------------------------
    def _start(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return self._fail(call, "command is required for action=start")
        with self._lock:
            running = sum(1 for job in self._jobs.values()
                          if job.state == "running")
            if running >= MAX_RUNNING_JOBS:
                return self._fail(
                    call, f"too many running jobs ({running}); "
                    "wait for or stop one first")
        bash = _bash_executable()
        if os.name == "nt" and (
                not bash or WINDOWS_SHELL_GATE is None
                or WindowsProcessJob is None or not sys.executable):
            return self._fail(
                call, "bash or Windows process isolation is unavailable; "
                "job was not started")
        job_id = uuid4().hex[:12]
        directory = self.root / job_id
        directory.mkdir(parents=True, exist_ok=True)
        cmd_path = directory / "cmd.sh"
        wrapper_path = directory / "wrapper.sh"
        cmd_path.write_text(
            command if command.endswith("\n") else command + "\n",
            encoding="utf-8", newline="\n")
        log = shlex.quote(_posix_path(directory / "output.log"))
        rc = shlex.quote(_posix_path(directory / "rc"))
        # Source the command so the wrapper stays one shell; the rc marker is
        # written even when the command fails, which is what status waits on.
        wrapper_path.write_text(
            f". {shlex.quote(_posix_path(cmd_path))} > {log} 2>&1\n"
            f"printf '%s' \"$?\" > {rc}\n",
            encoding="utf-8", newline="\n")
        spawn_err = open(directory / "spawn.err", "wb")
        try:
            options: dict[str, Any] = {
                "cwd": str(self.workspace),
                "stdout": subprocess.DEVNULL,
                "stderr": spawn_err,
                "env": _child_environment(),
            }
            if os.name == "nt":
                wrapper_arg = _posix_path(wrapper_path).replace('"', '\\"')
                argv = [sys.executable, "-c", WINDOWS_SHELL_GATE, bash,
                        f'. "{wrapper_arg}"']
                options["stdin"] = subprocess.PIPE
                options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                # 不用 -l：登录 shell 会覆盖调用方 PATH，使自定义工具目录前缀失效。
                argv = [bash or "/bin/sh", str(wrapper_path)]
                options["start_new_session"] = True
            process = subprocess.Popen(argv, **options)
        except Exception as exc:
            spawn_err.close()
            return self._fail(call, f"{type(exc).__name__}: {exc}")
        finally:
            if not spawn_err.closed:
                spawn_err.close()
        process_job = None
        if os.name == "nt":
            try:
                process_job = WindowsProcessJob.attach(process.pid)
                if process_job is None or process.stdin is None:
                    raise RuntimeError("Windows process job attach failed")
                process.stdin.write(b"\n")
                process.stdin.close()
            except Exception as exc:
                _kill_process_tree(process, process_job)
                return self._fail(
                    call, f"job was not started: {type(exc).__name__}: {exc}")
        job = _Job(job_id, command, directory, process, process_job,
                   self.max_seconds)
        with self._lock:
            self._jobs[job_id] = job
        return self._ok(call, (
            f"job {job_id} started (pid {process.pid}), max {self.max_seconds}s\n"
            f"log: {_posix_path(job.log_path)}\n"
            f"wait for it with: job action=status job_id={job_id} "
            "wait_seconds=120; keep working meanwhile"))

    def _status(self, call: ToolCall, args: Mapping[str, Any],
                cancel: Any | None) -> ToolResult:
        job_id = str(args.get("job_id") or "").strip()
        if not job_id:
            return self._ok(call, self._summary())
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return self._fail(call, f"unknown job_id: {job_id}")
        try:
            wait_seconds = max(0, min(int(args.get("wait_seconds") or 0),
                                      MAX_WAIT_SECONDS))
        except (TypeError, ValueError):
            wait_seconds = 0
        try:
            tail_lines = max(1, min(int(args.get("tail_lines") or
                                        TAIL_LINES_DEFAULT), TAIL_LINES_MAX))
        except (TypeError, ValueError):
            tail_lines = TAIL_LINES_DEFAULT
        wait_deadline = time.monotonic() + wait_seconds
        while True:
            self._refresh(job)
            if job.state != "running":
                break
            if time.monotonic() >= wait_deadline:
                break
            if cancel is not None and cancel.is_set():
                return ToolResult(
                    call_id=call.id, name=call.name,
                    output=f"job {job_id} still running\n[CANCELLED]",
                    status="cancelled", error="cancelled by user")
            # 终态由收割线程 _refresh 发现后经条件变量唤醒；轮询读盘仍是
            # 崩溃/漏通知兜底。等待被终态通知或下一个轮询点唤醒，不做固定 sleep。
            remaining = max(0.01, wait_deadline - time.monotonic())
            with self._condition:
                self._condition.wait(timeout=min(_POLL_INTERVAL, remaining))
        return self._ok(call, self._render(job, tail_lines))

    def _stop(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        job_id = str(args.get("job_id") or "").strip()
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            return self._fail(call, f"unknown job_id: {job_id}")
        self._terminate(job, "stopped")
        return self._ok(call, f"job {job_id} stopped\n{self._render(job, 10)}")

    # ---- state machine ---------------------------------------------------
    def add_terminal_listener(self, callback: Callable[[_Job], None]) -> None:
        """注册终态回调；job 转终态时在管理器锁外调用，回调异常不影响收割。"""
        with self._lock:
            self._listeners.append(callback)

    def _fire_terminal(self, job: _Job) -> None:
        """终态只通知一次：收集回调后在锁外触发，并唤醒等待中的 status。"""
        with self._lock:
            if job.terminal_notified:
                return
            job.terminal_notified = True
            listeners = list(self._listeners)
            self._condition.notify_all()
        for callback in listeners:
            try:
                callback(job)
            except Exception:
                pass

    def job_snapshot(self, job_id: str) -> dict[str, Any] | None:
        """只读快照：id/state/rc/elapsed，避免把内部 _Job 暴露给会话层。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {"id": job.id, "state": job.state, "rc": job.rc,
                    "elapsed": job.elapsed()}

    def _refresh(self, job: _Job) -> None:
        """running -> exited/timeout; terminal states are never rewritten."""
        with self._lock:
            if job.state != "running":
                return
            rc = self._read_rc(job)
            if rc is not None:
                # The wrapper writes rc just before exiting; reap it so an
                # inherited spawn.err handle is closed before callers clean up.
                if job.process is not None:
                    try:
                        job.process.wait(timeout=2)
                    except (OSError, subprocess.SubprocessError):
                        pass
                job.state, job.rc = "exited", rc
                self._fire_terminal(job)
                return
            code = job.process.poll()
            if code is not None:
                # Wrapper died without writing rc (killed externally).
                job.state, job.rc = "exited", code
                self._fire_terminal(job)
                return
            if time.monotonic() >= job.deadline:
                self._terminate_locked(job, "timeout")

    def _read_rc(self, job: _Job) -> int | None:
        try:
            raw = job.rc_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    def _terminate(self, job: _Job, state: str) -> None:
        with self._lock:
            self._terminate_locked(job, state)

    def _terminate_locked(self, job: _Job, state: str) -> None:
        if job.state != "running":
            return
        try:
            _kill_process_tree(job.process, job.process_job)
        except Exception:
            pass
        try:
            job.process.wait(timeout=2)
        except Exception:
            pass
        job.state = state
        self._fire_terminal(job)

    def _reap(self) -> None:
        while True:
            time.sleep(_POLL_INTERVAL)
            with self._lock:
                jobs = list(self._jobs.values())
            for job in jobs:
                self._refresh(job)

    def cancel_all(self) -> int:
        """Kill every running job; called on stop_run and at run end."""
        with self._lock:
            jobs = [job for job in self._jobs.values()
                    if job.state == "running"]
        for job in jobs:
            self._terminate(job, "stopped")
        return len(jobs)

    # ---- rendering -------------------------------------------------------
    def _summary(self) -> str:
        with self._lock:
            jobs = list(self._jobs.values())
        if not jobs:
            return "no jobs"
        lines = []
        for job in jobs:
            self._refresh(job)
            rc = "" if job.rc is None else f" rc={job.rc}"
            lines.append(f"{job.id} {job.state}{rc} {job.elapsed()}s "
                         f"{job.command[:60]}")
        return "\n".join(lines)

    def _render(self, job: _Job, tail_lines: int) -> str:
        rc = "" if job.rc is None else f" rc={job.rc}"
        head = f"job {job.id} {job.state}{rc} elapsed={job.elapsed()}s"
        try:
            text = job.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if not text:
            return head + "\n[no output yet]"
        lines = text.splitlines()
        tail = "\n".join(lines[-tail_lines:])
        if len(tail) > TAIL_CHARS_MAX:
            tail = tail[-TAIL_CHARS_MAX:]
        header = (f"[log tail: {_posix_path(job.log_path)} | {len(text)} chars"
                  " total — bash tail/grep this path for more]")
        return f"{head}\n{header}\n{tail}"