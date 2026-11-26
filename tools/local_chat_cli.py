"""Terminal commands and process setup for the local chat runtime."""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time
import uuid

from local_chat import Chat, ROOT, inspect_runtime_session
from local_chat_events import configure_standard_streams
import local_chat_router
from agent_runtime.domains.capability_router import route_request
from agent_runtime.storage import RuntimeStoreError, SQLiteRuntimeStore


class _PromptTranscriptStream:
    """Mirror the console stream into the active one-shot Prompt transcript."""

    def __init__(self, owner, console):
        self._owner = owner
        self._console = console

    def write(self, text):
        with self._owner._lock:
            self._owner._write_transcript(text)
            return self._console.write(text)

    def flush(self):
        with self._owner._lock:
            self._owner._flush_transcript()
            return self._console.flush()

    @property
    def buffer(self):
        encoding = getattr(self._console, "encoding", None) or "utf-8"
        return _PromptTranscriptBinaryStream(
            self._owner, self._console.buffer, encoding)

    def __getattr__(self, name):
        return getattr(self._console, name)


class _PromptTranscriptBinaryStream:
    def __init__(self, owner, console, encoding):
        self._owner = owner
        self._console = console
        self._encoding = encoding

    def write(self, data):
        with self._owner._lock:
            self._owner._write_transcript(
                data.decode(self._encoding, errors="replace"))
            return self._console.write(data)

    def flush(self):
        with self._owner._lock:
            self._owner._flush_transcript()
            return self._console.flush()

    def __getattr__(self, name):
        return getattr(self._console, name)


class _PromptRunOutput:
    """Create unique sibling transcript files and tee live CLI output."""

    def __init__(self, prompt_file):
        self.prompt_path = Path(prompt_file).expanduser().resolve()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        run_id = uuid.uuid4().hex
        prefix = f"{self.prompt_path.stem}.run-{stamp}-{run_id}"
        self.log_path = self.prompt_path.parent / f"{prefix}.log"
        self.events_path = self.prompt_path.parent / f"{prefix}.events.jsonl"
        self.original_stdout = sys.stdout
        self.original_stderr = sys.stderr
        self.error = None
        self._transcript_error = None
        self._events_error = None
        self._log = None
        self._events = None
        self._lock = threading.Lock()

    def __enter__(self):
        self._log = self.log_path.open("x", encoding="utf-8", newline="")
        try:
            self._events = self.events_path.open("x", encoding="utf-8", newline="")
        except OSError:
            self._log.close()
            raise
        sys.stdout = _PromptTranscriptStream(self, self.original_stdout)
        sys.stderr = _PromptTranscriptStream(self, self.original_stderr)
        return self

    def __exit__(self, _type, _value, _traceback):
        sys.stdout = self.original_stdout
        sys.stderr = self.original_stderr
        for stream in (self._events, self._log):
            try:
                stream.close()
            except OSError as exc:
                self._remember_error(exc)
        return False

    def _remember_error(self, exc):
        if self.error is None:
            self.error = exc

    def _write_transcript(self, text):
        if self._transcript_error is not None or not text:
            return
        try:
            self._log.write(text)
            self._log.flush()
        except OSError as exc:
            self._transcript_error = exc
            self._remember_error(exc)

    def _flush_transcript(self):
        if self._transcript_error is not None:
            return
        try:
            self._log.flush()
        except OSError as exc:
            self._transcript_error = exc
            self._remember_error(exc)

    def write_events(self, events):
        if self._events_error is not None:
            return
        try:
            with self._lock:
                for event in events:
                    self._events.write(json.dumps(
                        event, ensure_ascii=False, separators=(",", ":")) + "\n")
                self._events.flush()
        except (OSError, TypeError, ValueError) as exc:
            self._events_error = exc
            self._remember_error(exc)


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return parsed


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _positive_finite_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive finite number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return parsed


def _with_shutdown_signals(callback):
    """Let SIGTERM and SIGHUP unwind through the normal cleanup path."""
    previous = {}

    def request_shutdown(signum, _frame):
        signal.signal(signum, signal.SIG_DFL)
        raise SystemExit(128 + int(signum))

    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            previous[signum] = signal.signal(signum, request_shutdown)
        except (OSError, ValueError):
            continue
    try:
        return callback()
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass


class _EventDrain:
    """Stream UI events into the prompt log while the run is still going.

    Collecting every event in memory and writing it at the end loses the
    whole ledger when a shutdown signal interrupts the run, so pages are
    drained and flushed as they appear.
    """

    def __init__(self, store, session_id: str, cursor: int, sink):
        self.store = store
        self.session_id = session_id
        self.cursor = cursor
        self.sink = sink
        self.count = 0
        self.error_seen = False
        self.last_kind = ""

    def drain(self) -> None:
        while True:
            page = self.store.ui_events_after(self.session_id, self.cursor,
                                              limit=500)
            events = page.get("events") or []
            if events:
                self.count += len(events)
                self.last_kind = str(events[-1].get("kind") or "")
                if self.sink is not None:
                    self.sink.write_events(events)
                for event in events:
                    if event.get("kind") == "error":
                        self.error_seen = True
            self.cursor = page["cursor"]
            if not page["has_more"]:
                return


def _interrupt_stop_reason(exc: BaseException) -> str:
    """Name the signal that stopped a run, for the terminal record."""
    if isinstance(exc, KeyboardInterrupt):
        return "signal:SIGINT"
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code > 128:
        try:
            return f"signal:{signal.Signals(code - 128).name}"
        except ValueError:
            return f"signal:{code - 128}"
    return "signal:unknown"


def _task_result_rows(store, session_id: str, tasks) -> list[dict]:
    """Summarise the durable task rows one prompt request produced."""
    runs = {run["run_id"]: run for run in store.list_runs(session_id)}
    rows = []
    for task in tasks:
        saved_input = store.get_session_input(session_id, task["request_id"])
        run = runs.get((saved_input or {}).get("run_id"))
        outcome = (run or {}).get("outcome") or {}
        run_status = ((run or {}).get("status") or
                      (saved_input or {}).get("run_status") or task["status"])
        rows.append({
            "request_id": task["request_id"],
            "runtime_status": task["status"],
            "run_id": (saved_input or {}).get("run_id") or "",
            "stop_reason": (outcome.get("error_kind") or
                            (run_status if run_status != "completed" else "")),
        })
    return rows


def _journal_workspace(runtime_db: str, session_id: str = "") -> str:
    """Return a still-existing workspace from the journal, newest first."""
    try:
        store = SQLiteRuntimeStore(runtime_db or SQLiteRuntimeStore.default_path())
    except (RuntimeStoreError, OSError):
        return ""
    try:
        if session_id:
            record = store.get_session(session_id)
            workspace = str((record or {}).get("metadata", {}).get("workspace") or "")
            return workspace if workspace and Path(workspace).is_dir() else ""
        for item in store.list_sessions(20):
            workspace = str(item.get("workspace") or "")
            if workspace and Path(workspace).is_dir():
                return workspace
    except (RuntimeStoreError, OSError, ValueError):
        return ""
    finally:
        store.close()
    return ""


def _new_ctf_run_workspace() -> Path:
    """Give each new CTF run its own chat, worker, board, and status tree."""
    run_id = (time.strftime("%Y%m%d-%H%M", time.localtime())
              + "-" + uuid.uuid4().hex[:6])
    run_root = ROOT / "_temp" / "runs" / run_id
    work = run_root / "chat"
    work.mkdir(parents=True, exist_ok=True)
    os.environ["CTF_ROUTER_WORK_ROOT"] = str(run_root / "work")
    os.environ["CTF_ROUTER_DB"] = str(run_root / "ctf_router.sqlite3")
    os.environ["CTF_ROUTER_STATUS"] = str(run_root / "router_status.json")
    # The console commander shares the router's mailbox file, so send_message
    # can reach any challenge mailbox without a separate coordination channel.
    os.environ["CTF_MAILBOX_DB"] = str(run_root / "mailbox.sqlite3")
    os.environ["CTF_MAILBOX_ID"] = "commander"
    return work


def _run_prompt_file(chat: Chat, prompt_text: str, prompt_output=None) -> int:
    """Submit one file-backed request through the shared chat task adapter."""
    request_id = uuid.uuid4().hex
    store = chat.store
    if store is None:
        result = {"session_id": chat.session_id, "request_id": request_id,
                  "domain": chat.domain, "runtime_status": "failed",
                  "stop_reason": "runtime_journal_required"}
        print("[run_result] " + json.dumps(result, ensure_ascii=False), file=sys.stderr)
        return 2
    prior_task_ids: set[str] = set()
    drain = _EventDrain(store, chat.session_id,
                        store.latest_ui_event_sequence(chat.session_id),
                        prompt_output)
    try:
        prior_task_ids = {task["task_id"] for task in store.list_tasks(chat.session_id)}
        accepted = chat.submit(prompt_text, request_id=request_id)
        if accepted not in {"started", "queued"}:
            raise RuntimeStoreError(f"prompt request was not accepted: {accepted}")
        while not chat.wait_until_idle(timeout=1):
            drain.drain()
        drain.drain()
        tasks = [task for task in store.list_tasks(chat.session_id)
                 if task["task_id"] not in prior_task_ids]
        if not any(task["request_id"] == request_id for task in tasks):
            raise RuntimeStoreError("prompt request has no durable task record")
        task_results = _task_result_rows(store, chat.session_id, tasks)
        statuses = {item["runtime_status"] for item in task_results}
        priority = ("needs_reconciliation", "waiting_approval", "cancelled",
                    "failed", "running", "queued")
        status = next((candidate for candidate in priority if candidate in statuses),
                      "completed" if statuses == {"completed"} else "unknown")
        has_runtime_error = drain.error_seen
        if status == "completed" and has_runtime_error:
            status = "failed"
        stop_reason = next((item["stop_reason"] for item in task_results
                            if item["stop_reason"]), "")
        if not stop_reason and status != "completed":
            stop_reason = "runtime_error" if has_runtime_error else status
    except (SystemExit, KeyboardInterrupt) as exc:
        # A shutdown signal or Ctrl+C unwound the run. The ledger already
        # holds the events that happened, so keep them and report a terminal
        # state that matches what actually ran.
        try:
            drain.drain()
            tasks = [task for task in store.list_tasks(chat.session_id)
                     if task["task_id"] not in prior_task_ids]
            task_results = _task_result_rows(store, chat.session_id, tasks)
        except (RuntimeStoreError, OSError, ValueError):
            task_results = []
        result = {"session_id": chat.session_id, "request_id": request_id,
                  "domain": chat.domain, "runtime_status": "cancelled",
                  "stop_reason": _interrupt_stop_reason(exc),
                  "events_written": drain.count,
                  "last_event_kind": drain.last_kind,
                  "tasks": task_results}
        print("[run_result] " + json.dumps(result, ensure_ascii=False), flush=True)
        raise
    except (RuntimeStoreError, OSError, ValueError) as exc:
        result = {"session_id": chat.session_id, "request_id": request_id,
                  "domain": chat.domain, "runtime_status": "failed",
                  "stop_reason": "runtime_journal_error", "reason": str(exc)}
        print("[run_result] " + json.dumps(result, ensure_ascii=False), file=sys.stderr)
        return 2

    result = {"session_id": chat.session_id, "request_id": request_id,
              "domain": chat.domain, "runtime_status": status,
              "stop_reason": stop_reason, "tasks": task_results}
    print("[run_result] " + json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if status == "completed" else 1


def main() -> int:
    configure_standard_streams()
    parser = argparse.ArgumentParser(
        description="Local CLI/web adapters for the shared AgentRuntime")
    parser.add_argument("--domain", choices=("auto", "ctf", "programming"),
                        default="auto",
                        help=("auto routes the request to a capability set; "
                              "ctf or programming pins it"))
    parser.add_argument("--work", default=None,
                        help="workspace; default: the most recent chat session workspace")
    parser.add_argument("--prompt-file", default="",
                        help="run one UTF-8 prompt from a file and exit")
    parser.add_argument("--task", default="")
    parser.add_argument("--router", choices=("auto", "on", "off"), default=None,
                        help=("CTF router mode: auto starts 5 workers when platform "
                              "credentials are present; on requires them; off stays "
                              "single-agent"))
    parser.add_argument("--seed-session", action="append", default=[],
                        help=("single-agent session directory imported into the router "
                              "before the first tick; may be repeated"))
    parser.add_argument("--keep-router", dest="keep_router",
                        action="store_true", default=None,
                        help="leave the router running when this console exits; web chat stops it by default")
    parser.add_argument("--stop-router", dest="keep_router",
                        action="store_false", default=None,
                        help="stop the router when this console exits; default for web chat")
    session_actions = parser.add_mutually_exclusive_group()
    session_actions.add_argument("--resume", default="",
                                 help="恢复指定的空闲会话")
    session_actions.add_argument("--resume-approval", default="",
                                 help="恢复等待审批的会话，只允许查看和批准待处理调用")
    session_actions.add_argument("--resume-reconciliation", default="",
                                 help="恢复待人工核对会话；只允许核对，不会重放工具")
    session_actions.add_argument("--inspect-session", default="",
                                 help="只读检查会话账本，不启动模型")
    session_actions.add_argument("--recover-interrupted", default="",
                                 help="安全标记指定会话的陈旧运行；不会重放工具")
    parser.add_argument("--runtime-db", default="",
                        help="override the per-user runtime journal path")
    parser.add_argument("--llm-max-tokens", default="",
                        help="override LLM_MAX_TOKENS; empty keeps the environment value")
    parser.add_argument("--web", action="store_true",
                        help="open a local page; Enter sends, Shift+Enter inserts a newline")
    parser.add_argument("--no-open", action="store_true",
                        help="with --web, print the address without opening a browser")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--max-tool-steps", type=int, default=0,
                        help="stop one message after this many model rounds; 0 means no cap")
    parser.add_argument("--max-request-attempts", type=_non_negative_int, default=None,
                        help="cap provider requests, including retries; omit for no run-level cap")
    parser.add_argument("--max-run-tokens", type=_non_negative_int, default=None,
                        help="cap estimated run tokens; input uses UTF-8 bytes and output is limited to remaining budget")
    parser.add_argument("--context-window-tokens", type=_positive_int, default=None,
                        help="estimated request window; compacts a request-local history view and caps output")
    parser.add_argument("--run-timeout-seconds", type=_positive_finite_float, default=None,
                        help="stop one user run after this many seconds; omit for no deadline")
    args = parser.parse_args()
    if args.router is None:
        args.router = "off" if args.prompt_file else "auto"
    if args.keep_router is None:
        args.keep_router = not args.web and not args.prompt_file
    if args.prompt_file and args.web:
        parser.error("--prompt-file runs once and cannot be combined with --web")
    if args.prompt_file and (args.resume_approval or args.resume_reconciliation
                             or args.inspect_session or args.recover_interrupted):
        parser.error("--prompt-file cannot be combined with approval, reconciliation, "
                     "inspection, or interrupted-run recovery modes")
    if args.prompt_file:
        prompt_path = Path(args.prompt_file).expanduser()
        if prompt_path.is_symlink():
            parser.error("--prompt-file must name a regular file, not a symbolic link")
        try:
            args.prompt_text = prompt_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError) as exc:
            parser.error(f"cannot read --prompt-file as UTF-8: {exc}")
        if not args.prompt_text.strip():
            parser.error("--prompt-file is empty")

    plan = None
    if args.domain == "auto":
        if args.prompt_file:
            plan = route_request(
                args.prompt_text,
                platform_configured=bool(local_chat_router.platform_config()))
            args.domain = plan.domain
            print(f"[capabilities] domain={plan.domain} mode={plan.mode} "
                  f"confidence={plan.confidence} "
                  f"reasons={','.join(plan.reasons) or 'none'}", flush=True)
            args.capability_plan = plan.to_dict()
        else:
            # An interactive session has no request text to route on yet.
            args.domain = "ctf"
    if args.domain == "programming" and args.task:
        parser.error("--task is only available in the CTF domain")

    if args.inspect_session:
        store = None
        try:
            store = SQLiteRuntimeStore(args.runtime_db or SQLiteRuntimeStore.default_path())
            report = inspect_runtime_session(store, args.inspect_session)
        except (RuntimeStoreError, OSError) as exc:
            print(f"runtime journal error: {exc}", file=sys.stderr)
            return 2
        finally:
            if store:
                store.close()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.recover_interrupted:
        store = None
        try:
            store = SQLiteRuntimeStore(args.runtime_db or SQLiteRuntimeStore.default_path())
            session = store.get_session(args.recover_interrupted)
            if session is None:
                raise RuntimeStoreError(f"session {args.recover_interrupted} was not found")
            recovered = store.recover_interrupted(args.recover_interrupted)
            session = store.get_session(args.recover_interrupted)
            report = {"session": session,
                      "recovered_runs": recovered,
                      "active_owner_skipped": session["status"] == "running" and not recovered,
                      "automatic_tool_replay": False}
        except (RuntimeStoreError, OSError) as exc:
            print(f"runtime journal error: {exc}", file=sys.stderr)
            return 2
        finally:
            if store:
                store.close()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    def run_chat() -> int:
        if args.web:
            if args.host not in {"127.0.0.1", "localhost", "::1"}:
                parser.error("web chat binds to loopback only")
            if not 0 <= args.port <= 65535:
                parser.error("--port must be between 0 and 65535")
            from local_chat_singleton import StartupError, WebStartupGuard
            try:
                with WebStartupGuard(ROOT, args.host, args.port) as startup:
                    return _run_session(args, startup)
            except StartupError as exc:
                print(f"无法启动网页对话：{exc}", file=sys.stderr)
                return 2
        return _run_session(args)

    if not args.prompt_file:
        return _with_shutdown_signals(run_chat)

    prompt_output = _PromptRunOutput(args.prompt_file)
    try:
        prompt_output.__enter__()
    except OSError as exc:
        print(f"无法创建 Prompt 同目录日志，未启动任务：{exc}", file=sys.stderr)
        return 2
    try:
        args.prompt_run_output = prompt_output
        print(f"[prompt_logs] transcript={prompt_output.log_path} "
              f"events={prompt_output.events_path}", flush=True)
        status = _with_shutdown_signals(run_chat)
    finally:
        prompt_output.__exit__(None, None, None)
    if prompt_output.error is not None:
        print(f"Prompt 日志写入失败，日志可能不完整：{prompt_output.error}",
              file=prompt_output.original_stderr)
        return status if status != 0 else 2
    return status


def _load_platform_env(path: Path | None = None) -> None:
    """Make the repository .env authoritative for the local console.

    A terminal that exported an older CTFY_TOKEN used to win over .env, so
    the router inherited a dead token and every instance request returned 403.
    """
    target = Path(path) if path is not None else ROOT / ".env"
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key in {"CTFY_TOKEN", "CTFY_PLATFORM_URL", "CTFY_COMPETITION_ID"} and value:
            os.environ[key] = value


def _restore_run_workspace(work: Path) -> None:
    """Reattach a resumed session to the router tree that run started with.

    A resumed session keeps the board, the worker root, and the mailbox of
    its own run; without this the router would start on a fresh board and
    the recorded state would sit in the old run directory.
    """
    run_root = work.parent
    if run_root.parent != ROOT / "_temp" / "runs":
        return
    os.environ["CTF_ROUTER_WORK_ROOT"] = str(run_root / "work")
    os.environ["CTF_ROUTER_DB"] = str(run_root / "ctf_router.sqlite3")
    os.environ["CTF_ROUTER_STATUS"] = str(run_root / "router_status.json")
    os.environ["CTF_MAILBOX_DB"] = str(run_root / "mailbox.sqlite3")
    os.environ["CTF_MAILBOX_ID"] = "commander"


def _run_session(args, startup=None) -> int:
    _load_platform_env()
    resume_id = args.resume or args.resume_approval or args.resume_reconciliation
    if args.domain == "ctf" and not args.work and not resume_id:
        work = _new_ctf_run_workspace()
    else:
        work_value = (args.work or _journal_workspace(args.runtime_db, resume_id)
                      or str(ROOT / "_temp" / "chat"))
        work = Path(work_value).expanduser().resolve()
        if resume_id and not args.work:
            _restore_run_workspace(work)
    work.mkdir(parents=True, exist_ok=True)
    os.environ["CTFY_WORK_DIR"] = str(work)
    os.environ["CHAMPION_RUNTIME"] = "core"
    if args.llm_max_tokens:
        os.environ["LLM_MAX_TOKENS"] = args.llm_max_tokens

    task = None
    if args.domain == "ctf":
        task_path = Path(args.task) if args.task else work / "task.json"
        if task_path.is_file():
            task = json.loads(task_path.read_text(encoding="utf-8"))

    spec = importlib.util.spec_from_file_location("champion_agent", ROOT / "champion_agent.py")
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    agent.WORK_DIR = work
    agent.RESULT_PATH = work / "result.json"
    agent.BLACKBOARD = work / "blackboard.json"

    store = None
    chat = None
    try:
        store = SQLiteRuntimeStore(args.runtime_db or SQLiteRuntimeStore.default_path())
        chat = Chat(agent, work, task, max_tool_steps=args.max_tool_steps,
                    max_request_attempts=args.max_request_attempts,
                    max_model_tokens=args.max_run_tokens,
                    context_window_tokens=args.context_window_tokens,
                    run_timeout_seconds=args.run_timeout_seconds,
                    domain=args.domain,
                    store=store, session_id=resume_id or None,
                    allow_waiting_approval=bool(args.resume_approval),
                    allow_needs_reconciliation=bool(args.resume_reconciliation),
                    capability_plan=getattr(args, "capability_plan", None))
    except (RuntimeStoreError, OSError) as exc:
        print(f"runtime journal error: {exc}", file=sys.stderr)
        if store:
            store.close()
        return 2
    router_process = None
    router_managed = False
    stop_router_on_exit = not args.keep_router
    try:
        if args.domain == "ctf" and args.router != "off":
            if local_chat_router.platform_config():
                router_managed = True
                launched = local_chat_router.launch(
                    list(args.seed_session), workers=5, active_slots=3)
                if launched.get("ok"):
                    router_process = launched.get("process")
                    if startup:
                        startup.backend_pid = launched.get("watchdog_pid")
                    print(f"router: pid={launched.get('pid')} "
                          f"watchdog={launched.get('watchdog_pid')} "
                          f"status={launched.get('status_path')}")
                else:
                    router_managed = False
                    print(f"router not started: {launched.get('reason', 'unknown')} "
                          f"{launched.get('error', '')}", file=sys.stderr)
                    if args.router == "on":
                        return 2
            elif args.router == "on":
                print("router not started: BENCHMARK_TOKEN/BENCHMARK_BASE_URL or "
                      "CTFY_TOKEN/CTFY_PLATFORM_URL/CTFY_COMPETITION_ID is required",
                      file=sys.stderr)
                return 2
            else:
                print("router: platform not configured; single-agent chat remains active",
                      file=sys.stderr)
        mode = ("task: " + str(task.get("challenge", {}).get("id", "?"))
                if task else "programming workspace" if args.domain == "programming" else "free chat")
        title = "programming chat" if args.domain == "programming" else "ctf chat"
        print(f"{title} ({mode})  work={work}  session={chat.session_id}")
        if args.prompt_file:
            result = _run_prompt_file(
                chat, args.prompt_text, getattr(args, "prompt_run_output", None))
        elif args.web:
            from local_chat_web import serve
            print("Enter sends. Shift+Enter inserts a newline. Ctrl+Enter steers.")
            try:
                result = serve(chat, args.host, args.port,
                               open_browser=not args.no_open,
                               on_started=startup.started if startup else None)
            except OSError as exc:
                print(f"cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
                # The console never became reachable, so keeping its router
                # would leave an orphan that competes for the same platform
                # capacity with the console that already owns the port.
                stop_router_on_exit = True
                result = 2
        else:
            print("Enter sends. Shift+Enter inserts a newline. Ctrl+Enter steers.")
            print("commands: :quit  :reset  :cancel  :task <task.json>  :tools  :result  :work  :approvals  :reconciliations")
            print("         :approve/:reject <run-id> <call-id>  :reconcile <run-id> <call-id> <completed|not_executed> --confirm <evidence>")
            print("resume with: --resume <session-id>, --resume-approval <session-id>, or --resume-reconciliation <session-id>")
            result = run_cli(chat)
    finally:
        settled = chat is None
        try:
            if chat:
                settled = chat.shutdown()
        finally:
            try:
                if router_managed and stop_router_on_exit:
                    local_chat_router.stop(router_process)
            finally:
                if store and settled:
                    store.close()
                elif store:
                    print("run is still stopping; its journal remains open with the run pending",
                          file=sys.stderr)
    if chat.answers:
        print("\nRecorded answers:")
        print(json.dumps(chat.answers, ensure_ascii=False, indent=2))
    return result


def _windows_shift_enter():
    """Windows reports Shift+Enter as Enter unless the shift flag is read."""
    if os.name != "nt":
        return
    from prompt_toolkit.input.win32 import ConsoleInputReader
    from prompt_toolkit.key_binding.key_processor import KeyPress
    from prompt_toolkit.keys import Keys
    original = ConsoleInputReader._event_to_key_presses

    def patched(self, ev):
        keys = original(self, ev)
        shift = bool(ev.ControlKeyState & self.SHIFT_PRESSED)
        ctrl = bool(ev.ControlKeyState & (self.LEFT_CTRL_PRESSED | self.RIGHT_CTRL_PRESSED))
        if shift and not ctrl and len(keys) == 1 and keys[0].key == Keys.ControlM:
            return [KeyPress(Keys.F24, "")]
        return keys

    ConsoleInputReader._event_to_key_presses = patched


def _handle_command(chat: Chat, text: str) -> bool:
    command = text.strip()
    if command in (":quit", ":q", ":exit"):
        return True
    if command == ":reset":
        try:
            chat.reset()
        except RuntimeError as exc:
            print(f"[reset rejected: {exc}]")
        else:
            print("[conversation reset]")
        return False
    if command == ":cancel":
        print(f"[cancel {chat.cancel()}]")
        return False
    if command == ":tools":
        print(chat.tool_help)
        return False
    if command == ":result":
        print(json.dumps(chat.answers, ensure_ascii=False, indent=2))
        return False
    if command == ":approvals":
        print(json.dumps(chat.pending_approvals(), ensure_ascii=False, indent=2))
        return False
    if command == ":reconciliations":
        print(json.dumps(chat.pending_reconciliations(), ensure_ascii=False, indent=2))
        return False
    if command.startswith(":reconcile"):
        parts = command.split(maxsplit=5)
        if (len(parts) != 6 or parts[0] != ":reconcile" or
                parts[4] != "--confirm" or
                parts[3] not in {"completed", "not_executed"}):
            print("usage: :reconcile <run-id> <call-id> <completed|not_executed> --confirm <evidence>")
            return False
        actor = os.environ.get("USERNAME") or os.environ.get("USER") or "local-user"
        try:
            result = chat.reconcile_tool_call(parts[1], parts[2], parts[3],
                                              parts[5], True, actor)
        except RuntimeError as exc:
            print(f"[reconciliation rejected: {exc}]")
        else:
            print(f"[reconciliation saved: {result['session_status']}; no tool was replayed]")
        return False
    if command.startswith(":approve"):
        parts = command.split()
        if len(parts) != 3 or parts[0] != ":approve":
            print("usage: :approve <run-id> <call-id>")
            return False
        approved_by = os.environ.get("USERNAME") or os.environ.get("USER") or "local-user"
        result = chat.approve_tool_call(parts[1], parts[2], approved_by)
        if result is not None:
            print(f"[approval continuation: {result.status.value}]")
        return False
    if command.startswith(":reject"):
        parts = command.split()
        if len(parts) != 3 or parts[0] != ":reject":
            print("usage: :reject <run-id> <call-id>")
            return False
        rejected_by = os.environ.get("USERNAME") or os.environ.get("USER") or "local-user"
        result = chat.reject_tool_call(parts[1], parts[2], rejected_by)
        if result is not None:
            print("[approval rejected; tool was not executed]")
        return False
    if command == ":work":
        print(chat.work)
        return False
    if command.startswith(":task "):
        path = Path(command[6:].strip()).resolve()
        if not path.is_file():
            print(f"not a file: {path}")
        else:
            try:
                chat.load_task(path)
            except RuntimeError as exc:
                print(f"[task change rejected: {exc}]")
            else:
                print(f"[loaded {path}]")
        return False
    if command.startswith(":"):
        print(f"unknown command: {command}")
        return False
    status = chat.submit(text)
    if status == "waiting_approval":
        print("A tool call is waiting for approval; use :approvals or :approve.")
    elif status == "needs_reconciliation":
        print("A tool outcome is uncertain; use :reconciliations and :reconcile before continuing.")
    elif status == "invalid_text":
        print("输入包含 U+FFFD 替换字符，通常是编码损坏；请用 UTF-8 重新粘贴。")
    return False


def cli_key_bindings():
    """Enter sends, F24 is Shift+Enter on Windows, Escape then Ctrl-J is Ctrl+Enter."""
    from prompt_toolkit.key_binding import KeyBindings
    bindings = KeyBindings()

    @bindings.add("enter", eager=True)
    def send(event):
        event.app.exit(result=("send", event.current_buffer.text))

    @bindings.add("f24", eager=True)
    def newline(event):
        event.current_buffer.insert_text("\n")

    @bindings.add("escape", "c-j", eager=True)
    def steer(event):
        event.app.exit(result=("steer", event.current_buffer.text))

    return bindings


def run_cli(chat: Chat) -> int:
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.patch_stdout import patch_stdout
    except ImportError:
        print("命令行的 Ctrl+Enter 需要 prompt_toolkit：pip install prompt_toolkit",
              file=sys.stderr)
        return 1
    _windows_shift_enter()
    bindings = cli_key_bindings()
    session = PromptSession()
    with patch_stdout():
        while True:
            try:
                action, text = session.prompt("you> ", key_bindings=bindings, multiline=True)
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if action == "steer":
                result = chat.steer(text)
                if result == "empty":
                    print("[steer] queue is empty")
                continue
            if _handle_command(chat, text):
                break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
