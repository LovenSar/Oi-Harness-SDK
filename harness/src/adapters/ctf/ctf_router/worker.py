"""Worker execution boundary for the CTF router.

Workers are the only place where challenge-specific work happens. Each worker
gets its own ``work/<challenge_code>/`` directory, a ``task.json`` without any
platform credential, and its own process group. Its subprocess environment
never receives platform credentials or platform documentation. Router-managed
workers receive only a non-secret submission ownership marker.
The router reads structured reports; standard output is not a control channel.

This module defines the protocols the router depends on, a deterministic fake
for tests, and a subprocess skeleton for production wiring. The production
command is supplied by configuration; it is not tied to ``champion_agent.py``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from oi_core.tasks.protocol import (
    SUBTASK_CONTRACT_VERSION, SubtaskReceipt, SubtaskUsage,
)
from oi_core.storage.sqlite_util import checkpoint_sqlite

from adapters.ctf.ctf_router.contracts import (
    Fact, FlagCandidate, REPORT_ERROR, REPORT_NO_PROGRESS, REPORT_PROGRESS,
    REPORT_SOLVED, REPORT_STATUSES, REPORT_STUCK, WorkerReport,
)
from adapters.ctf.ctf_router.supervisor_support import (
    read_json_file, safe_float as _float, safe_int as _int,
)

DEFAULT_PARENT_ID = "ctf-router"

FLAGS_FILE = "flags.json"
RESULT_FILE = "result.json"
NOTES_FILE = "notes.md"
LOG_FILE = "worker.log"
CHALLENGE_FILE = "challenge.json"
RUNTIME_STATE_FILE = "runtime_state.json"
BLACKBOARD_FILE = "blackboard.json"
JOURNAL_FILE = "runtime.sqlite3"
JOURNAL_WAL_FILE = "runtime.sqlite3-wal"
JOURNAL_SHM_FILE = "runtime.sqlite3-shm"
JOURNAL_ROLLBACK_FILE = "runtime.sqlite3-journal"
JOURNAL_LEASES_DIR = "runtime.sqlite3.leases"
HISTORY_DIR = "history"
MAX_STRUCTURED_FILE = 4 * 1024 * 1024

# Platform settings are denied by default. The router CLI may pass one
# explicitly constructed environment for the current platform run.
PLATFORM_SECRET_MARKERS = (
    "BENCHMARK_", "CTFY_TOKEN", "CTFY_PLATFORM_", "CTFY_BASE_URL",
    "CTFY_COMPETITION_ID",
    "CORTEX_AGENT_", "PLATFORM_", "CTF_PLATFORM_",
)


_ENVIRONMENT_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PLATFORM_ENV_NAME_SETTINGS = (
    "CTF_PLATFORM_TOKEN_ENV", "CTF_PLATFORM_BASE_ENV")


def _configured_platform_environment_names(*sources: Mapping[str, str]
                                           ) -> set[str]:
    names = set()
    for source in sources:
        for setting in _PLATFORM_ENV_NAME_SETTINGS:
            value = str(source.get(setting) or "").strip()
            if _ENVIRONMENT_NAME_RE.fullmatch(value):
                names.add(value.upper())
    return names


def _is_platform_environment_variable(key: str,
                                      configured_names: set[str] | None = None
                                      ) -> bool:
    upper = str(key).upper()
    return (upper.startswith("CTF_ROUTER_")
            or upper == "CTF_ROUTER_MANAGED_SUBMISSION"
            or upper in (configured_names or set())
            or any(marker in upper for marker in PLATFORM_SECRET_MARKERS))


@dataclass(frozen=True)
class WorkerTask:
    """Everything a worker is allowed to know about one assignment."""

    worker_id: str
    challenge_code: str
    intent_id: str
    work_dir: Path
    container_addr: Any = None
    budget_seconds: int = 600
    hypothesis: str = ""
    technique: str = ""
    dossier: Mapping[str, Any] | None = None
    challenge: Mapping[str, Any] | None = None
    fresh: bool = True
    resume: bool = False
    timeout_seconds: int = 0
    mode: str = "solve"
    mailbox: Mapping[str, Any] | None = None
    # SubtaskGrant payload (contract v1). A worker reads its own limits from
    # ``task.json`` and echoes a SubtaskReceipt in ``result.json``.
    grant: Mapping[str, Any] | None = None
    worker_generation: str = ""

    @property
    def scout(self) -> bool:
        return self.mode == "scout"

    @property
    def local_only(self) -> bool:
        return self.mode == "local"

    def to_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "worker_generation": self.worker_generation,
            "challenge_code": self.challenge_code,
            "intent_id": self.intent_id,
            "work_dir": str(self.work_dir),
            "container_addr": self.container_addr,
            "budget_seconds": int(self.budget_seconds),
            "timeout_seconds": int(self.timeout_seconds),
            "hypothesis": self.hypothesis,
            "technique": self.technique,
            "dossier": dict(self.dossier) if self.dossier else None,
            "challenge": dict(self.challenge) if self.challenge else None,
            "fresh": bool(self.fresh),
            "resume": bool(self.resume),
            "mode": self.mode,
            "mailbox": dict(self.mailbox) if self.mailbox else None,
            "grant": dict(self.grant) if self.grant else None,
        }


@runtime_checkable
class WorkerHandle(Protocol):
    """Router-side handle for one running worker."""

    worker_id: str
    challenge_code: str

    @property
    def alive(self) -> bool: ...

    @property
    def context_tokens(self) -> int: ...

    def poll(self) -> WorkerReport | None: ...

    def stop(self, reason: str = "") -> None: ...

    def kill(self) -> None: ...


@runtime_checkable
class WorkerExecutor(Protocol):
    """Factory that starts a worker for one task."""

    def start(self, task: WorkerTask) -> WorkerHandle: ...


class WorkerTerminationError(RuntimeError):
    """Raised when a worker process is still alive after termination."""


# ----------------------------------------------------------------------
# deterministic fake worker
# ----------------------------------------------------------------------
class FakeWorkerHandle:
    """A scripted handle used by router tests and local simulations."""

    def __init__(self, task: WorkerTask, script: Any, *,
                 auto_stop: bool = True, context_tokens: int = 0):
        self.task = task
        self.worker_id = task.worker_id
        self.challenge_code = task.challenge_code
        self.stopped = False
        self.killed = False
        self._alive = True
        self._index = 0
        self._context_tokens = int(context_tokens)
        self._auto_stop = bool(auto_stop)
        self._callable: Callable[[WorkerTask, int], Any] | None = None
        self._sequence: list[Any] | None = None
        if callable(script):
            self._callable = script
        elif isinstance(script, Sequence) and not isinstance(script, (str, bytes)):
            self._sequence = list(script)
        else:
            self._sequence = []

    @property
    def alive(self) -> bool:
        return self._alive

    @property
    def context_tokens(self) -> int:
        return self._context_tokens

    def poll(self) -> WorkerReport | None:
        if not self._alive:
            return None
        index = self._index
        self._index += 1
        if self._callable is not None:
            item = self._callable(self.task, index)
        elif self._sequence is not None:
            item = self._sequence[index] if index < len(self._sequence) else None
            if (self._auto_stop and index >= len(self._sequence) - 1):
                self._alive = False
        else:
            item = None
        if item is None:
            return None
        report = _coerce_report(item, self.task)
        if report is not None and report.context_tokens > 0:
            self._context_tokens = report.context_tokens
        return report

    def stop(self, reason: str = "") -> None:
        self.stopped = True
        self._alive = False

    def kill(self) -> None:
        self.killed = True
        self.stopped = True
        self._alive = False


class FakeWorker:
    """Scripted executor: one report list per challenge code."""

    def __init__(self, reports: Any = None, *, context_tokens: int = 0,
                 auto_stop: bool = True):
        self._reports = reports
        self._context_tokens = int(context_tokens)
        self._auto_stop = bool(auto_stop)
        self.starts: list[WorkerTask] = []
        self.handles: list[FakeWorkerHandle] = []

    def start(self, task: WorkerTask) -> FakeWorkerHandle:
        script = self._reports
        if isinstance(script, Mapping):
            script = script.get(task.challenge_code, ())
        handle = FakeWorkerHandle(task, script, auto_stop=self._auto_stop,
                                  context_tokens=self._context_tokens)
        self.starts.append(task)
        self.handles.append(handle)
        return handle

    def handle_for(self, worker_id: str) -> FakeWorkerHandle | None:
        for handle in reversed(self.handles):
            if handle.worker_id == worker_id:
                return handle
        return None

    @property
    def last_handle(self) -> FakeWorkerHandle | None:
        return self.handles[-1] if self.handles else None

    def stop_all(self, reason: str = "test teardown") -> None:
        for handle in self.handles:
            handle.stop(reason)


# ----------------------------------------------------------------------
# production subprocess skeleton
# ----------------------------------------------------------------------
class CommandWorkerHandle:
    """A worker process with a bounded log and structured result files."""

    def __init__(self, task: WorkerTask, process: subprocess.Popen, *,
                 log_stream, clock=time.monotonic, timeout_seconds: float | None = None,
                 kill_grace_seconds: float = 5.0):
        self.task = task
        self.worker_id = task.worker_id
        self.challenge_code = task.challenge_code
        self.process = process
        self.work_dir = Path(task.work_dir)
        self._log = log_stream
        self._clock = clock
        self._started_at = float(clock())
        self._timeout_seconds = timeout_seconds
        self._kill_grace_seconds = float(kill_grace_seconds)
        self._context_tokens = 0
        self._reported = False
        self._stopped = False
        self._runtime_checkpoint_attempted = False
        self._seen_flags: set[tuple[str, str, str]] = set()

    @property
    def alive(self) -> bool:
        if self._reported:
            return False
        alive = self.process.poll() is None
        if not alive:
            self._checkpoint_runtime()
        return not self._stopped and alive

    @property
    def context_tokens(self) -> int:
        return self._context_tokens

    def poll(self) -> WorkerReport | None:
        if self._reported:
            return None
        timed_out = False
        return_code = self.process.poll()
        if return_code is not None:
            self._checkpoint_runtime()
        if self._stopped:
            return None
        if return_code is None:
            timeout = self._effective_timeout()
            if timeout and self._clock() - self._started_at >= timeout:
                timed_out = True
                self.kill()
                return_code = self.process.poll()
            else:
                self._refresh_context_tokens()
                flags = self._new_flags()
                if flags:
                    return WorkerReport(
                        worker_id=self.worker_id,
                        challenge_code=self.challenge_code,
                        intent_id=self.task.intent_id,
                        status=REPORT_PROGRESS, flags=tuple(flags),
                        context_tokens=self._context_tokens,
                        artifacts=tuple(sorted(_artifacts(self.work_dir, {}))))
                return None
        self._reported = True
        report = self._final_report(return_code, timed_out)
        self._close_log()
        return report

    def stop(self, reason: str = "") -> None:
        self._terminate(force=False)
        self._stopped = True
        self._close_log()

    def kill(self) -> None:
        self._terminate(force=True)

    def _effective_timeout(self) -> float:
        if self._timeout_seconds is not None:
            return float(self._timeout_seconds)
        if self.task.timeout_seconds > 0:
            return float(self.task.timeout_seconds)
        if self.task.budget_seconds > 0:
            return max(60.0, float(self.task.budget_seconds) * 1.5)
        # 与 CommandWorker.start 同口径：无预算不限时，0 在 poll 中为假。
        return 0.0

    def _terminate(self, *, force: bool) -> None:
        if self.process.poll() is not None:
            self._checkpoint_runtime()
            return
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/PID", str(self.process.pid),
                                "/T", "/F"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10,
                               check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
        else:
            try:
                os.killpg(os.getpgid(self.process.pid),
                          signal.SIGKILL if force else signal.SIGTERM)
            except OSError:
                pass
        if not force:
            try:
                self.process.wait(timeout=self._kill_grace_seconds)
            except subprocess.TimeoutExpired:
                self._terminate(force=True)
                return
            except (AttributeError, OSError):
                pass
        else:
            try:
                self.process.wait(timeout=self._kill_grace_seconds)
            except (AttributeError, OSError, subprocess.TimeoutExpired):
                pass
        if self.process.poll() is None:
            raise WorkerTerminationError(
                f"worker process {self.process.pid} is still running")
        self._checkpoint_runtime()

    def _checkpoint_runtime(self) -> None:
        if self._runtime_checkpoint_attempted:
            return
        self._runtime_checkpoint_attempted = True
        checkpoint_sqlite(self.work_dir / JOURNAL_FILE)

    def _close_log(self) -> None:
        if self._log is not None:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None

    def _refresh_context_tokens(self) -> None:
        result = _read_json(self.work_dir / RESULT_FILE)
        if isinstance(result, Mapping):
            tokens = _int(result.get("context_tokens"), 0)
            if tokens > 0:
                self._context_tokens = tokens

    def _new_flags(self, result: Mapping[str, Any] | None = None) -> list[FlagCandidate]:
        """Return flag candidates not reported by an earlier poll."""
        fresh: list[FlagCandidate] = []
        for candidate in _read_flags(self.work_dir, result or {}):
            key = (candidate.value, candidate.question_id, candidate.evidence_ref)
            if key in self._seen_flags:
                continue
            self._seen_flags.add(key)
            fresh.append(candidate)
        return fresh

    def _final_report(self, return_code: int | None,
                      timed_out: bool) -> WorkerReport:
        result = _read_json(self.work_dir / RESULT_FILE) or {}
        if not isinstance(result, Mapping):
            result = {}
        # The final report repeats every flag so a candidate first seen before
        # its evidence file existed can still pass the gate.
        flags = _read_flags(self.work_dir, result)
        self._seen_flags.update(
            (item.value, item.question_id, item.evidence_ref) for item in flags)
        facts = _report_facts(result, self.task)
        artifacts = _artifacts(self.work_dir, result)
        self._context_tokens = _int(result.get("context_tokens"), 0)
        status = str(result.get("status") or "").strip().lower()
        if status not in REPORT_STATUSES:
            if timed_out:
                status = REPORT_ERROR
            elif return_code not in (0, None):
                status = REPORT_ERROR
            elif result.get("solved") is True or result.get("done") is True:
                status = REPORT_SOLVED
            elif flags or facts:
                status = REPORT_PROGRESS
            else:
                status = REPORT_NO_PROGRESS
        summary = str(result.get("output_summary") or "")
        if timed_out:
            summary = (summary + " worker exceeded its wall-clock budget").strip()
        elif return_code not in (0, None) and not summary:
            summary = f"worker exited with code {return_code}"
        elapsed = _float(result.get("elapsed_seconds"),
                         max(0.0, self._clock() - self._started_at))
        commands = tuple(_commands(result))
        receipt = result.get("receipt")
        if not isinstance(receipt, Mapping):
            receipt = _synthesize_receipt(
                self.task, status=status, commands=commands, elapsed=elapsed,
                summary=summary, timed_out=timed_out)
        return WorkerReport(
            worker_id=self.worker_id, challenge_code=self.challenge_code,
            intent_id=self.task.intent_id, status=status, facts=tuple(facts),
            flags=tuple(flags), commands=commands,
            output_summary=summary[:1000], context_tokens=self._context_tokens,
            elapsed_seconds=elapsed,
            next_hypothesis=str(result.get("next_hypothesis") or ""),
            artifacts=tuple(sorted(artifacts)), receipt=receipt)


class CommandWorker:
    """Start one configured command per worker with an isolated environment.

    ``command`` accepts ``{work_dir}``, ``{challenge_code}``, ``{worker_id}``,
    ``{intent_id}``, and ``{task_json}`` placeholders. Platform settings are
    filtered from both inherited and explicitly provided environments.
    """

    def __init__(self, command: str | Sequence[str], *, work_root: str | Path = "work",
                 timeout_seconds: float | None = None,
                 kill_grace_seconds: float = 5.0, clock=time.monotonic,
                 extra_env: Mapping[str, str] | None = None,
                 platform_env: Mapping[str, str] | None = None,
                 popen_factory=subprocess.Popen):
        if isinstance(command, str):
            command = shlex.split(command, posix=(os.name != "nt"))
        argv = [str(part) for part in command if str(part)]
        if not argv:
            raise ValueError("worker command must be non-empty")
        self.argv = tuple(argv)
        self.work_root = Path(work_root)
        self.timeout_seconds = timeout_seconds
        self.kill_grace_seconds = float(kill_grace_seconds)
        self._clock = clock
        self._extra_env = dict(extra_env or {})
        supplied_platform_env = dict(platform_env or {})
        self._platform_env = {}
        if supplied_platform_env.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1":
            self._platform_env["CTF_ROUTER_MANAGED_SUBMISSION"] = "1"
            for setting in _PLATFORM_ENV_NAME_SETTINGS:
                value = (supplied_platform_env.get(setting)
                         or self._extra_env.get(setting)
                         or os.environ.get(setting) or "")
                if _ENVIRONMENT_NAME_RE.fullmatch(str(value).strip()):
                    self._platform_env[setting] = str(value).strip()
        self._popen = popen_factory
        self.starts: list[WorkerTask] = []

    def start(self, task: WorkerTask) -> CommandWorkerHandle:
        work_dir = Path(task.work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)
        _prepare_work_dir(work_dir, task)
        log_path = work_dir / LOG_FILE
        log_stream = log_path.open("ab")
        popen_options = {"start_new_session": os.name != "nt"}
        if os.name == "nt":
            # The router runs detached, so a console child would otherwise
            # create a new black console window for every worker.
            popen_options["creationflags"] = getattr(
                subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = self._popen(
                self._command_for(task), cwd=str(work_dir),
                env=self._environment(task), stdin=subprocess.DEVNULL,
                stdout=log_stream, stderr=subprocess.STDOUT,
                **popen_options)
        except Exception:
            log_stream.close()
            raise
        timeout = self.timeout_seconds
        if timeout is None:
            if task.timeout_seconds > 0:
                timeout = float(task.timeout_seconds)
            elif task.budget_seconds > 0:
                timeout = max(60.0, float(task.budget_seconds) * 1.5)
            # 没有配置任何预算/时限时不限时（None）。旧实现回退 max(60, 0)=60，
            # 会把无预算的 solve/scout worker 每 60 秒杀一次，router 记
            # wall-clock error 后无限重启，result.json 永远来不及落盘。
            # worker 自身有轮次上限与 run deadline 兜底。
        self.starts.append(task)
        return CommandWorkerHandle(
            task, process, log_stream=log_stream, clock=self._clock,
            timeout_seconds=timeout,
            kill_grace_seconds=self.kill_grace_seconds)

    def _command_for(self, task: WorkerTask) -> list[str]:
        values = {
            "work_dir": str(task.work_dir), "challenge_code": task.challenge_code,
            "worker_id": task.worker_id, "intent_id": task.intent_id,
            "task_json": str(Path(task.work_dir) / "task.json"),
        }
        # Replace only known placeholders. ``str.format`` would reinterpret
        # braces inside an embedded ``python -c`` script as format fields.
        resolved = []
        for part in self.argv:
            for key, value in values.items():
                part = part.replace("{" + key + "}", value)
            resolved.append(part)
        return resolved

    def _environment(self, task: WorkerTask) -> dict[str, str]:
        env = {}
        configured_names = _configured_platform_environment_names(
            os.environ, self._extra_env, self._platform_env)
        for key, value in os.environ.items():
            if _is_platform_environment_variable(key, configured_names):
                continue
            env[key] = value
        for key, value in self._extra_env.items():
            if _is_platform_environment_variable(key, configured_names):
                continue
            env[str(key)] = str(value)
        env.update(self._platform_env)
        identity = "\0".join((
            str(task.worker_id), str(task.challenge_code), str(task.intent_id)))
        if task.worker_generation:
            env["CTF_WORKER_GENERATION"] = task.worker_generation
            identity += "\0" + task.worker_generation
        else:
            env.pop("CTF_WORKER_GENERATION", None)
        digest = hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()
        env["LLM_SESSION_ID"] = f"ctf-worker-{digest[:32]}"
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        return env


# The implementation document names the subprocess executor SubprocessWorker.
SubprocessWorker = CommandWorker


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def safe_challenge_dir_name(value: str) -> str:
    """Map a platform challenge code onto one safe directory name."""
    text = "".join(
        character if character.isalnum() or character in "-_." else "_"
        for character in str(value or "challenge"))
    return text.strip("._") or "challenge"


_OUTCOME_BY_REPORT_STATUS = {
    REPORT_SOLVED: "completed",
    REPORT_PROGRESS: "completed",
    REPORT_NO_PROGRESS: "failed",
    REPORT_STUCK: "failed",
    REPORT_ERROR: "failed",
}


def _synthesize_receipt(task: WorkerTask, *, status: str, commands: Sequence[str],
                        elapsed: float, summary: str,
                        timed_out: bool) -> dict[str, Any]:
    """Build a v1 receipt when a worker process does not write one.

    Only observed counters are filled. ``input_tokens`` stays None because the
    worker does not know its cumulative model usage; the supervisor treats a
    None counter as unknown instead of zero.
    """
    grant = task.grant if isinstance(task.grant, Mapping) else {}
    receipt = SubtaskReceipt(
        contract_version=SUBTASK_CONTRACT_VERSION,
        child_id=task.worker_id,
        parent_id=str(grant.get("parent_id") or DEFAULT_PARENT_ID),
        run_id=f"ctf:{task.challenge_code}:{task.intent_id}",
        outcome="timed_out" if timed_out
        else _OUTCOME_BY_REPORT_STATUS.get(status, "failed"),
        reason="worker exceeded its wall-clock budget" if timed_out else "",
        summary=summary,
        result_ref=RESULT_FILE,
        usage=SubtaskUsage(
            tool_uses=len(commands),
            duration_ms=max(0, int(round(elapsed * 1000))),
            usage_complete=False),
        domain="ctf", domain_status=status)
    return receipt.to_dict()


def _coerce_report(item: Any, task: WorkerTask) -> WorkerReport | None:
    if isinstance(item, WorkerReport):
        report = item
    elif isinstance(item, Mapping):
        data = dict(item)
        data.setdefault("worker_id", task.worker_id)
        data.setdefault("challenge_code", task.challenge_code)
        data.setdefault("intent_id", task.intent_id)
        data.setdefault("status", REPORT_PROGRESS)
        data["facts"] = _normalized_facts(data.get("facts"), task)
        data["flags"] = _normalized_flags(data.get("flags"))
        try:
            report = WorkerReport(**data)
        except (TypeError, ValueError):
            return None
    else:
        return None
    return WorkerReport(
        worker_id=task.worker_id, challenge_code=task.challenge_code,
        intent_id=task.intent_id, status=report.status, facts=report.facts,
        flags=report.flags, commands=report.commands,
        output_summary=report.output_summary,
        context_tokens=report.context_tokens,
        elapsed_seconds=report.elapsed_seconds,
        next_hypothesis=report.next_hypothesis, artifacts=report.artifacts,
        receipt=report.receipt)


_FACT_FIELDS = ("fact_id", "challenge_code", "kind", "statement",
                "evidence_ref", "source_worker", "confidence", "created_at")


def _normalized_facts(values: Any, task: WorkerTask) -> list[dict[str, Any]]:
    facts: list[dict[str, Any]] = []
    for index, item in enumerate(values if isinstance(values, list) else []):
        if not isinstance(item, Mapping):
            continue
        data = {key: item[key] for key in _FACT_FIELDS if key in item}
        statement = str(data.get("statement") or "").strip()
        if not statement:
            continue
        data["statement"] = statement
        data.setdefault("challenge_code", task.challenge_code)
        data.setdefault("source_worker", task.worker_id)
        data.setdefault("kind", "confirmed")
        if not data.get("fact_id"):
            digest = hashlib.sha256(
                f"{task.worker_id}\0{task.intent_id}\0{index}\0{statement}"
                .encode("utf-8", "replace")).hexdigest()[:12]
            data["fact_id"] = f"worker:{task.worker_id}:{digest}"
        facts.append(data)
    return facts


def _normalized_flags(values: Any) -> list[dict[str, str]]:
    flags: list[dict[str, str]] = []
    for item in values if isinstance(values, list) else []:
        if isinstance(item, str):
            if item.strip():
                flags.append({"value": item.strip()})
            continue
        if not isinstance(item, Mapping):
            continue
        value = str(item.get("value") or item.get("flag") or "").strip()
        if not value:
            continue
        flags.append({
            "value": value,
            "question_id": str(item.get("question_id") or item.get("unique_code") or ""),
            "evidence_ref": str(item.get("evidence_ref") or item.get("evidence") or ""),
            "source_call_id": str(item.get("source_call_id") or item.get("call_id") or ""),
        })
    return flags


def _prepare_work_dir(work_dir: Path, task: WorkerTask) -> None:
    _write_json(work_dir / "task.json", task.to_dict())
    _write_json(work_dir / CHALLENGE_FILE, dict(task.challenge or {}))
    if task.dossier is not None:
        _write_json(work_dir / "dossier.json", dict(task.dossier))
    if task.fresh:
        # Preserve the previous worker's durable state under its intent id.
        # Leaving runtime_state.json in place would let champion_agent resume
        # the old conversation instead of starting the replacement's task.
        _archive_worker_state(work_dir, task.intent_id)
        for name in (FLAGS_FILE, RESULT_FILE):
            try:
                (work_dir / name).unlink()
            except FileNotFoundError:
                pass


def _archive_worker_state(work_dir: Path, intent_id: str) -> None:
    """Move the previous worker's durable state into history/<intent_id>/.

    The CTF journal is archived with the checkpoint and blackboard. Leaving
    ``runtime.sqlite3`` behind makes the replacement worker fail its session
    identity check before it runs a single tool.
    """
    sources = [
        work_dir / RUNTIME_STATE_FILE,
        work_dir / BLACKBOARD_FILE,
        work_dir / JOURNAL_FILE,
        work_dir / JOURNAL_WAL_FILE,
        work_dir / JOURNAL_SHM_FILE,
        work_dir / JOURNAL_ROLLBACK_FILE,
        work_dir / JOURNAL_LEASES_DIR,
    ]
    journal = work_dir / JOURNAL_FILE
    if journal.exists():
        checkpoint_sqlite(journal)
    existing = [path for path in sources if path.exists()]
    if not existing:
        return
    history = (work_dir / HISTORY_DIR
               / safe_challenge_dir_name(intent_id or "unknown"))
    history.mkdir(parents=True, exist_ok=True)
    for source in existing:
        target = _unique_archive_path(history, source.name)
        for attempt in range(5):
            try:
                source.replace(target)
                break
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))


def _unique_archive_path(directory: Path, name: str) -> Path:
    target = directory / name
    if not target.exists():
        return target
    stem, suffix = Path(name).stem, Path(name).suffix
    for index in range(1, 1000):
        candidate = directory / f"{stem}.{index}{suffix}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}.{time.time_ns()}{suffix}"


def _write_json(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    temporary.replace(path)


_read_json = partial(read_json_file, max_bytes=MAX_STRUCTURED_FILE)


def _read_flags(work_dir: Path, result: Mapping[str, Any]) -> list[FlagCandidate]:
    raw: Any = _read_json(work_dir / FLAGS_FILE)
    if isinstance(raw, Mapping):
        raw = raw.get("flags")
    values: list[Any] = list(raw) if isinstance(raw, list) else []
    extra = result.get("flags")
    if isinstance(extra, list):
        values.extend(extra)
    candidates: list[FlagCandidate] = []
    for item in values:
        if isinstance(item, str):
            if item.strip():
                candidates.append(FlagCandidate(value=item.strip()))
            continue
        if not isinstance(item, Mapping):
            continue
        value = str(item.get("value") or item.get("flag") or "").strip()
        if not value:
            continue
        candidates.append(FlagCandidate(
            value=value,
            question_id=str(item.get("question_id") or item.get("unique_code") or ""),
            evidence_ref=str(item.get("evidence_ref") or item.get("evidence") or ""),
            source_call_id=str(item.get("source_call_id") or item.get("call_id") or "")))
    return candidates


def _report_facts(result: Mapping[str, Any], task: WorkerTask) -> list[Fact]:
    values = result.get("facts")
    facts: list[Fact] = []
    for index, item in enumerate(values if isinstance(values, list) else []):
        if not isinstance(item, Mapping):
            continue
        data = {key: item[key] for key in _FACT_FIELDS if key in item}
        statement = str(data.get("statement") or "").strip()
        if not statement:
            continue
        data["statement"] = statement
        data.setdefault("challenge_code", task.challenge_code)
        data.setdefault("source_worker", task.worker_id)
        data.setdefault("kind", "confirmed")
        digest = hashlib.sha256(
            f"{task.worker_id}\0{task.intent_id}\0{index}\0{statement}"
            .encode("utf-8", "replace")).hexdigest()[:12]
        data.setdefault("fact_id", f"worker:{task.worker_id}:{digest}")
        try:
            facts.append(Fact(**data))
        except (TypeError, ValueError):
            continue
    return facts


def _commands(result: Mapping[str, Any]) -> list[str]:
    values = result.get("commands")
    if not isinstance(values, list):
        return []
    return [str(value) for value in values if str(value or "").strip()]


def _artifacts(work_dir: Path, result: Mapping[str, Any]) -> set[str]:
    artifacts: set[str] = set()
    values = result.get("artifacts")
    for item in values if isinstance(values, list) else []:
        text = str(item or "").strip()
        if text:
            artifacts.add(text)
    try:
        entries = sorted(work_dir.iterdir())
    except OSError:
        return artifacts
    for path in entries[:100]:
        if not path.is_file() or path.name.startswith("."):
            continue
        artifacts.add(path.name)
        artifacts.add(path.as_posix())
    return artifacts


__all__ = [
    "BLACKBOARD_FILE", "CHALLENGE_FILE", "CommandWorker", "CommandWorkerHandle",
    "FakeWorker", "FakeWorkerHandle", "FLAGS_FILE", "HISTORY_DIR",
    "JOURNAL_FILE", "JOURNAL_LEASES_DIR", "JOURNAL_ROLLBACK_FILE",
    "JOURNAL_SHM_FILE", "JOURNAL_WAL_FILE", "LOG_FILE",
    "NOTES_FILE", "RESULT_FILE", "RUNTIME_STATE_FILE", "SubprocessWorker",
    "WorkerExecutor", "WorkerHandle", "WorkerTask", "WorkerTerminationError",
    "safe_challenge_dir_name",
]
