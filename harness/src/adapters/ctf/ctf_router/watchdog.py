"""External watchdog for the CTF router and its worker processes.

The router writes one status snapshot per tick. A blocked platform call, a
dead worker finalizer, or a crashed process stops that heartbeat. The
watchdog owns the router process, restarts it when the heartbeat is stale,
and terminates worker process trees before a restart so a recovered router
does not race orphaned work.

Run standalone with ``python -m adapters.ctf.ctf_router.watchdog
--spec <path>``. The spec is written by the local console launcher.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping

from adapters.ctf.ctf_router.supervisor_support import read_json_file

DEFAULT_STALE_SECONDS = 180.0
DEFAULT_POLL_SECONDS = 5.0
DEFAULT_STARTUP_GRACE_SECONDS = 45.0
# A replacement router may spend longer than the normal grace on the first
# platform sync or a provisioning call while the status file still names the
# previous pid. Do not kill a live child that has not published its own
# heartbeat yet; this is a startup wait, not a stale-router condition.
CHILD_START_GRACE_SECONDS = 300.0
# Retained for compatibility with existing launcher specs. The watchdog
# no longer stops after any fixed number of router restarts.
DEFAULT_MAX_RESTARTS = 0
DEFAULT_RESTART_BACKOFF_SECONDS = 5.0
DEFAULT_MAX_BACKOFF_SECONDS = 300.0
SHUTDOWN_GRACE_SECONDS = 30.0
DEFAULT_STATE_FILE = "router_watchdog_state.json"
DEFAULT_STOP_FILE = "router_watchdog.stop"


def pid_alive(pid: Any) -> bool:
    """Return True when the process exists, including access-denied cases."""
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    if os.name == "nt":
        process_query_limited = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited, False, value)
        if handle:
            exit_code = ctypes.c_ulong(0)
            try:
                if kernel32.GetExitCodeProcess(
                        handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == still_active
                return True
            finally:
                kernel32.CloseHandle(handle)
        # ERROR_ACCESS_DENIED still means another process owns the PID.
        return int(kernel32.GetLastError()) == 5
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def terminate_tree(pid: Any) -> bool:
    """Terminate a process and its children without touching anything else."""
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0 or not pid_alive(value):
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(value), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False)
            return result.returncode == 0 or not pid_alive(value)
        except (OSError, subprocess.TimeoutExpired):
            return False
    try:
        os.killpg(os.getpgid(value), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(value, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            return False
    return True


_read_json = partial(read_json_file, dict_only=True)


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(dict(value), ensure_ascii=False),
                             encoding="utf-8")
        temporary.replace(path)
    except OSError:
        pass


@dataclass(frozen=True)
class WatchdogSpec:
    argv: tuple[str, ...]
    cwd: str
    status_path: Path
    state_path: Path
    log_path: Path
    stop_path: Path
    stale_seconds: float = DEFAULT_STALE_SECONDS
    poll_seconds: float = DEFAULT_POLL_SECONDS
    startup_grace_seconds: float = DEFAULT_STARTUP_GRACE_SECONDS
    max_restarts: int = DEFAULT_MAX_RESTARTS
    restart_backoff_seconds: float = DEFAULT_RESTART_BACKOFF_SECONDS
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "WatchdogSpec":
        argv = value.get("argv")
        if isinstance(argv, str):
            argv = [argv]
        if not isinstance(argv, (list, tuple)) or not argv:
            raise ValueError("watchdog spec requires a non-empty argv list")
        status_value = str(value.get("status_path") or "").strip()
        if not status_value:
            raise ValueError("watchdog spec requires status_path")
        status = Path(status_value).expanduser()
        state = Path(str(value.get("state_path")
                         or status.with_name(DEFAULT_STATE_FILE)))
        log = Path(str(value.get("log_path")
                       or status.with_name("router.log")))
        stop = Path(str(value.get("stop_path")
                        or status.with_name(DEFAULT_STOP_FILE)))
        return cls(
            argv=tuple(str(item) for item in argv),
            cwd=str(value.get("cwd") or os.getcwd()),
            status_path=status, state_path=state, log_path=log,
            stop_path=stop,
            stale_seconds=float(value.get("stale_seconds",
                                           DEFAULT_STALE_SECONDS)),
            poll_seconds=float(value.get("poll_seconds",
                                         DEFAULT_POLL_SECONDS)),
            startup_grace_seconds=float(value.get(
                "startup_grace_seconds", DEFAULT_STARTUP_GRACE_SECONDS)),
            max_restarts=int(value.get("max_restarts", DEFAULT_MAX_RESTARTS)),
            restart_backoff_seconds=float(value.get(
                "restart_backoff_seconds", DEFAULT_RESTART_BACKOFF_SECONDS)),
            max_backoff_seconds=float(value.get(
                "max_backoff_seconds", DEFAULT_MAX_BACKOFF_SECONDS)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "argv": list(self.argv), "cwd": self.cwd,
            "status_path": str(self.status_path),
            "state_path": str(self.state_path),
            "log_path": str(self.log_path), "stop_path": str(self.stop_path),
            "stale_seconds": self.stale_seconds,
            "poll_seconds": self.poll_seconds,
            "startup_grace_seconds": self.startup_grace_seconds,
            "max_restarts": self.max_restarts,
            "restart_backoff_seconds": self.restart_backoff_seconds,
            "max_backoff_seconds": self.max_backoff_seconds,
        }


class RouterWatchdog:
    """Own one router process and recover it after a stale heartbeat."""

    def __init__(self, spec: WatchdogSpec, *, popen_factory=subprocess.Popen,
                 pid_check: Callable[[Any], bool] = pid_alive,
                 terminate: Callable[[Any], bool] = terminate_tree,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Any] = time.sleep,
                 log_stream=None):
        self.spec = spec
        self._popen = popen_factory
        self._pid_alive = pid_check
        self._terminate = terminate
        self._clock = clock
        self._sleep = sleep
        self._log_stream = log_stream
        self._child = None
        self._spawned_at = 0.0
        self._started_at = 0.0
        self._restarts = 0
        self._failed_starts = 0
        self._terminal_status: dict[str, Any] | None = None
        self._dead_workers: dict[str, float] = {}
        self._healthy_since: float | None = None
        self._last_action = "starting"
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def run(self, max_cycles: int | None = None) -> int:
        self._started_at = self._clock()
        self._write_state(healthy=False, action="starting")
        cycles = 0
        while not self._stop:
            if max_cycles is not None and cycles >= int(max_cycles):
                return 0
            cycles += 1
            if self.spec.stop_path.exists():
                self._last_action = "stop_requested"
                self._write_state(healthy=False, action=self._last_action)
                self._shutdown_child()
                return 0
            status = _read_json(self.spec.status_path)
            now = self._clock()
            pid = self._status_pid(status)
            age = self._status_age(status, now)
            fresh = age is not None and age <= self.spec.stale_seconds
            alive = bool(pid and self._pid_alive(pid))
            if status and self._terminal(status):
                self._terminal_status = dict(status)
            elif (self._terminal_status and fresh and alive
                  and pid == self._status_pid(self._terminal_status)):
                # A keep-alive router can clear task_finished when its board
                # changes. Resume supervision only after its own heartbeat is
                # healthy again; missing status must never replay a finished run.
                self._terminal_status = None
            if self._terminal_status:
                self._last_action = "router_finished"
                self._write_state(healthy=False, status=self._terminal_status,
                                  action=self._last_action)
                self._sleep(self.spec.poll_seconds)
                continue
            if fresh and alive:
                # The Router already reaps dead workers and owns their state
                # transitions. The watchdog only records the observation and
                # restarts the Router itself when its heartbeat dies.
                self._failed_starts = 0
                if self._healthy_since is None:
                    self._healthy_since = now
                elif now - self._healthy_since >= 300.0:
                    # A stable run earns a fresh restart budget. Without this,
                    # one slow start would make every later crash wait the
                    # maximum exponential backoff.
                    self._restarts = 0
                self._observe_workers(status)
                self._last_action = "healthy"
                self._write_state(healthy=True, status=status,
                                  action=self._last_action)
                self._sleep(self.spec.poll_seconds)
                continue
            self._healthy_since = None
            if (not status and self._child is None
                    and self._restarts == 0 and self._failed_starts == 0):
                self._spawn()
                continue
            if (self._child is not None
                    and self._child.poll() is None
                    and self._pid_alive(getattr(self._child, "pid", 0))):
                # The status file still names the previous router while the
                # replacement is starting. The normal grace is too short for
                # a platform sync or a slow provisioning request, and killing
                # the live child at that point produces a restart loop.
                child_pid = int(getattr(self._child, "pid", 0) or 0)
                grace = (self.spec.startup_grace_seconds
                         if pid == child_pid
                         else max(self.spec.startup_grace_seconds,
                                  CHILD_START_GRACE_SECONDS))
                if now - self._spawned_at < grace:
                    self._last_action = "startup_grace"
                    self._write_state(healthy=False, status=status,
                                      action=self._last_action)
                    self._sleep(self.spec.poll_seconds)
                    continue
            reason = ("router_status_missing" if not status else
                      "router_process_exited" if not alive else
                      "router_status_stale")
            self._restart(status, now, reason)
        self._shutdown_child()
        return 0

    def _status_pid(self, status: Mapping[str, Any]) -> int:
        try:
            return int(status.get("pid") or 0)
        except (TypeError, ValueError):
            return 0

    def _status_age(self, status: Mapping[str, Any], now: float) -> float | None:
        value = status.get("updated_ts")
        if not isinstance(value, (int, float)):
            return None
        return max(0.0, now - float(value))

    def _terminal(self, status: Mapping[str, Any]) -> bool:
        return bool(status.get("stopped") or status.get("halted")
                    or status.get("task_finished"))

    def _observe_workers(self, status: Mapping[str, Any]) -> None:
        dead: dict[str, float] = {}
        for worker in status.get("workers", []):
            if not isinstance(worker, Mapping):
                continue
            state = str(worker.get("state") or "")
            worker_id = str(worker.get("worker_id") or "")
            pid = worker.get("pid")
            if state not in {"running", "scouting"}:
                continue
            if pid and self._pid_alive(pid):
                continue
            dead[worker_id] = self._dead_workers.get(worker_id, time.time())
        self._dead_workers = dead

    def _restart(self, status: Mapping[str, Any], now: float,
                 reason: str) -> bool:
        pid = self._status_pid(status)
        if pid and self._pid_alive(pid):
            self._log(f"terminating stale router pid={pid} reason={reason}")
            if not self._terminate(pid) and self._pid_alive(pid):
                return self._termination_failed(status)
        if not self._terminate_workers(status):
            return self._termination_failed(status)
        if self._child is not None and self._child.poll() is None:
            self._log(f"terminating child router pid={self._child.pid}")
            if (not self._terminate(self._child.pid)
                    and self._pid_alive(self._child.pid)):
                return self._termination_failed(status)
        delay = self._backoff(now)
        if not self._wait_for_retry(delay):
            return False
        # Stop requests or terminal state may arrive while waiting. Do not
        # replay a finished job or race a different live router.
        current = _read_json(self.spec.status_path)
        if current and self._terminal(current):
            self._terminal_status = dict(current)
            return False
        current_pid = self._status_pid(current)
        age = self._status_age(current, self._clock())
        if (current_pid and current_pid != pid and age is not None
                and age <= self.spec.stale_seconds
                and self._pid_alive(current_pid)):
            return False
        self._last_action = f"restart:{reason}"
        self._write_state(healthy=False, status=status,
                          action=self._last_action)
        return self._spawn()

    def _wait_for_retry(self, delay: float) -> bool:
        deadline = self._clock() + max(0.0, float(delay))
        interval = max(0.1, float(self.spec.poll_seconds))
        while not self._stop and not self.spec.stop_path.exists():
            remaining = deadline - self._clock()
            if remaining <= 0:
                return True
            self._sleep(min(interval, remaining))
        return False

    def _termination_failed(self, status: Mapping[str, Any]) -> bool:
        self._last_action = "termination_failed"
        self._write_state(healthy=False, status=status,
                          action=self._last_action)
        self._wait_for_retry(max(0.1, float(self.spec.poll_seconds)))
        return False

    def _terminate_workers(self, status: Mapping[str, Any]) -> bool:
        for worker in status.get("workers", []):
            if not isinstance(worker, Mapping):
                continue
            pid = worker.get("pid")
            if pid and self._pid_alive(pid):
                self._log("terminating worker "
                          f"{worker.get('worker_id') or '?'} pid={pid}")
                if not self._terminate(pid) and self._pid_alive(pid):
                    return False
        return True

    def _shutdown_child(self) -> None:
        """Stop the owned Router, then reap any Worker it left behind."""
        child = self._child
        if child is None:
            return
        try:
            child_pid = int(child.pid)
        except (AttributeError, TypeError, ValueError):
            return

        before = _read_json(self.spec.status_path)
        if self._child_alive(child):
            self._log(f"requesting router shutdown pid={child_pid}")
            try:
                child.terminate()
            except (AttributeError, OSError, ProcessLookupError):
                pass

            deadline = self._clock() + SHUTDOWN_GRACE_SECONDS
            while self._child_alive(child):
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                self._sleep(min(0.1, remaining))

        if self._child_alive(child):
            self._log(f"forcing router shutdown pid={child_pid}")
            self._terminate(child_pid)

        try:
            child.wait(timeout=1.0)
        except (AttributeError, OSError, subprocess.TimeoutExpired):
            pass

        after = _read_json(self.spec.status_path)
        worker_pids: set[int] = set()
        for status in (before, after):
            if self._status_pid(status) != child_pid:
                continue
            for worker in status.get("workers", []):
                if not isinstance(worker, Mapping):
                    continue
                if str(worker.get("state") or "") not in {
                        "running", "scouting", "starting"}:
                    continue
                try:
                    worker_pid = int(worker.get("pid") or 0)
                except (TypeError, ValueError):
                    continue
                if worker_pid > 0:
                    worker_pids.add(worker_pid)
        if worker_pids:
            self._terminate_workers({
                "workers": [{"worker_id": "shutdown", "pid": pid}
                            for pid in sorted(worker_pids)]})

    def _child_alive(self, child: Any) -> bool:
        try:
            if child.poll() is not None:
                return False
            return bool(self._pid_alive(child.pid))
        except (AttributeError, OSError, TypeError, ValueError):
            return False

    def _backoff(self, now: float) -> float:
        attempts = self._restarts + self._failed_starts
        if not attempts:
            return 0.0
        # Limit the exponent even if the watchdog runs for a long time.
        exponent = min(max(0, attempts - 1), 16)
        base = float(self.spec.restart_backoff_seconds)
        if self._failed_starts and base <= 0:
            base = max(0.1, float(self.spec.poll_seconds))
        delay = min(float(self.spec.max_backoff_seconds), base * (2 ** exponent))
        return max(0.0, delay)

    def _spawn(self) -> bool:
        try:
            self.spec.log_path.parent.mkdir(parents=True, exist_ok=True)
            stream = self.spec.log_path.open("ab")
        except OSError as exc:
            self._failed_starts += 1
            self._last_action = "router_start_failed"
            self._log(f"cannot open router log: {exc}")
            self._write_state(healthy=False, action=self._last_action)
            return False
        options: dict[str, Any] = {
            "cwd": self.spec.cwd, "env": dict(os.environ),
            "stdin": subprocess.DEVNULL, "stdout": stream,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            options["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0)
        else:
            options["start_new_session"] = True
        try:
            self._child = self._popen(list(self.spec.argv), **options)
        except (OSError, ValueError) as exc:
            self._failed_starts += 1
            self._last_action = "router_start_failed"
            self._log(f"cannot start router: {exc}")
            stream.close()
            self._write_state(healthy=False, action=self._last_action)
            return False
        stream.close()
        self._restarts += 1
        self._spawned_at = self._clock()
        self._log(f"started router pid={self._child.pid} "
                  f"attempt={self._restarts}")
        self._write_state(healthy=False, action=self._last_action)
        return True

    def _write_state(self, *, healthy: bool,
                     status: Mapping[str, Any] | None = None,
                     action: str = "") -> None:
        source = status or {}
        _write_json(self.spec.state_path, {
            "schema": 1,
            "pid": os.getpid(),
            "updated_ts": time.time(),
            "router_pid": source.get("pid"),
            "router_tick": source.get("tick"),
            "router_updated_ts": source.get("updated_ts"),
            "healthy": bool(healthy),
            "restarts": self._restarts,
            "failed_starts": self._failed_starts,
            "last_action": action or self._last_action,
            "workers": len(source.get("workers", []) or []),
            "dead_workers": sorted(self._dead_workers),
            "phase": source.get("phase", ""),
        })

    def _log(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} watchdog {message}"
        stream = self._log_stream or sys.stdout
        try:
            print(line, file=stream, flush=True)
        except (OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    """Load a watchdog spec and supervise its router process."""
    parser = argparse.ArgumentParser(
        description="Supervise a CTF router process.")
    parser.add_argument(
        "--spec", required=True,
        help="path to the JSON watchdog spec written by the launcher")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)

    try:
        with Path(args.spec).expanduser().open("r", encoding="utf-8") as stream:
            value = json.load(stream)
    except OSError:
        print("cannot read watchdog spec file", file=sys.stderr)
        return 2
    except (UnicodeError, json.JSONDecodeError):
        print("watchdog spec must contain valid UTF-8 JSON", file=sys.stderr)
        return 2

    if not isinstance(value, Mapping):
        print("watchdog spec JSON must be an object", file=sys.stderr)
        return 2
    try:
        spec = WatchdogSpec.from_mapping(value)
    except (TypeError, ValueError, OverflowError):
        print("watchdog spec has invalid fields", file=sys.stderr)
        return 2
    return int(RouterWatchdog(spec).run())


if __name__ == "__main__":
    raise SystemExit(main())
