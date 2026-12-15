"""Shell 工具：bash / bash_batch 及命令守卫、归一化与输出解码。

实现从 ``champion_agent.py`` 迁入；模块级全局（工作目录、worker 模式、日志、
脱敏、命令历史）全部改为显式入参或由 ``CTFToolContext`` 提供。本模块不
import ``champion_agent``。

工具入口统一签名::

    def run(ctx, call: Mapping[str, Any], *, cancel_event=None, deadline=None) -> str

内部实现保留原有参数语义（command/timeout/cancel_event/work_dir/tool_history
等），便于 champion 薄包装与既有测试继续按旧签名调用。
"""
from __future__ import annotations

import codecs
import json
import locale
import os
import re
import shlex
import shutil
import signal as signals
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping

from adapters.ctf.ctf_tools import _support
from oi_core.deadlines import cap_timeout_for_deadline as _cap_timeout_for_deadline

try:
    from oi_core.process_lifetime import WINDOWS_SHELL_GATE, WindowsProcessJob
except ImportError:  # pragma: no cover - 精简安装环境
    WINDOWS_SHELL_GATE = WindowsProcessJob = None


SEARCH_TIMEOUT_SECONDS = 60
_TOOL_HISTORY_LOCK = threading.Lock()
_HARNESS_INFRA_PORTS = frozenset({"8765", "8766", "8767", "8780", "3425", "18080"})
_LOCAL_INFRA_MARKERS = (
    "ctf_router.sqlite3",
    "router_status.json",
    "console_runtime.sqlite3",
    "knowledge_base",
    "0xccagent_ctfcase",
    "_temp/live",
    "_temp/runs",
    "/api/router/",
)


def _identity(value: Any) -> Any:
    return value


def _noop_log(_msg: str) -> None:
    return None


# ── 命令守卫与边界（worker 模式下的护栏，不是 OS 沙箱）─────────────────────

_DESTRUCTIVE_SHELL_PATTERNS = (
    (re.compile(
        r"\brm\s+(?:-[a-z]*[rf][a-z]*\s+)+(?:--[a-z-]+\s+)*"
        r"(?:/|/\*|~|\$home|\.)(?=\s|$|[;&|])", re.IGNORECASE),
     "recursive delete of the workspace or host root"),
    (re.compile(r"\bfind\s+/\s+[^\n]*\s-delete\b", re.IGNORECASE),
     "recursive delete from the host root"),
    (re.compile(r"\bmkfs(?:\.\w+)?\b", re.IGNORECASE), "filesystem format"),
    (re.compile(r"\bdd\b[^\n]*\bof=/dev/", re.IGNORECASE),
     "raw write to a block device"),
    (re.compile(r"\b(?:shutdown|reboot|poweroff|halt)\b", re.IGNORECASE),
     "host shutdown"),
    (re.compile(r"\binit\s+0\b", re.IGNORECASE), "host shutdown"),
    (re.compile(r"\bkill\s+-9\s+1\b", re.IGNORECASE), "kill init"),
    (re.compile(r":\s*\(\s*\)\s*\{[^\n]*:\s*\|\s*:", re.IGNORECASE),
     "fork bomb"),
)
_HOST_ROOT_FIND_RE = re.compile(
    r"(?:^|[;&|]\s*)\s*(?:[^\s;&|]*/)?find\s+(?:(?:-[HLP]|--)\s+)*([\"']?)"
    r"(?:/|/[a-z]/?|/mnt/[a-z]/?|[a-z]:[\\/])\1(?=\s|[;&|]|$)",
    re.IGNORECASE)
_SERVICE_CONTROL_RE = re.compile(
    r"\b(?:systemctl|service)\s+(?:stop|restart|disable|mask)\b"
    r"|\b(?:apachectl|nginx)\s+(?:stop|restart|-s\s+stop)\b"
    r"|\bcatalina\.sh\s+stop\b",
    re.IGNORECASE)
_UNBOUNDED_LOOP_PATTERNS = (
    (re.compile(r"\bseq\s+1\s+(\d{1,})", re.IGNORECASE), 5000),
    (re.compile(r"\{\s*1\.\.(\d{1,})\s*\}"), 5000),
    (re.compile(r"\brange\(\s*\d+\s*,\s*(\d{1,})", re.IGNORECASE), 5000),
    (re.compile(r"\brange\(\s*(\d{1,})\s*\)", re.IGNORECASE), 5000),
    (re.compile(r"for\s*\(\s*\([^;]*;\s*[^;]*<\s*(\d{1,})\s*;",
                re.IGNORECASE), 5000),
)


def worker_command_boundary(command: str, work_root: Path, *,
                            is_worker: bool = False) -> str:
    """Reject the obvious shell escapes from a router worker workspace.

    This is a guardrail, not an OS sandbox: a determined command can still
    read host paths. It blocks the behavior seen in the SAMPLE-005 trace,
    where ``cd ..`` and ``cd ../../`` walked into the repository and read
    runtime/platform code instead of solving the challenge.

    URL paths and query values are web payloads, not local filesystem
    accesses. Strip them before looking for ``../..`` so a traversal test such
    as ``?lang=../../etc/passwd`` reaches the target instead of being rejected
    by the host-side guard.
    """
    if not is_worker:
        return ""
    root = Path(work_root).resolve()
    scrubbed = re.sub(r"https?://[^\s\"'`]+", " ", command)
    scrubbed = re.sub(r"(?:[?&][^\s=&]+)=[^\s&\"'`]*", " ", scrubbed)
    scrubbed = re.sub(
        r"\b[A-Za-z_][\w.-]*=(?:[^\s&\"'`]*\.\./)+[^\s&\"'`]*",
        " ", scrubbed)
    if re.search(r"(?:^|[\\/\s])\.\.([\\/])\.\.([\\/]|$)", scrubbed):
        return ("Error: [not started] shell is restricted to the challenge "
                "workspace; parent-of-parent paths are blocked.")
    if re.search(r"(?:^|[\s\"'`])\.\./", scrubbed):
        return ("Error: [not started] shell is restricted to the challenge "
                "workspace; parent paths are blocked.")
    normalized = command.replace("\\", "/").lower()
    own = normalized.replace(str(root).replace("\\", "/").lower(),
                             "<workspace>")
    for marker in _LOCAL_INFRA_MARKERS:
        if marker in own:
            return ("Error: [not started] shell is restricted to the challenge "
                    f"workspace; local infrastructure reference {marker!r} is blocked.")
    ports_set = set(_HARNESS_INFRA_PORTS)
    bare_schemes: set[str] = set()
    web_port = (os.environ.get("OI_WEB_PORT") or "").strip()
    if web_port.isdigit() and 1 <= int(web_port) <= 65535:
        ports_set.add(str(int(web_port)))
    for env_key in ("CORTEX_AGENT_URL", "CTFY_ROUTER_URL"):
        raw = (os.environ.get(env_key) or "").strip()
        if not raw:
            continue
        candidate = raw if "://" in raw else f"http://{raw}"
        try:
            parsed_url = urllib.parse.urlparse(candidate)
            parsed_port = parsed_url.port
            parsed_scheme = (parsed_url.scheme or "").lower()
        except ValueError:
            parsed_port = None
            parsed_scheme = ""
        if parsed_port is not None and 1 <= parsed_port <= 65535:
            ports_set.add(str(parsed_port))
        elif parsed_scheme == "http":
            ports_set.add("80")
            bare_schemes.add("http")
        elif parsed_scheme == "https":
            ports_set.add("443")
            bare_schemes.add("https")
    if bare_schemes:
        scheme_group = "|".join(sorted(bare_schemes))
        bare_match = re.search(
            rf"(?<![.\w])(?:{scheme_group})://(?:127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0)(?=[/?#\s\"']|$)",
            own,
        )
        if bare_match:
            ref = bare_match.group(0)
            return ("Error: [not started] shell is restricted to the challenge "
                    f"workspace; local infrastructure reference {ref!r} is blocked.")
    ports = sorted(ports_set)
    if ports:
        port_group = "|".join(re.escape(port) for port in ports)
        loopback_match = re.search(
            rf"(?<![.\w])(?:127\.0\.0\.1|localhost|\[::1\]|0\.0\.0\.0)"
            rf"(?:[:\s]|['\"],\s*)(?:{port_group})(?!\d)",
            own,
        )
        if loopback_match:
            ref = loopback_match.group(0)
            return ("Error: [not started] shell is restricted to the challenge "
                    f"workspace; local infrastructure reference {ref!r} is blocked.")
    pattern = re.compile(
        r"(?:^|[;&|]\s*)cd\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s;&|]+))")
    for match in pattern.finditer(command):
        target = next((part for part in match.groups() if part), "")
        if not target or target in {"-", "~", "$HOME"}:
            continue
        candidate = Path(target).expanduser()
        resolved = (candidate if candidate.is_absolute()
                    else root / candidate).resolve()
        try:
            inside = resolved.is_relative_to(root)
        except AttributeError:  # pragma: no cover - Python < 3.9
            inside = str(resolved).lower().startswith(str(root).lower())
        if not inside:
            return ("Error: [not started] shell is restricted to the challenge "
                    f"workspace ({root}); {target!r} is outside.")
    return ""


def worker_command_guard(command: str, work_root: Path, *,
                         is_worker: bool = False) -> str:
    """Block destructive and unbounded commands before they reach the target.

    The BCTF traces contain two expensive failures: a worker changed the
    Tomcat docBase and reloaded the instance, and another enumerated 8,976
    paths plus 30,000 injection variants in one run. Both consume a slot far
    longer than their information gain. This guard is intentionally narrow:
    ordinary delete/cleanup commands inside the workspace still run.
    """
    if not is_worker:
        return ""
    text = re.sub(r"\s+", " ", str(command or "")).strip()
    if _HOST_ROOT_FIND_RE.search(text):
        return ("Error: [not started] searching the host root is disabled for "
                "workers. Search the challenge workspace or a specific tool "
                "directory instead.")
    for pattern, reason in _DESTRUCTIVE_SHELL_PATTERNS:
        if pattern.search(text):
            return (f"Error: [not started] blocked destructive command ({reason}); "
                    "modify only files inside the challenge workspace, and use a "
                    "new container if the service is already damaged.")
    if _SERVICE_CONTROL_RE.search(text) and os.environ.get(
            "CTFY_WORKER_ALLOW_SERVICE_CONTROL") != "1":
        return ("Error: [not started] service stop/restart is disabled in worker "
                "mode because it can take the target offline. Use a local config "
                "change or set CTFY_WORKER_ALLOW_SERVICE_CONTROL=1 explicitly.")
    for pattern, limit in _UNBOUNDED_LOOP_PATTERNS:
        match = pattern.search(text)
        if match and int(match.group(1)) > limit:
            return (f"Error: [not started] blocked unbounded enumeration "
                    f"({match.group(1)} iterations). Narrow the target, use a "
                    "wordlist with a stop condition, or split the work into "
                    "bounded batches; if the loop keeps failing, hand off and "
                    "step back to the larger system.")
    if re.search(r"\bwhile\s+(?:true|\(1\)|:\s*(?:;|do|$))", text, re.IGNORECASE):
        return ("Error: [not started] unbounded while-loop blocked. Add a "
                "deadline or a bounded iteration count.")
    return ""


def normalize_shell_command(command: str, work_root: Path) -> str:
    """Normalize CRLF and common Windows shell mismatches.

    The model is told to use bash, but it often emits CRLF or ``python3``.
    Git Bash accepts LF reliably; ``python3`` is frequently absent on Windows
    while ``python`` exists. Restrict rewrites to those concrete cases.
    """
    text = str(command).replace("\r\n", "\n").replace("\r", "\n")
    if text.startswith("cd /ctfy/work"):
        text = text.replace("cd /ctfy/work",
                            "cd " + shlex.quote(Path(work_root).as_posix()), 1)
    if os.name == "nt":
        if shutil.which("python3") is None and shutil.which("python") is not None:
            text = re.sub(r"(?<![\w./\\-])python3(?![\w.])", "python", text)
        if shutil.which("pip3") is None and shutil.which("pip") is not None:
            text = re.sub(r"(?<![\w./\\-])pip3(?![\w.])", "pip", text)
    return text


def is_recursive_search(command: str) -> bool:
    """Detect commands that can walk a large tree and read host-wide data."""
    text = str(command or "")
    if re.search(r"\b(?:rg|ag|ack|fd|find)\b", text):
        return True
    if not re.search(r"\b(?:grep|egrep|fgrep)\b", text):
        return False
    return bool(re.search(r"(?:^|\s)-[A-Za-z]*[rR][A-Za-z]*(?=\s|$)", text))


def bash_executable() -> str | None:
    """Return a bash path for the bash tool, or None when no bash is installed."""
    candidates: list[str | Path] = []
    override = os.environ.get("CTFY_BASH")
    if override:
        candidates.append(override)
    found = shutil.which("bash")
    if found:
        candidates.append(found)
    if os.name == "nt":
        bases = [os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")]
        for base in bases:
            if base:
                root = Path(base) / "Git"
                candidates.extend((root / "bin" / "bash.exe",
                                   root / "usr" / "bin" / "bash.exe"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Programs" / "Git" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def decode_tool_output(raw: bytes, final: bool = True) -> str:
    """Decode tool output as UTF-8, then as the local ANSI code page."""
    encodings = ["utf-8"]
    preferred = locale.getpreferredencoding(False)
    norm = preferred.lower().replace("-", "_") if preferred else ""
    western = {"cp1252", "windows_1252", "latin_1", "latin1", "iso8859_1", "iso_8859_1", "ascii"}
    if norm and norm not in {"utf_8", "utf8"} and norm not in western:
        encodings.append(preferred)
    encodings.append("gb18030")
    if norm in western:
        encodings.append(preferred)
    for encoding in encodings:
        try:
            decoder = codecs.getincrementaldecoder(encoding)("strict")
            return decoder.decode(raw, final)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


# ── bash 执行体 ────────────────────────────────────────────────────────────

def run_bash(command: Any, timeout: Any = 60, *,
             cancel_event: Any = None, work_dir: Any = None,
             tool_history: list[str] | None = None,
             default_work_dir: Any = None,
             is_worker: bool = False,
             logger: Callable[[str], None] | None = None,
             redact_fn: Callable[[Any], Any] | None = None,
             deadline: Any = None) -> str:
    log = logger or _noop_log
    redact = redact_fn or _identity
    if not isinstance(command, str):
        return "Error: [not started] command must be text"
    work_root = _support.resolve_work_dir(work_dir, default_work_dir)
    command = normalize_shell_command(command, work_root)
    boundary_error = worker_command_boundary(command, work_root, is_worker=is_worker)
    if boundary_error:
        return boundary_error
    guard_error = worker_command_guard(command, work_root, is_worker=is_worker)
    if guard_error:
        return guard_error
    history = tool_history if tool_history is not None else []
    sig = f"bash:{command[:300]}"
    with _TOOL_HISTORY_LOCK:
        history.append(sig)
        recent_count = sum(1 for s in history[-12:] if s == sig)
    if recent_count >= 5:
        return "⚠️ LOOP: same command 5+ times — switch to a COMPLETELY different approach."
    if type(timeout) not in {int, float} or not 1 <= timeout <= 300:
        return "Error: [not started] command and timeout (1-300 seconds) are required"
    timeout, deadline_ts, deadline_error = _cap_timeout_for_deadline(timeout, deadline)
    if deadline_error is not None:
        return deadline_error
    if timeout > SEARCH_TIMEOUT_SECONDS and is_recursive_search(command):
        timeout = SEARCH_TIMEOUT_SECONDS
    proc = None
    cap = 1024 * 1024
    reason = ""
    cancelled = False
    wait_timed_out = False
    env_keys = {
        "PATH", "HOME", "TERM", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT",
        "COMSPEC", "PATHEXT"}
    if is_worker:
        if os.environ.get("CTF_PLATFORM_AUTHORIZED") == "1":
            env_keys.update({
                "CTF_PLATFORM_AUTHORIZED", "CTF_PLATFORM_API_STYLE",
                "CTF_PLATFORM_BASE_ENV", "CTF_PLATFORM_TOKEN_ENV",
                "CTF_PLATFORM_COMPETITION_ID", "CTF_PLATFORM_DOC",
                "BENCHMARK_BASE_URL", "BENCHMARK_TOKEN",
            })
            for name_key in ("CTF_PLATFORM_BASE_ENV", "CTF_PLATFORM_TOKEN_ENV"):
                configured_name = str(os.environ.get(name_key) or "").strip()
                if configured_name:
                    env_keys.add(configured_name)
    else:
        # The local commander may call the platform API directly. Router
        # workers receive their platform settings through the explicit config.
        env_keys.update({"BENCHMARK_TOKEN", "CTFY_TOKEN",
                         "CTFY_PLATFORM_URL", "CTFY_BASE_URL",
                         "CTFY_COMPETITION_ID"})
    env = {k: v for k, v in os.environ.items() if k in env_keys}
    # Keep Python children on UTF-8 even when the host console is GBK. Without
    # this, printing any response body that contains U+FFFD aborts the probe
    # with UnicodeEncodeError and the solver loses the result it just fetched.
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", "C.UTF-8")
    shell = bash_executable()
    if shell is None:
        if os.name == "nt":
            return "Error: [not started] bash not found; install Git Bash or set CTFY_BASH"
        shell = "/bin/sh"
    try:
        with tempfile.TemporaryFile() as output:
            gated = (os.name == "nt" and WindowsProcessJob is not None
                     and WINDOWS_SHELL_GATE is not None
                     and not getattr(sys, "frozen", False))
            argv = ([sys.executable, "-c", WINDOWS_SHELL_GATE, shell, command]
                    if gated else [shell, "-c", command])
            proc = subprocess.Popen(argv,
                stdout=output, stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE if gated else subprocess.DEVNULL,
                cwd=str(work_root), env=env,
                start_new_session=os.name != "nt",
                creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0)
                               if os.name == "nt" else 0))
            job = None
            run_deadline = time.monotonic() + timeout
            if deadline_ts is not None:
                run_deadline = min(run_deadline, deadline_ts)
            try:
                if os.name == "nt" and WindowsProcessJob is not None:
                    try:
                        job = WindowsProcessJob.attach(proc.pid)
                    except (OSError, ValueError):
                        job = None
                    if job is None and proc.poll() is None:
                        log("[!] Unable to attach shell process to a cleanup job.")
                if gated and proc.stdin is not None:
                    proc.stdin.write(b"\n")
                    proc.stdin.close()
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        reason = "[CANCELLED]"
                        cancelled = True
                        break
                    remaining = run_deadline - time.monotonic()
                    if remaining <= 0:
                        label_seconds = (
                            int(timeout)
                            if (type(timeout) is int or float(timeout).is_integer())
                            else max(1, int(round(timeout)))
                        )
                        reason = f"[TIMEOUT {label_seconds}s]"
                        break
                    if os.fstat(output.fileno()).st_size > cap:
                        reason = "[OUTPUT LIMIT]"
                        break
                    # Event-driven wait on process exit; short slice when cancel_event
                    # is attached so cancellation wakes promptly without busy polling.
                    wait_slice = 0.02 if cancel_event is not None else 0.25
                    try:
                        proc.wait(timeout=min(wait_slice, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if os.name != "nt":
                    try:
                        os.killpg(proc.pid, signals.SIGTERM if cancelled else signals.SIGKILL)
                        if cancelled:
                            try:
                                proc.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                pass
                            try:
                                os.killpg(proc.pid, signals.SIGKILL)
                            except ProcessLookupError:
                                pass
                    except ProcessLookupError:
                        pass
                else:
                    if job is not None:
                        job.close()
                    if proc.poll() is None:
                        try:
                            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                           timeout=5, check=False)
                        except Exception:
                            if proc.poll() is None:
                                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    wait_timed_out = True
            output.seek(0)
            raw = output.read(24001)
            truncated = len(raw) > 24000
            text = decode_tool_output(raw[:24000], final=not truncated).strip()
            if truncated:
                text += "\n[truncated]"
            if wait_timed_out:
                text += "\n[wait timeout]"
            if reason or (proc.returncode is not None and proc.returncode):
                text += "\n" + (reason or f"[exit {proc.returncode}]")
            return redact(text.strip() or "(no output)")
    except Exception as exc:
        # A failed process creation means the command never ran. Marking it
        # lets the runtime continue instead of asking for reconciliation.
        marker = "[not started] " if proc is None else ""
        return "Error: " + marker + redact(str(exc))[:300]


def run_bash_batch(commands: Any, timeout: Any = 60, *,
                   cancel_event: Any = None, work_dir: Any = None,
                   max_parallel: int = 4, default_work_dir: Any = None,
                   is_worker: bool = False,
                   logger: Callable[[str], None] | None = None,
                   redact_fn: Callable[[Any], Any] | None = None,
                   tool_history: list[str] | None = None,
                   deadline: Any = None) -> str:
    """Run independent shell probes concurrently and return one combined preview.

    The model is told to group commands that do not depend on each other.
    Full output goes to ``artifacts/bash_batch_<time>.log`` so evidence is not
    lost when the preview is truncated.
    """
    if isinstance(commands, str):
        try:
            commands = json.loads(commands)
        except ValueError:
            commands = [commands]
    if isinstance(commands, dict):
        commands = [commands]
    if not isinstance(commands, list) or not commands:
        return "Error: [not started] bash_batch requires a non-empty commands list"
    if len(commands) > 8:
        return "Error: [not started] bash_batch accepts at most 8 commands"
    if deadline is not None and float(deadline) - time.monotonic() <= 0:
        return "Error: [not started] deadline exceeded"
    work_root = _support.resolve_work_dir(work_dir, default_work_dir)
    entries = []
    for index, item in enumerate(commands):
        if isinstance(item, str):
            command, label, item_timeout = item, f"cmd{index + 1}", timeout
        elif isinstance(item, dict):
            command = item.get("command")
            label = str(item.get("label") or f"cmd{index + 1}")[:40]
            item_timeout = item.get("timeout", timeout)
        else:
            return f"Error: [not started] commands[{index}] must be text or an object"
        if not isinstance(command, str) or not command.strip():
            return f"Error: [not started] commands[{index}].command must be text"
        if type(item_timeout) not in (int, float) or not 1 <= item_timeout <= 300:
            return f"Error: [not started] commands[{index}].timeout must be 1-300 seconds"
        item_timeout, deadline_ts, deadline_error = _cap_timeout_for_deadline(
            item_timeout, deadline)
        if deadline_error is not None:
            return deadline_error
        entries.append((label, command, item_timeout, deadline_ts))
    concurrency = max(1, min(int(max_parallel or 4), len(entries)))
    results: dict[int, str] = {}

    def _run_one(command: str, item_timeout: Any, deadline_ts: float | None) -> str:
        return run_bash(command, item_timeout, cancel_event=cancel_event,
                        work_dir=work_root, tool_history=tool_history,
                        default_work_dir=default_work_dir, is_worker=is_worker,
                        logger=logger, redact_fn=redact_fn, deadline=deadline_ts)

    with ThreadPoolExecutor(max_workers=concurrency,
                            thread_name_prefix="bash-batch") as pool:
        futures = {
            pool.submit(_run_one, command, item_timeout, deadline_ts): index
            for index, (_label, command, item_timeout, deadline_ts) in enumerate(entries)
        }
        for future, index in futures.items():
            try:
                results[index] = future.result()
            except Exception as exc:
                results[index] = f"Error: {type(exc).__name__}: {exc}"
    blocks = []
    for index, (label, command, _item_timeout, _deadline_ts) in enumerate(entries):
        blocks.append(f"=== [{label}] {command[:200]} ===\n{results.get(index, '')}")
    combined = "\n\n".join(blocks)
    artifact = _support.write_tool_artifact(
        work_root, f"bash_batch_{time.time_ns()}.log", combined)
    preview = combined[:12000]
    if len(combined) > len(preview):
        preview += f"\n[full output: {artifact}]"
    return preview


# ── 注册表工具入口（ctx 驱动）──────────────────────────────────────────────

def _worker_flag(ctx: Any) -> bool:
    worker = getattr(ctx.services, "worker_mode", None)
    return bool(worker()) if callable(worker) else False


def bash_tool(ctx: Any, call: Mapping[str, Any], *,
              cancel_event: Any = None, deadline: Any = None) -> str:
    svc = ctx.services
    timeout, deadline_ts, deadline_error = _cap_timeout_for_deadline(
        call.get("timeout", 60), deadline)
    if deadline_error is not None:
        return deadline_error
    return run_bash(
        call.get("command", ""), timeout,
        cancel_event=cancel_event, work_dir=ctx.work_dir,
        tool_history=getattr(ctx, "tool_history", None),
        default_work_dir=ctx.work_dir, is_worker=_worker_flag(ctx),
        logger=svc.log, redact_fn=svc.redact, deadline=deadline_ts)


def bash_batch_tool(ctx: Any, call: Mapping[str, Any], *,
                    cancel_event: Any = None, deadline: Any = None) -> str:
    svc = ctx.services
    timeout, deadline_ts, deadline_error = _cap_timeout_for_deadline(
        call.get("timeout", 60), deadline)
    if deadline_error is not None:
        return deadline_error
    return run_bash_batch(
        call.get("commands") or [], timeout,
        cancel_event=cancel_event, work_dir=ctx.work_dir,
        max_parallel=call.get("max_parallel", 4),
        default_work_dir=ctx.work_dir, is_worker=_worker_flag(ctx),
        logger=svc.log, redact_fn=svc.redact,
        tool_history=getattr(ctx, "tool_history", None),
        deadline=deadline_ts)
