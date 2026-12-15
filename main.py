#!/usr/bin/env python3
"""One-command launcher for the Oi web console.

    python main.py                 # start, open the browser, Ctrl+C to stop
    python main.py --check         # dependency check only
    python main.py --stop          # stop the running instance
    python main.py --status        # show whether an instance is running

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

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8767
DEFAULT_WORKSPACE = "_temp/web_chat"
MIN_PYTHON = (3, 11)

OK = "[ok]"
WARN = "[warn]"
FAIL = "[fail]"


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream and getattr(stream, "encoding", "").lower() not in ("utf-8", "utf8"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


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
                       workspace: Path, verbose: bool = True) -> list[tuple[bool, str]]:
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

    for name in ("oi_core", "tools.web_chat.server"):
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

    if port_free(host, port):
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


def run(args: argparse.Namespace) -> int:
    host, port = args.host, args.port
    prompt_text: str | None = None
    prompt_path: Path | None = None
    if args.prompt_path is not None:
        if args.workdir is not None and args.workspace is not None:
            print(f"{FAIL} choose either --workdir or --workspace with a prompt")
            return 2
        try:
            prompt_path, prompt_text = _read_prompt(args.prompt_path)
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

    existing = read_lock(port)
    if existing and pid_running(existing):
        if not args.force:
            print(f"{WARN} already running on port {port} (pid {existing})")
            print("  use --status to inspect, --stop to stop it, "
                  "or --no-force to keep this behaviour")
            return 2
        # Default: replace the previous instance so `python main.py` always
        # brings up the current code, while still keeping one instance per port.
        print(f"{WARN} stopping previous instance (pid {existing})")
        if _stop(port) != 0:
            return 1
    elif existing:
        release_lock(port, force=True)

    checks = check_dependencies(host=host, port=port,
                                base_url=args.base_url or _default_base_url(),
                                workspace=workspace)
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

    from tools.web_chat.server import ChatSession, serve
    from tools.web_chat.sessions import SessionManager

    if prompt_text is None:
        manager = SessionManager(
            workspace, model=args.model, base_url=args.base_url,
            context_window=args.context_window,
            compact_budget=args.compact_budget, approval=args.approval)
        active_session = manager.active
        session_label = f"sessions={manager.sessions_dir}"
    else:
        manager = ChatSession(
            workspace, model=args.model, base_url=args.base_url,
            context_window=args.context_window,
            compact_budget=args.compact_budget, approval=args.approval)
        active_session = manager
        session_label = f"session={active_session.session_id}"

    server = serve(manager, host, port)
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
    print("Ctrl+C to stop (or `python main.py --stop` from another terminal)")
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
    try:
        while not stop_event.is_set() and thread.is_alive():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nshutting down…")
        try:
            server.shutdown()
            server.server_close()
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
    return os.environ.get("OI_WEB_BASE_URL") or "http://127.0.0.1:3425/v1"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Launch the Oi web console (single instance per port).")
    parser.add_argument("prompt_path", nargs="?", type=Path, metavar="PROMPT",
                        help="UTF-8 prompt file to run automatically")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--workspace", type=Path, default=None,
                        help="session root; legacy alias for --workdir with PROMPT")
    parser.add_argument("--workdir", type=Path, default=None,
                        help="exact tool workspace for PROMPT (default: sibling directory)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--context-window", type=int, default=32000)
    parser.add_argument("--compact-budget", type=int, default=16000)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--approval", action=argparse.BooleanOptionalAction,
                        default=False,
                        help="require approval for write/shell tools; "
                             "default is allow-all")
    parser.add_argument("--check", action="store_true",
                        help="run dependency checks and exit")
    parser.add_argument("--stop", action="store_true",
                        help="stop the instance recorded for this port")
    parser.add_argument("--status", action="store_true",
                        help="report whether an instance is running")
    parser.add_argument("--force", action=argparse.BooleanOptionalAction,
                        default=True,
                        help="stop a previous instance before starting (default); "
                             "--no-force refuses instead")
    parser.add_argument("--tui", action="store_true",
                        help="open the optional Chinese terminal interface")
    parser.add_argument("--scenario", metavar="NAME",
                        help="run one offline scenario in the terminal interface")
    parser.add_argument("--inspect", type=Path, metavar="RUNTIME_DB",
                        help="open a runtime database read-only in the terminal interface")
    return parser


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    if (args.scenario is not None or args.inspect is not None) and not args.tui:
        parser.error("--scenario and --inspect require --tui")
    if args.scenario is not None and args.inspect is not None:
        parser.error("--scenario and --inspect cannot be used together")
    if args.tui:
        if args.prompt_path is not None or args.workdir is not None:
            parser.error("--tui cannot be combined with PROMPT or --workdir")
        if args.stop or args.status or args.check:
            parser.error("--tui cannot be combined with --stop, --status, or --check")
        try:
            from tools.tui.app import run_tui
        except ImportError as exc:
            print(f"{FAIL} TUI 依赖或模块不可用：{type(exc).__name__}: {exc}")
            print('安装 TUI 依赖：python -m pip install -e ".[tui]"')
            return 2
        return run_tui(
            workspace=args.workspace,
            model=args.model,
            base_url=args.base_url,
            context_window=args.context_window,
            compact_budget=args.compact_budget,
            scenario=args.scenario,
            inspect_path=args.inspect,
        )
    if args.stop:
        return _stop(args.port)
    if args.status:
        return _status(args.port)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
