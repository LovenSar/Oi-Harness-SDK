"""Small, dependency-free tool executor for the web console.

Only tools declared in ``oi_core.tools.TOOL_SPECS`` are accepted. Writes are
confined to the workspace; bash runs with the workspace as its cwd.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from oi_core.contracts import ToolCall, ToolResult
from oi_core.tools import TOOL_SPECS

try:
    from oi_core.process_lifetime import WINDOWS_SHELL_GATE, WindowsProcessJob
except ImportError:
    WINDOWS_SHELL_GATE = None
    WindowsProcessJob = None

# Long docker pulls/builds/saves on a loaded host regularly exceed 120s; a
# timed-out call costs a failure and a retry, so default to 300s (max 600).
DEFAULT_TIMEOUT = 300
OUTPUT_LIMIT = 120_000
OUTPUT_TAIL = 30_000
_SENSITIVE_ENV_PREFIXES = (
    "LLM_", "OI_WEB_", "BENCHMARK_", "CTFY_", "CORTEX_",
    "CTF_PLATFORM_", "PLATFORM_",
)
_SENSITIVE_ENV_PARTS = (
    "API_KEY", "PRIVATE_KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD",
    "CREDENTIAL",
)


def _child_environment() -> dict[str, str]:
    """Pass ordinary shell settings while excluding model and platform secrets."""
    clean: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper.startswith(_SENSITIVE_ENV_PREFIXES):
            continue
        if any(part in upper for part in _SENSITIVE_ENV_PARTS):
            continue
        if upper == "KEY" or upper.endswith("_KEY") or "_KEY_" in upper:
            continue
        clean[key] = value
    return clean


@lru_cache(maxsize=1)
def _bash_executable() -> str | None:
    """Locate a real bash, so Windows does not silently fall back to cmd.exe.

    ``shell=True`` runs ``COMSPEC`` (cmd.exe) on Windows, where single quotes
    and ``$VAR`` are literal text.  Models write POSIX commands for a tool
    named bash, so every quoted URL or variable expanded the wrong way.
    """
    found = shutil.which("bash")
    if found:
        return found
    if os.name != "nt":
        return None
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if not root:
            continue
        for relative in ("Git/bin/bash.exe", "Git/usr/bin/bash.exe"):
            candidate = Path(root) / relative
            if candidate.is_file():
                return str(candidate)
    return None


def _decode(data: bytes) -> str:
    """Windows tools mix UTF-8 and GBK; try both before replacing."""
    if not data:
        return ""
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _kill_process_tree(process: subprocess.Popen, process_job: Any | None = None) -> bool:
    """Kill the command tree and report whether OS containment was confirmed empty."""
    if os.name == "nt":
        if process_job is None:
            raise RuntimeError("Windows process cleanup job is unavailable")
        return bool(process_job.close())
    if process.poll() is not None:
        return True
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        pass
    try:
        process.kill()
    except OSError:
        pass
    return True


def _write_command_script(command: str) -> Path:
    """Write the shell command to a private script file and return its path.

    Putting the command text in argv (``bash -lc <command>``) makes the shell
    process cmdline match the very pattern of commands such as ``pkill -f``;
    those commands then kill their own shell and fail with SIGTERM.  Running a
    script file keeps the command text out of process cmdlines while preserving
    bash semantics and cwd/env behaviour.
    """
    fd, raw_path = tempfile.mkstemp(prefix="oi_cmd_", suffix=".sh")
    path = Path(raw_path)
    try:
        try:
            os.fchmod(fd, 0o600)
        except (AttributeError, OSError):
            pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(command)
            if not command.endswith("\n"):
                handle.write("\n")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            path.unlink()
        except OSError:
            pass
        raise
    return path


def _remove_command_script(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except OSError:
        pass


def _run_process(command: str, cwd: Path, timeout: int, bash: str | None,
                 cancel: Any | None = None
                 ) -> tuple[bytes, bytes, int | None, bool, bool]:
    """Run a command, polling for cancel/timeout; return (out, err, code, timed_out, cancelled)."""
    script = _write_command_script(command)
    try:
        if os.name == "nt":
            if not bash:
                raise RuntimeError("bash is unavailable; Windows command was not started")
            if WINDOWS_SHELL_GATE is None or WindowsProcessJob is None or not sys.executable:
                raise RuntimeError("Windows process isolation is unavailable; command was not started")
            script_arg = str(script).replace("\\", "/").replace('"', '\\"')
            argv, shell = [sys.executable, "-c", WINDOWS_SHELL_GATE, bash,
                           f'. "{script_arg}"'], False
        elif bash:
            argv, shell = [bash, "-l", str(script)], False
        else:
            argv, shell = ["/bin/sh", str(script)], False
        return _run_process_argv(argv, shell, cwd, timeout, cancel)
    finally:
        _remove_command_script(script)


def _run_process_argv(argv: list[str], shell: bool, cwd: Path, timeout: int,
                      cancel: Any | None = None
                      ) -> tuple[bytes, bytes, int | None, bool, bool]:
    # File-backed streams: a surviving grandchild may keep inherited pipe
    # handles open, which makes communicate() block long after the tree is dead.
    with tempfile.TemporaryFile() as stdout_file, tempfile.TemporaryFile() as stderr_file:
        options: dict[str, Any] = {
            "cwd": str(cwd), "stdout": stdout_file, "stderr": stderr_file,
            "shell": shell, "env": _child_environment(),
        }
        if os.name == "nt":
            options["stdin"] = subprocess.PIPE
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            options["start_new_session"] = True
        process = subprocess.Popen(argv, **options)
        process_job = None
        timed_out = cancelled = False
        try:
            if os.name == "nt":
                try:
                    process_job = WindowsProcessJob.attach(process.pid)
                except Exception as exc:
                    raise RuntimeError("unable to attach Windows process cleanup job; command was not started") from exc
                if process_job is None:
                    raise RuntimeError("unable to attach Windows process cleanup job; command was not started")
                if process.stdin is None:
                    raise RuntimeError("Windows shell gate has no input pipe; command was not started")
                process.stdin.write(b"\n")
                process.stdin.close()

            deadline = time.monotonic() + timeout
            while True:
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    if not _kill_process_tree(process, process_job):
                        raise RuntimeError("Windows process tree cleanup was not confirmed")
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    if not _kill_process_tree(process, process_job):
                        raise RuntimeError("Windows process tree cleanup was not confirmed")
                    break
                try:
                    process.wait(timeout=max(0.01, min(0.1, remaining)))
                    break
                except subprocess.TimeoutExpired:
                    continue
            if timed_out or cancelled:
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if os.name == "nt":
                if process.stdin is not None and not process.stdin.closed:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass
                job_reaped = True
                if process_job is not None:
                    job_reaped = bool(process_job.close())
                if process.poll() is None:
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        try:
                            process.kill()
                        except OSError:
                            pass
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired as exc:
                            raise RuntimeError("unable to stop the Windows shell gate process") from exc
                if not job_reaped:
                    raise RuntimeError(
                        "Windows process job closed but its process tree was not confirmed empty")
            elif process.poll() is None:
                _kill_process_tree(process)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

        stdout_file.seek(0)
        stderr_file.seek(0)
        return (stdout_file.read(), stderr_file.read(), process.returncode,
                timed_out, cancelled)


def _fail(call: ToolCall, error: str, status: str = "failed") -> ToolResult:
    return ToolResult(call_id=call.id, name=call.name, output="",
                      status=status, error=error)


def _clip(text: str, limit: int = OUTPUT_LIMIT, tail: int = OUTPUT_TAIL) -> str:
    """Keep the start and the end of long output so build errors stay visible.

    The web executor no longer calls this on tool output: pre-truncating here
    discarded the middle before the kernel could spill it, so the artifact was
    already incomplete.  Truncation and spill now belong solely to the kernel's
    ``_bound_tool_output``; this helper stays only for existing imports.
    """
    text = str(text or "")
    if len(text) <= limit:
        return text
    tail = max(0, min(tail, limit // 2))
    head = max(0, limit - tail)
    omitted = len(text) - head - tail
    marker = f"\n…[truncated {omitted} chars in the middle]…\n"
    if tail == 0:
        return text[:head] + marker.rstrip("\n")
    return text[:head] + marker + text[-tail:]


# A foreground `sleep N` in bash blocks the whole turn and wastes wall clock;
# long waits should go through the job tool or a short retry loop.  Commands at
# or above this threshold are rejected before execution (0 disables the guard).
FOREGROUND_SLEEP_GUARD_SECONDS = 20.0
FOREGROUND_SLEEP_GUARD_ENV = "OI_BASH_SLEEP_GUARD_SECONDS"
_SLEEP_TOKEN_RE = re.compile(r"^(\d+(?:\.\d+)?)([smhd]?)$")
_SHELL_VAR_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_KEYWORDS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "!"})
_SHELL_SIMPLE_WRAPPERS = frozenset({"nohup", "command", "exec", "time"})
_SHELL_WRAPPER_OPTION_ARGS = {
    "env": frozenset({"-u", "--unset"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
}


def _budget_note() -> str:
    """Append a wall-clock hint when the host exposes a run deadline.

    Budget-aware runs set ``OI_RUN_DEADLINE_EPOCH`` to the epoch second at
    which the whole run will be stopped.  A one-line footer on bash output
    keeps the model aware of elapsed time without an extra tool call.
    """
    raw = os.environ.get("OI_RUN_DEADLINE_EPOCH", "").strip()
    if not raw:
        return ""
    try:
        deadline = float(raw)
    except (TypeError, ValueError):
        return ""
    left = int(max(0.0, deadline - time.time()))
    stamp = time.strftime("%H:%M:%S", time.localtime())
    return f"[clock {stamp}, {left}s left]"


def _foreground_sleep_limit() -> float:
    raw = os.environ.get(FOREGROUND_SLEEP_GUARD_ENV, "").strip()
    if not raw:
        return FOREGROUND_SLEEP_GUARD_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return FOREGROUND_SLEEP_GUARD_SECONDS
    return max(0.0, value)


def _strip_heredoc_bodies(command: str) -> str:
    """Drop here-document bodies so sample text is not mistaken for shell code."""
    lines = command.splitlines()
    kept: list[str] = []
    i = 0
    heredoc_re = re.compile(
        r"<<-?\s*(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z_][A-Za-z0-9_]*))")
    while i < len(lines):
        line = lines[i]
        kept.append(line)
        match = heredoc_re.search(line)
        if match:
            delimiter = next(group for group in match.groups() if group)
            i += 1
            while i < len(lines):
                if lines[i].strip() == delimiter:
                    i += 1
                    break
                i += 1
            continue
        i += 1
    return "\n".join(kept)


def _strip_shell_quotes_and_comments(command: str) -> str:
    """Remove quoted text and comments, keeping executable shell syntax."""
    out: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(command):
        char = command[i]
        if quote is not None:
            if char == "\\" and quote == '"':
                i += 2
                continue
            if char == quote:
                quote = None
                out.append(" ")
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            out.append(" ")
            i += 1
            continue
        if char == "\\":
            out.append(" ")
            i += 2
            continue
        if char == "#" and (i == 0 or command[i - 1].isspace()
                            or command[i - 1] in ";|&()"):
            while i < len(command) and command[i] != "\n":
                i += 1
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _parse_sleep_duration(token: str) -> float:
    token = token.strip().lower()
    if token in {"inf", "infinity"}:
        return float("inf")
    match = _SLEEP_TOKEN_RE.match(token)
    if not match:
        return 0.0
    scale = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    return float(match.group(1)) * scale[match.group(2)]


def _sleep_command_seconds(tokens: list[str]) -> float:
    """Return total sleep seconds when tokens invoke ``sleep``, else 0."""
    total = 0.0
    for token in tokens[1:]:
        if token.startswith("-"):
            continue
        total += _parse_sleep_duration(token)
    return total


def _foreground_sleep_seconds(command: str) -> float:
    """Largest foreground ``sleep`` duration in a shell command, ignoring data."""
    skeleton = _strip_shell_quotes_and_comments(_strip_heredoc_bodies(command))
    longest = 0.0
    for segment in re.split(r"[;&|\n(){}]+", skeleton):
        tokens = segment.split()
        while tokens:
            head = tokens[0]
            base = os.path.basename(head)
            if head in _SHELL_KEYWORDS or _SHELL_VAR_ASSIGN_RE.match(head):
                tokens = tokens[1:]
                continue
            if base in _SHELL_SIMPLE_WRAPPERS:
                tokens = tokens[1:]
                continue
            if base in _SHELL_WRAPPER_OPTION_ARGS:
                tokens = tokens[1:]
                option_args = _SHELL_WRAPPER_OPTION_ARGS[base]
                while tokens and tokens[0].startswith("-"):
                    option = tokens.pop(0)
                    if option in option_args and tokens:
                        tokens.pop(0)
                if base == "timeout" and tokens:
                    tokens = tokens[1:]  # skip the timeout duration
                continue
            break
        if not tokens or os.path.basename(tokens[0]) != "sleep":
            continue
        longest = max(longest, _sleep_command_seconds(tokens))
    return longest


def _sleep_guard_message(seconds: float, limit: float) -> str:
    amount = "infinite" if seconds == float("inf") else f"{seconds:g}s"
    return (
        f"[BLOCKED] foreground bash sleep {amount} reached the {limit:g}s guard; "
        "the command was not executed. Do not burn wall clock with a foreground "
        "sleep or `cmd & sleep ...` polling. Start long work with "
        "job action=start command=\"...\", wait with "
        "job action=status job_id=... wait_seconds=120, or use a short retry "
        f"loop whose individual sleep stays below {limit:g}s and checks a real "
        "success condition."
    )


class WebToolExecutor:
    """Dispatch bash/read_file/write_file/list_dir inside one workspace."""

    def __init__(self, workspace: Path, *, allow_write: bool = True) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.allow_write = allow_write
        # 评测脚本会把 TMPDIR 设为本题专属临时目录，系统提示允许文件工具读写
        # 该目录；只接受真实存在的非祖先目录，避免系统级 TMPDIR=/tmp 时把
        # 工作区父目录整体放进来。
        self._allowed_roots = [self.workspace]
        raw_tmp = os.environ.get("TMPDIR", "").strip()
        if raw_tmp:
            try:
                tmp_root = Path(raw_tmp).resolve()
            except OSError:
                tmp_root = None
            if (tmp_root is not None and tmp_root.is_dir()
                    and tmp_root != self.workspace
                    and tmp_root not in self.workspace.parents):
                self._allowed_roots.append(tmp_root)
        # Set by ChatSession once its bridge exists; None disables the tool.
        self.subagent_bridge = None
        # Lazy import: jobs.py reuses this module's process helpers.
        from .jobs import ShellJobManager
        self.jobs = ShellJobManager(self.workspace)

    def _resolve(self, value: Any) -> Path:
        candidate = Path(str(value))
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        resolved = candidate.resolve()
        if not any(resolved == root or root in resolved.parents
                   for root in self._allowed_roots):
            raise ValueError(f"path escapes workspace: {value}")
        return resolved

    def execute(self, call: ToolCall) -> ToolResult:
        handler = {
            "bash": self._bash,
            "job": self._job,
            "read_file": self._read_file,
            "write_file": self._write_file,
            "list_dir": self._list_dir,
            "subagent": self._subagent,
            "subagent_start": self._subagent_start,
            "subagent_result": self._subagent_result,
            "subagent_cancel": self._subagent_cancel,
        }.get(call.name)
        if handler is None:
            return _fail(call, f"unknown tool: {call.name}", "rejected")
        try:
            return handler(call, call.arguments)
        except Exception as exc:  # the kernel records the message as the result
            return _fail(call, f"{type(exc).__name__}: {exc}")

    def execute_with_cancel(self, call: ToolCall, cancel: Any) -> ToolResult:
        """Kernel entry point that lets a running bash command be interrupted."""
        if call.name == "bash":
            try:
                return self._bash(call, call.arguments, cancel=cancel)
            except Exception as exc:
                return _fail(call, f"{type(exc).__name__}: {exc}")
        if call.name == "job":
            try:
                return self.jobs.handle(call, call.arguments, cancel=cancel)
            except Exception as exc:
                return _fail(call, f"{type(exc).__name__}: {exc}")
        return self.execute(call)

    def _job(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        return self.jobs.handle(call, args)

    def _bash(self, call: ToolCall, args: Mapping[str, Any],
              cancel: Any | None = None) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return _fail(call, "command is required")
        timeout = int(args.get("timeout") or DEFAULT_TIMEOUT)
        min_timeout = 1
        raw_min = os.environ.get("OI_BASH_MIN_TIMEOUT", "").strip()
        if raw_min:
            try:
                min_timeout = max(1, min(int(raw_min), 600))
            except ValueError:
                min_timeout = 1
        timeout = max(min_timeout, min(timeout, 600))
        sleep_limit = _foreground_sleep_limit()
        if sleep_limit > 0:
            sleep_seconds = _foreground_sleep_seconds(command)
            if sleep_seconds >= sleep_limit:
                message = _sleep_guard_message(sleep_seconds, sleep_limit)
                budget = _budget_note()
                output = f"{budget}\n{message}" if budget else message
                return ToolResult(
                    call_id=call.id, name=call.name, output=output,
                    status="rejected",
                    error="foreground sleep blocked; use job or a short retry loop",
                    exit_code=2)
        stdout, stderr_bytes, code, timed_out, cancelled = _run_process(
            command, self.workspace, timeout, _bash_executable(), cancel)
        body = _decode(stdout or b"")
        stderr = _decode(stderr_bytes or b"")
        if stderr:
            body += ("\n[stderr]\n" if body else "[stderr]\n") + stderr
        budget = _budget_note()
        if budget:
            # Put the clock first: the kernel's spill preview keeps only the
            # head plus the status marker, so a tail-only note disappears on
            # long build logs exactly when budget awareness matters most.
            body = f"{budget}\n{body}" if body else budget
        if cancelled:
            return ToolResult(call_id=call.id, name=call.name,
                              output=body + "\n[CANCELLED]" if body else "[CANCELLED]",
                              status="cancelled", error="cancelled by user")
        if timed_out:
            marker = f"[TIMEOUT {timeout}s]"
            return ToolResult(call_id=call.id, name=call.name,
                              output=body + "\n" + marker if body else marker,
                              status="failed", error=f"timeout after {timeout}s")
        if code != 0:
            marker = f"[exit {code}]" if type(code) is int else "[exit -1]"
            return ToolResult(call_id=call.id, name=call.name,
                              output=body + "\n" + marker if body else marker,
                              status="failed", error=f"exit {code}", exit_code=code)
        return ToolResult(call_id=call.id, name=call.name, output=body,
                          status="completed", error="", exit_code=code)

    def _read_file(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        path = self._resolve(args.get("path"))
        if not path.is_file():
            return _fail(call, f"not a file: {args.get('path')}")
        max_chars = int(args.get("max_chars") or 20_000)
        limit = min(max(1, min(max_chars, 100_000)),
                    TOOL_SPECS["read_file"].max_output_chars)
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > limit:
            footer = (f"\n[output truncated: file has {len(text)} chars, read_file "
                      f"shows at most {limit} from the start and cannot page forward. "
                      "Use bash head/tail/sed for later sections.]")
            if len(footer) < limit:
                text = text[:limit - len(footer)] + footer
            else:
                text = text[:limit]
        return ToolResult(call_id=call.id, name=call.name, output=text)

    def _write_file(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        if not self.allow_write:
            return _fail(call, "writes are disabled", "rejected")
        path = self._resolve(args.get("path"))
        content = args.get("content")
        if not isinstance(content, str):
            return _fail(call, "content must be a string")
        expected = args.get("expected_sha256")
        if expected:
            import hashlib
            if str(expected) == "missing":
                if path.exists():
                    return _fail(call, "expected_sha256 does not match", "rejected")
            else:
                current = (hashlib.sha256(path.read_bytes()).hexdigest()
                           if path.is_file() else "")
                if current != str(expected):
                    return _fail(call, "expected_sha256 does not match", "rejected")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return ToolResult(call_id=call.id, name=call.name,
                          output=f"wrote {len(content)} chars to {path}")

    @staticmethod
    def _subagent_request(args: Mapping[str, Any]):
        from oi_core.tasks.subagent import SubagentRequest

        return SubagentRequest(
            task=str(args.get("task") or ""),
            label=str(args.get("label") or ""),
            max_turns=int(args.get("max_turns") or 0),
            max_request_attempts=(int(args["max_request_attempts"])
                                  if args.get("max_request_attempts") else None),
            max_model_tokens=(int(args["max_model_tokens"])
                              if args.get("max_model_tokens") else None))

    def _subagent(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        bridge = self.subagent_bridge
        if bridge is None:
            return _fail(call, "subagent dispatch is not available in this session",
                         "rejected")
        request = self._subagent_request(args)
        start = getattr(bridge, "start", None)
        if callable(start):
            # Non-blocking submit: ``WebSubagentBridge.start`` wraps
            # ``SubagentDispatcher.dispatch_async`` and registers the future,
            # so the parent turn keeps running and the receipt is fetched later
            # from that future via subagent_result(child_id).
            future = start(request)
            return ToolResult(
                call_id=call.id, name=call.name,
                output=json.dumps({"child_id": future.child_id,
                                   "status": "running"},
                                  ensure_ascii=False))
        # Legacy compatibility: a bridge that only offers the synchronous
        # dispatch keeps the old submit-and-wait behaviour.
        from .subagents import subagent_receipt_text
        receipt = bridge.dispatch(request)
        return ToolResult(call_id=call.id, name=call.name,
                          output=subagent_receipt_text(receipt))

    def _subagent_start(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        bridge = self.subagent_bridge
        if bridge is None:
            return _fail(call, "subagent dispatch is not available in this session",
                         "rejected")
        future = bridge.start(self._subagent_request(args))
        return ToolResult(
            call_id=call.id, name=call.name,
            output=json.dumps({"child_id": future.child_id,
                               "status": "running"}))

    def _subagent_result(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        bridge = self.subagent_bridge
        if bridge is None:
            return _fail(call, "subagent dispatch is not available in this session",
                         "rejected")
        child_id = str(args.get("child_id") or "").strip()
        status, receipt, error = bridge.result(child_id)
        if status == "unknown":
            return _fail(call, f"unknown child id: {child_id}", "rejected")
        if status == "running":
            output = {"child_id": child_id, "status": status}
        elif receipt is not None:
            from .subagents import subagent_receipt_text
            return ToolResult(call_id=call.id, name=call.name,
                              output=subagent_receipt_text(receipt))
        else:
            output = {"child_id": child_id, "status": status, "error": error}
        return ToolResult(call_id=call.id, name=call.name,
                          output=json.dumps(output, ensure_ascii=False))

    def _subagent_cancel(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        bridge = self.subagent_bridge
        if bridge is None:
            return _fail(call, "subagent dispatch is not available in this session",
                         "rejected")
        child_id = str(args.get("child_id") or "").strip()
        cancelled = bridge.cancel(child_id)
        return ToolResult(
            call_id=call.id, name=call.name,
            output=json.dumps({
                "child_id": child_id,
                "status": "cancelling" if cancelled else "not_running",
            }))

    def _list_dir(self, call: ToolCall, args: Mapping[str, Any]) -> ToolResult:
        path = self._resolve(args.get("path") or ".")
        if not path.is_dir():
            return _fail(call, f"not a directory: {args.get('path')}")
        entries = sorted(path.iterdir(), key=lambda item: (item.is_file(), item.name))
        lines = [("d " if item.is_dir() else "f ") + item.name for item in entries[:500]]
        return ToolResult(call_id=call.id, name=call.name, output="\n".join(lines))
