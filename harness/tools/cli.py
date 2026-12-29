#!/usr/bin/env python3
"""One-command launcher for the Oi web console.

    python harness/tools/cli.py                 # start, open the browser, Ctrl+C to stop
    python harness/tools/cli.py --check         # dependency check only
    python harness/tools/cli.py --stop          # stop the running instance
    python harness/tools/cli.py --status        # show whether an instance is running

The launcher is single-instance per port: a lock file records the pid, and a
second start refuses while that pid is alive.  Everything runs in this process
(the HTTP server is a thread), so closing the launcher closes the service and
releases the port.
"""
from __future__ import annotations

import argparse
import atexit
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8767
DEFAULT_WORKSPACE = "_temp/web_chat"
DEFAULT_PROMPT_WORKSPACE = "_temp/cli_chat"
MIN_PYTHON = (3, 11)

OK = "[ok]"
WARN = "[warn]"
FAIL = "[fail]"

_LOCAL_ENV_ALLOWED = frozenset({
    "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_TIMEOUT",
    "LLM_MAX_TOKENS", "LLM_REASONING_EFFORT", "LLM_REASONING_DOWNGRADE",
    "LLM_RETRIES", "OI_WEB_BASE_URL", "OI_WEB_MODEL", "OI_WEB_API_KEY",
    "OI_WEB_TIMEOUT", "OI_WEB_MAX_TOKENS", "OI_WEB_REASONING",
    "OI_WEB_RETRIES", "OI_WEB_STREAM", "SSL_CERT_FILE",
    "SVIP_BASE_URL", "SVIP_API_KEY", "SVIP_MODEL_NAME",
    "LANGFUSE_HOST", "LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY",
    "LANGFUSE_SECRET_KEY", "LANGFUSE_TRACING_ENABLED",
    "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    "OI_TRACE_TIMEOUT_SECONDS", "OI_TRACE_USER_ID",
})


def _resolve_compat_prompt_config() -> tuple[str, str]:
    """Resolve values for the legacy prompt configuration exports."""
    from oi_core.storage.atomic import parse_env_file

    public_keys = ("SVIP_BASE_URL", "SVIP_MODEL_NAME")
    current = {
        key: os.environ.get(key, "").strip()
        for key in public_keys
    }
    if all(current.values()):
        return current["SVIP_BASE_URL"], current["SVIP_MODEL_NAME"]

    local = parse_env_file(ROOT / ".env")
    merged = {
        key: current[key] or str(local.get(key, "") or "").strip()
        for key in public_keys
    }
    return merged["SVIP_BASE_URL"], merged["SVIP_MODEL_NAME"]


# These exports are only for legacy callers' display/test compatibility.
# Inline default resolution does not read them.
DEFAULT_PROMPT_BASE_URL, DEFAULT_PROMPT_MODEL = _resolve_compat_prompt_config()


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream and getattr(stream, "encoding", "").lower() not in ("utf-8", "utf8"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def _load_local_env() -> None:
    """Load repository-local model settings without overriding process values."""
    from oi_core.storage.atomic import parse_env_file

    for key, value in parse_env_file(ROOT / ".env").items():
        if key in _LOCAL_ENV_ALLOWED:
            os.environ.setdefault(key, value)


def lock_path(port: int) -> Path:
    return ROOT / "_temp" / f"web_chat-{port}.lock"


def pid_running(pid: int) -> bool:
    """Check liveness without third-party dependencies."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            finished = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10)
        except Exception:
            return False
        return str(pid) in (finished.stdout or "")
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def read_lock(port: int) -> int | None:
    path = lock_path(port)
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def write_lock(port: int) -> None:
    path = lock_path(port)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()), encoding="utf-8")


def release_lock(port: int, *, force: bool = False) -> None:
    try:
        path = lock_path(port)
        if force or read_lock(port) == os.getpid():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def gateway_reachable(base_url: str, timeout: float = 2.0) -> tuple[bool, str]:
    from oi_core.transport import stream_request

    url = base_url.rstrip("/") + "/models"
    try:
        with stream_request(
            "GET", url, timeout=timeout, follow_redirects=True
        ) as response:
            if response.status_code >= 400:
                return False, f"HTTPStatusError: HTTP {response.status_code}"[:120]
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                piece = chunk[: 200 - total]
                if piece:
                    chunks.append(piece)
                    total += len(piece)
                if total >= 200:
                    break
            body = b"".join(chunks)
        return True, f"{len(body)} bytes"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:120]


def check_dependencies(*, host: str, port: int, base_url: str,
                       workspace: Path, verbose: bool = True,
                       allow_running: bool = False) -> list[tuple[bool, str]]:
    """Run every precondition; return (ok, message) pairs in display order."""
    results: list[tuple[bool, str]] = []
    version_ok = sys.version_info >= MIN_PYTHON
    results.append((version_ok,
                    f"Python {sys.version.split()[0]} (need >= "
                    f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]})"))

    for name in ("sqlite3", "http.server", "urllib.request", "threading"):
        try:
            __import__(name)
            results.append((True, f"stdlib {name}"))
        except Exception as exc:
            results.append((False, f"stdlib {name}: {exc}"))

    for name in ("oi_core", "harness.tools.web_chat.server"):
        try:
            __import__(name)
            results.append((True, f"module {name}"))
        except Exception as exc:
            results.append((False, f"module {name}: {type(exc).__name__}: {exc}"))

    try:
        workspace.mkdir(parents=True, exist_ok=True)
        probe = workspace / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        results.append((True, f"workspace writable: {workspace}"))
    except Exception as exc:
        results.append((False, f"workspace {workspace}: {type(exc).__name__}: {exc}"))

    # On Windows SO_REUSEADDR can bind even when the console is listening.
    holder = read_lock(port) if allow_running else None
    if holder and pid_running(holder):
        results.append((True, f"launcher running on port {port} (pid {holder})"))
    elif port_free(host, port):
        results.append((True, f"port {host}:{port} free"))
    else:
        holder = read_lock(port)
        if holder and pid_running(holder):
            results.append((False, f"port {host}:{port} held by this launcher (pid {holder})"))
        else:
            results.append((False, f"port {host}:{port} is in use by another process"))

    reachable, detail = gateway_reachable(base_url)
    results.append((reachable, f"gateway {base_url} ({detail})"))

    if verbose:
        for ok, message in results:
            print(f"{OK if ok else WARN} {message}")
    return results


def _stop(port: int) -> int:
    pid = read_lock(port)
    if pid is None:
        print(f"no launcher instance recorded for port {port}")
        return 1
    if not pid_running(pid):
        release_lock(port, force=True)
        print(f"stale lock removed (pid {pid} was not running)")
        return 0
    print(f"stopping instance pid {pid} on port {port}…")
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, text=True)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    for _ in range(50):
        if not pid_running(pid):
            break
        time.sleep(0.1)
    if pid_running(pid):
        print(f"{FAIL} pid {pid} is still running")
        return 1
    release_lock(port, force=True)
    print("stopped")
    return 0


def _status(port: int) -> int:
    pid = read_lock(port)
    if pid is None:
        print(f"port {port}: not running (no lock)")
        return 1
    if not pid_running(pid):
        print(f"port {port}: stale lock (pid {pid} is gone)")
        return 1
    print(f"port {port}: running (pid {pid})")
    return 0


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def handle(_signum, _frame):
        stop_event.set()

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        candidate = getattr(signal, name, None)
        if candidate is not None:
            try:
                signal.signal(candidate, handle)
            except (OSError, ValueError):
                pass


def _read_prompt(path: Path) -> tuple[Path, str]:
    """Resolve and read a UTF-8 prompt file without following a file symlink."""
    candidate = Path(path).expanduser()
    if candidate.is_symlink():
        raise ValueError("prompt path must not be a symbolic link")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"cannot resolve prompt file: {exc}") from exc
    if not resolved.is_file():
        raise ValueError("prompt path is not a regular file")
    try:
        text = resolved.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read UTF-8 prompt file: {exc}") from exc
    if not text:
        raise ValueError("prompt file is empty")
    return resolved, text


def _create_prompt_workspace(prompt_path: Path, workdir: Path | None) -> Path:
    """Create or resolve the exact tool workspace for one prompt run."""
    if workdir is not None:
        candidate = Path(workdir).expanduser()
        if candidate.is_symlink():
            raise ValueError("workdir must not be a symbolic link")
        resolved = candidate.resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        if not resolved.is_dir():
            raise ValueError("workdir is not a directory")
        return resolved

    base = prompt_path.with_name(f"{prompt_path.name}.work")
    for suffix in range(1, 10_001):
        candidate = (base if suffix == 1 else
                     base.with_name(f"{base.name}-{suffix}"))
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate.resolve()
    raise FileExistsError("could not allocate a unique prompt workspace")


def _existing_prompt_file(value: str) -> Path | None:
    """Treat the positional argument as a prompt file only when it names one.

    A plain string such as ``python main.py "fix the bug"`` is an inline
    one-shot prompt; an existing path keeps the legacy prompt-file launcher.
    """
    if not value or "\n" in value or "\r" in value:
        return None
    try:
        candidate = Path(value).expanduser()
        if candidate.is_symlink() or candidate.is_file():
            return candidate
    except OSError:
        return None
    return None


def _inline_workspace(args: argparse.Namespace) -> Path:
    """Resolve the tool workspace for a one-shot inline prompt."""
    if args.workdir is not None and args.workspace is not None:
        raise ValueError("choose either --workdir or --workspace with a prompt")
    if args.workdir is not None or args.workspace is not None:
        candidate = Path(args.workdir if args.workdir is not None
                         else args.workspace).expanduser()
        if args.workdir is None and not candidate.is_absolute():
            candidate = ROOT / candidate
        if candidate.is_symlink():
            label = "workdir" if args.workdir is not None else "workspace"
            raise ValueError(f"{label} must not be a symbolic link")
        resolved = candidate.resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        if not resolved.is_dir():
            raise ValueError("workspace path is not a directory")
        return resolved

    base = ROOT / DEFAULT_PROMPT_WORKSPACE
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for suffix in range(1, 1_001):
        name = f"run-{stamp}-{os.getpid()}" + ("" if suffix == 1 else f"-{suffix}")
        candidate = base / name
        try:
            candidate.mkdir(parents=True)
        except FileExistsError:
            continue
        return candidate.resolve()
    raise OSError("could not allocate a unique CLI workspace")


def _default_intent_arbitrator():
    """One direction check before an identical failing call ends the run.

    The kernel terminates a run when the same failing call repeats with the
    same arguments. A transient probe (service still booting, slow network)
    also matches that rule, so every interactive CLI session gets the
    programming direction check; a second repeat still terminates the run.
    """
    from adapters.harnessbench import ProgrammingIntentArbitrator
    return ProgrammingIntentArbitrator()


def _run_inline_prompt(prompt: str, args: argparse.Namespace,
                       reasoning_effort: str,
                       system_prompt: str | None = None) -> int:
    """Run one prompt headlessly against the configured gateway and print the answer."""
    text = prompt.strip()
    if not text:
        print(f"{FAIL} prompt is empty")
        return 2
    try:
        workspace = _inline_workspace(args)
    except (OSError, ValueError) as exc:
        print(f"{FAIL} {exc}")
        return 2

    explicit_base_url = str(getattr(args, "base_url", "") or "").strip()
    explicit_model = str(getattr(args, "model", "") or "").strip()
    if explicit_base_url and explicit_model:
        base_url, model = explicit_base_url, explicit_model
    else:
        from harness.tools.web_chat.providers import resolve_svip_config

        svip = resolve_svip_config()
        if svip.get("source") != "svip":
            print(f"{FAIL} missing SVIP_BASE_URL, SVIP_MODEL_NAME, SVIP_API_KEY")
            return 2
        base_url = explicit_base_url or svip["base_url"]
        model = explicit_model or svip["model"]

    from harness.tools.web_chat.server import ChatSession
    from oi_core.presentation import BatchSummary, ToolFinished, ToolStarted, present
    from oi_core.transport import openai_chat_base

    session = ChatSession(
        workspace, model=model, base_url=base_url,
        context_window=args.context_window,
        compact_budget=args.compact_budget,
        approval=args.approval,
        reasoning_effort=reasoning_effort,
        intent_arbitrator=_default_intent_arbitrator(),
        session_id=f"cli-{uuid4().hex[:8]}",
        system_prompt=system_prompt,
        run_deadline_epoch=getattr(args, "deadline_epoch", None))
    # A reused --workdir may carry a providers.json; one-shot tests still use
    # the requested endpoint and model.
    session.adapter.base_url = openai_chat_base(base_url)
    session.adapter.model = model

    from harness.tools.langfuse_trace import LangfuseTrace, trace_config_from_env

    trace_config = trace_config_from_env()
    tracer = (LangfuseTrace(
        trace_config, name="oi.cli", session_id=session.session_id,
        prompt=text, model=session.adapter.model,
        user_id=os.environ.get("OI_TRACE_USER_ID") or None)
        if trace_config is not None else None)

    original_on_event = session._on_event

    def on_event(event: object) -> None:
        payload = dict(getattr(event, "payload", {}) or {})
        view = present(event)
        if isinstance(view, ToolStarted):
            detail = " ".join(str(payload.get("arguments", "") or "").split())[:240]
            print(f"[tool] {payload.get('name', '')} {detail}",
                  file=sys.stderr, flush=True)
        elif isinstance(view, ToolFinished):
            print(f"[tool] {payload.get('name', '')} -> {payload.get('status', '')}",
                  file=sys.stderr, flush=True)
        elif isinstance(view, BatchSummary):
            print(f"[tools] {view.summary}", file=sys.stderr, flush=True)
        if tracer is not None:
            try:
                tracer.on_event(event)
            except Exception:
                pass
        original_on_event(event)

    original_on_response = session._on_response

    def on_response(response: object) -> None:
        if tracer is not None:
            try:
                tracer.on_response(
                    response,
                    list(getattr(session.adapter, "last_request_messages", []) or []))
            except Exception:
                pass
        original_on_response(response)

    session._on_event = on_event
    session._on_response = on_response
    print(f"[config] base_url={session.adapter.base_url} "
          f"model={session.adapter.model} workspace={workspace}",
          file=sys.stderr, flush=True)
    started = time.monotonic()
    if not session.start_run(text):
        print(f"{FAIL} prompt was not started; the session is busy or needs recovery",
              file=sys.stderr)
        if tracer is not None:
            try:
                tracer.finish(status="not_started", error="run was not started")
                exported, detail = tracer.export()
                print(f"[trace] {'exported' if exported else 'export failed'}: {detail}",
                      file=sys.stderr, flush=True)
            except Exception:
                pass
        session.close()
        return 1
    thread = session.thread
    if thread is not None:
        thread.join()
    elapsed = time.monotonic() - started
    final = ""
    for item in reversed(session.messages):
        if item.get("role") == "assistant":
            content = str(item.get("content") or "")
            if content.strip():
                final = content
                break
    if final:
        print(final)
    status = session.status
    print(f"[done] status={status} seconds={elapsed:.2f} "
          f"input_tokens={getattr(session.adapter, 'input_tokens', 0)} "
          f"output_tokens={getattr(session.adapter, 'output_tokens', 0)}",
          file=sys.stderr, flush=True)
    error = str(session.last_run.get("error") or "")
    if error:
        print(f"[error] {error}", file=sys.stderr)
    if tracer is not None:
        try:
            tracer.finish(
                status=status, output=final, error=error,
                metadata={
                    "input_tokens": getattr(session.adapter, "input_tokens", 0),
                    "output_tokens": getattr(session.adapter, "output_tokens", 0),
                    "seconds": round(elapsed, 3),
                })
            exported, detail = tracer.export()
            if exported:
                print(f"[trace] exported trace_id={tracer.trace_id} {detail}",
                      file=sys.stderr, flush=True)
            else:
                print(f"[trace] export failed: {detail}",
                      file=sys.stderr, flush=True)
        except Exception as exc:
            print(f"[trace] export failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
    session.close()
    return 0 if status == "completed" else 1


def run(args: argparse.Namespace) -> int:
    _load_local_env()
    host, port = args.host, args.port
    reasoning_effort = (
        args.reasoning
        or os.environ.get("OI_WEB_REASONING")
        or os.environ.get("LLM_REASONING_EFFORT")
        or "max"
    )
    prompt_text: str | None = None
    prompt_path: Path | None = None
    system_prompt: str | None = None
    system_prompt_file = getattr(args, "system_prompt_file", None)
    if system_prompt_file is not None:
        try:
            _, system_prompt = _read_prompt(system_prompt_file)
        except (OSError, ValueError) as exc:
            print(f"{FAIL} {exc}")
            return 2
    prompt_file = (_existing_prompt_file(args.prompt)
                   if args.prompt is not None else None)
    inline_prompt_file = getattr(args, "prompt_file", None)
    if inline_prompt_file is not None:
        if args.prompt is not None:
            print(f"{FAIL} choose either PROMPT or --prompt-file")
            return 2
        try:
            if inline_prompt_file == "-":
                inline_text = sys.stdin.read()
            else:
                _, inline_text = _read_prompt(inline_prompt_file)
        except (OSError, ValueError, UnicodeError) as exc:
            print(f"{FAIL} {exc}")
            return 2
        return _run_inline_prompt(inline_text, args, reasoning_effort,
                                  system_prompt=system_prompt)
    if args.prompt is not None and not args.check and prompt_file is None:
        return _run_inline_prompt(args.prompt, args, reasoning_effort,
                                  system_prompt=system_prompt)
    if prompt_file is not None:
        if args.workdir is not None and args.workspace is not None:
            print(f"{FAIL} choose either --workdir or --workspace with a prompt")
            return 2
        try:
            prompt_path, prompt_text = _read_prompt(prompt_file)
            requested_workdir = args.workdir
            if requested_workdir is None and args.workspace is not None:
                requested_workdir = Path(args.workspace)
                if not requested_workdir.is_absolute():
                    requested_workdir = ROOT / requested_workdir
            workspace = _create_prompt_workspace(prompt_path, requested_workdir)
        except (OSError, ValueError) as exc:
            print(f"{FAIL} {exc}")
            return 2
    else:
        if args.workdir is not None:
            print(f"{FAIL} --workdir requires a prompt path")
            return 2
        workspace_arg = Path(args.workspace or DEFAULT_WORKSPACE)
        workspace = (ROOT / workspace_arg).resolve() \
            if not workspace_arg.is_absolute() else workspace_arg.resolve()

    # Only a launch may replace an instance or clean up a stale PID file.
    existing = None if args.check else read_lock(port)
    if existing and pid_running(existing):
        if not args.force:
            print(f"{WARN} already running on port {port} (pid {existing})")
            print("  use --status to inspect, --stop to stop it, "
                  "or --no-force to keep this behaviour")
            return 2
        # Default: replace the previous instance so `python harness/tools/cli.py` always
        # brings up the current code, while still keeping one instance per port.
        print(f"{WARN} stopping previous instance (pid {existing})")
        if _stop(port) != 0:
            return 1
    elif existing:
        release_lock(port, force=True)

    checks = check_dependencies(host=host, port=port,
                                base_url=args.base_url or _default_base_url(),
                                workspace=workspace, allow_running=args.check)
    if not all(ok for ok, _ in checks if "gateway" not in _):
        failed = [message for ok, message in checks
                  if not ok and "gateway" not in message]
        if failed:
            print(f"{FAIL} dependency checks failed")
            return 1
    if not args.check and not port_free(host, port):
        print(f"{FAIL} port {host}:{port} is busy")
        return 1

    if args.check:
        return 0

    try:
        write_lock(port)
    except OSError as exc:
        print(f"{FAIL} cannot write lock file: {exc}")
        return 1
    atexit.register(release_lock, port)

    from harness.tools.web_chat.server import (
        ChatSession,
        WorkerSmokeLifecycle,
        serve,
    )
    from harness.tools.web_chat.sessions import SessionManager

    if prompt_text is None:
        manager = SessionManager(
            workspace, model=args.model, base_url=args.base_url,
            context_window=args.context_window,
            compact_budget=args.compact_budget, approval=args.approval,
            reasoning_effort=reasoning_effort,
            intent_arbitrator=_default_intent_arbitrator())
        active_session = manager.active
        session_label = f"sessions={manager.sessions_dir}"
    else:
        manager = ChatSession(
            workspace, model=args.model, base_url=args.base_url,
            context_window=args.context_window,
            compact_budget=args.compact_budget, approval=args.approval,
            reasoning_effort=reasoning_effort,
            intent_arbitrator=_default_intent_arbitrator(),
            system_prompt=system_prompt,
            run_deadline_epoch=getattr(args, "deadline_epoch", None))
        active_session = manager
        session_label = f"session={active_session.session_id}"

    set_settings = getattr(active_session, "set_settings", None)
    if callable(set_settings):
        applied = set_settings({"reasoning_effort": reasoning_effort}) or {}
        if applied.get("error"):
            print(f"{FAIL} {applied['error']}")
            active_session.close()
            release_lock(port, force=True)
            return 2

    worker_lifecycle = None
    server = None
    thread = None
    try:
        if getattr(args, "worker_smoke", False):
            worker_lifecycle = WorkerSmokeLifecycle.start()
        server = serve(
            manager, host, port,
            worker_status_source=(worker_lifecycle.snapshot
                                  if worker_lifecycle is not None else None),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        url = f"http://{host}:{port}/"
        print("")
        print(f"Oi Web Console  {url}")
        print(f"workspace={workspace}  {session_label}")
        print(f"model={getattr(active_session.adapter, 'model', '')} "
              f"active={getattr(manager, 'active_id', active_session.session_id)} "
              f"approval={'on' if args.approval else 'off (allow all)'}")
        if prompt_path is not None:
            print(f"prompt={prompt_path}")
        print("Ctrl+C to stop (or `python harness/tools/cli.py --stop` from another terminal)")
        if not args.no_browser:
            try:
                if not webbrowser.open(url):
                    print(f"{WARN} browser did not open; visit {url}")
            except Exception as exc:
                print(f"{WARN} browser could not open: {type(exc).__name__}: {exc}")
        if prompt_text is not None and not active_session.start_run(prompt_text):
            print(f"{WARN} prompt was not started; the session may need recovery or approval")

        stop_event = threading.Event()
        _install_signal_handlers(stop_event)
        while not stop_event.is_set() and thread.is_alive():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nshutting down…")
        try:
            if server is not None:
                if thread is not None and thread.is_alive():
                    server.shutdown()
                    thread.join(timeout=3)
                server.server_close()
        except Exception:
            pass
        try:
            if worker_lifecycle is not None:
                worker_lifecycle.close()
        except Exception:
            pass
        try:
            close = getattr(manager, "close_all", None)
            if not callable(close):
                close = getattr(manager, "close", None)
            if callable(close):
                close()
        except Exception:
            pass
        release_lock(port)
        print("stopped")
    return 0


def _default_base_url() -> str:
    from adapters.model.openai_chat import resolve_default_config

    return resolve_default_config()[0]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Launch the Oi web console (single instance per port), "
                    "or run one inline PROMPT headlessly.")
    parser.add_argument("prompt", nargs="?", type=str, metavar="PROMPT",
                        help="inline prompt text for a one-shot run, or a UTF-8 "
                             "prompt file path to launch the web console")
    parser.add_argument("--prompt-file", default=None, metavar="FILE",
                        help="read a one-shot inline prompt from FILE "
                             "('-' reads stdin) without exposing its text in the "
                             "process command line")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--workspace", type=Path, default=None,
                        help="session root; legacy alias for --workdir with PROMPT")
    parser.add_argument("--workdir", type=Path, default=None,
                        help="exact tool workspace for PROMPT (inline default: "
                             "a unique _temp/cli_chat run; file default: sibling "
                             "directory)")
    parser.add_argument("--system-prompt-file", type=Path, default=None,
                        help="UTF-8 file overriding the session system prompt")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--reasoning", default=None,
                        choices=["auto", "low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--context-window", type=int, default=32000)
    parser.add_argument("--compact-budget", type=int, default=16000)
    parser.add_argument("--deadline-epoch", type=float, default=None,
                        help="absolute Unix epoch deadline for the active run; "
                             "the kernel cancels and reports before this time")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--worker-smoke", action=argparse.BooleanOptionalAction,
                        default=False,
                        help="start the local five-process synthetic worker fixture")
    parser.add_argument("--approval", action=argparse.BooleanOptionalAction,
                        default=False,
                        help="require approval for write/shell tools; "
                             "default is allow-all")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="check dependencies without stopping a running instance")
    mode.add_argument("--stop", action="store_true",
                      help="stop the instance recorded for this port")
    parser.add_argument("--status", action="store_true",
                        help="report whether an instance is running")
    parser.add_argument("--force", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="stop a previous instance before starting (default); "
                             "--no-force refuses instead")
    return parser


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.stop:
        return _stop(args.port)
    if args.status:
        return _status(args.port)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
