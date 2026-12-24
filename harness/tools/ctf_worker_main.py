"""Run one CTF challenge as a router worker with ``champion_agent``.

The router's ``CommandWorker`` starts this module in ``<work_dir>`` and reads
only ``result.json`` and ``flags.json``. This entry point builds the champion
task from the router's ``task.json`` (plus ``challenge.json`` and
``dossier.json`` when present), runs ``champion_agent.run_agent`` with the
Router-managed submission marker and non-secret token/base environment names,
then removes those credentials before import. Router-managed Workers receive
no platform credentials or platform documentation.

A flag is reported only when a recorded tool output or an on-disk artifact
contains the value. The excerpt is written to
``<work_dir>/evidence/<question_id>.txt`` and referenced from both structured
files. Submission depends on ``CTF_ROUTER_MANAGED_SUBMISSION``: when it is
``1``, the agent records candidates through ``record_answer`` and the router
submits them and keeps platform receipts; otherwise the agent uses the
platform documentation through available tools, while the router only records
candidates, synchronizes platform state, and manages containers.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import importlib
import inspect
import json
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_ROOT = REPO_ROOT / "harness" / "src"
for _path in (SOURCE_ROOT, REPO_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from oi_core.note_memory import append_tool_line
from ctf_worker_recovery import recover_persisted_facts

RESULT_FILE, FLAGS_FILE = "result.json", "flags.json"
TASK_FILE, CHALLENGE_FILE, DOSSIER_FILE = "task.json", "challenge.json", "dossier.json"
EVIDENCE_DIR = "evidence"
STATUS_SOLVED, STATUS_PROGRESS = "solved", "progress"
STATUS_NO_PROGRESS, STATUS_ERROR = "no_progress", "error"

# The import re-reads the repository .env with os.environ.setdefault. Keep a
# snapshot of only the platform settings explicitly authorized by the Router.
PLATFORM_ENV_KEYS = (
    "BENCHMARK_TOKEN", "CTFY_TOKEN", "CTFY_COMPETITION_ID",
    "CORTEX_AGENT_TOKEN", "CTFY_PLATFORM_URL",
    "CTFY_BASE_URL", "CORTEX_AGENT_URL", "BENCHMARK_BASE_URL", "PLATFORM_URL",
)
PLATFORM_ENV_MARKERS = (
    "BENCHMARK_", "CTFY_TOKEN", "CTFY_PLATFORM_", "CTFY_BASE_URL",
    "CTFY_COMPETITION_ID",
    "CORTEX_AGENT_", "PLATFORM_", "CTF_PLATFORM_",
)
PLATFORM_CONFIG_ENV_KEYS = (
    "CTF_PLATFORM_AUTHORIZED", "CTF_PLATFORM_API_STYLE",
    "CTF_PLATFORM_BASE_ENV", "CTF_PLATFORM_TOKEN_ENV",
    "CTF_PLATFORM_COMPETITION_ID", "CTF_PLATFORM_DOC",
)
PLATFORM_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
ERROR_STOP_REASONS = frozenset({
    "llm_error", "runtime_error", "runtime_journal_error",
    "runtime_journal_invalid", "runtime_state_invalid", "runtime_unavailable",
    "runtime_journal_unknown", "runtime_journal_busy", "budget_state_unknown",
    "runtime_deadline_unknown", "invalid_run_timeout",
    "model_token_budget_exceeded", "request_budget_exceeded",
    "context_window_exceeded", "deadline_exceeded", "needs_reconciliation",
})
CONTROL_FILES = frozenset({
    RESULT_FILE, FLAGS_FILE, TASK_FILE, CHALLENGE_FILE, DOSSIER_FILE,
})
CONTROL_PREFIXES = (RESULT_FILE, FLAGS_FILE)
MAX_STRUCTURED_FILE = 4 * 1024 * 1024
MAX_SCAN_FILE_BYTES = 1024 * 1024
MAX_SCANNED_FILES, MAX_SCANNED_BYTES = 200, 8 * 1024 * 1024
MAX_RECORDED_ENTRIES, MAX_RECORDED_OUTPUT = 64, 12_000
MAX_EXCERPT_RADIUS, MAX_SUMMARY = 1_500, 1_000
TIMEOUT_GRACE_SECONDS = 5.0


class WorkerTimeout(RuntimeError):
    """The wall-clock limit expired before ``run_agent`` returned."""

    def __init__(self, timeout: float):
        super().__init__(f"worker timed out after {timeout:.1f}s")
        self.timeout = float(timeout)


@dataclass(frozen=True)
class WorkerInputs:
    router_task: dict[str, Any]
    challenge_document: dict[str, Any]
    dossier: dict[str, Any]


@dataclass(frozen=True)
class ToolEntry:
    tool: str
    invocation: str
    output: str
    sequence: int


@dataclass(frozen=True)
class Evidence:
    source: str
    excerpt: str
    source_call_id: str
    command: str = ""


@dataclass(frozen=True)
class RunOutcome:
    result: dict[str, Any]
    recorder: "ToolRecorder"
    elapsed_seconds: float


# ----------------------------------------------------------------------
# inputs
# ----------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ctf_worker_main",
        description="Run one CTF challenge as a router worker.")
    parser.add_argument("--work-dir", default=".",
                        help="isolated worker directory (default: current directory)")
    parser.add_argument("--challenge", default="", help="challenge code override")
    parser.add_argument("--worker-id", default="", help="router worker id")
    parser.add_argument("--intent-id", default="", help="router intent id")
    parser.add_argument("--task-json", default="",
                        help=f"router task path (default: <work-dir>/{TASK_FILE})")
    parser.add_argument("--timeout", type=float, default=None,
                        help=("wall-clock seconds; default is the task's "
                              "budget_seconds; 0 disables the internal limit"))
    return parser


def load_inputs(work_dir: Path, task_path: Path) -> WorkerInputs:
    router_task = _read_json(task_path)
    if not isinstance(router_task, Mapping):
        raise ValueError(f"router task is missing or not an object: {task_path}")
    dossier: dict[str, Any] = {}
    embedded = router_task.get("dossier")
    if isinstance(embedded, Mapping):
        dossier.update(dict(embedded))
    dossier.update(_json_object(work_dir / DOSSIER_FILE))
    return WorkerInputs(dict(router_task), _json_object(work_dir / CHALLENGE_FILE), dossier)


def build_champion_task(inputs: WorkerInputs, *,
                        challenge_override: str = "") -> dict[str, Any]:
    fields = _challenge_fields(inputs)
    code = (str(challenge_override or "").strip() or _text(fields.get("id"))
            or _text(fields.get("code"))
            or _text(inputs.router_task.get("challenge_code")) or "challenge")
    flag_count = max(1, _positive_int(
        fields.get("flag_count") if fields.get("flag_count") is not None
        else inputs.router_task.get("flag_count"), 1))
    challenge = {
        "id": code, "name": _text(fields.get("name")) or code,
        "category": _text(fields.get("category")),
        "description": _text(fields.get("description")),
        "tags": _tags(fields.get("tags")),
        "difficulty": _text(fields.get("difficulty")),
        "points": _positive_int(fields.get("points"), 0), "flag_count": flag_count,
    }
    # The router task has no platform instance id. A stable local marker keeps
    # the target-service block in the champion prompt.
    mode = str(inputs.router_task.get("mode") or "").lower()
    scout = mode == "scout"
    local = mode in {"local", "offline"}
    target_instance = "" if scout or local else (
        _text(inputs.router_task.get("target_instance"))
        or _text(inputs.router_task.get("instance_id"))
        or _text(fields.get("target_instance")) or _text(fields.get("instance_id"))
        or f"router:{code}")
    return {
        "schema_version": 3,
        "run_mode": "scout" if scout else "local" if local else "instance",
        "challenge": challenge,
        "flag_count": flag_count,
        "questions": _questions(fields, inputs.router_task),
        "target_instance": target_instance,
        "attack_surface": ({} if scout or local
                           else _attack_surface(inputs, fields)),
        "scout": scout,
        "local_only": local,
        "router_mission": {
            "hypothesis": str(inputs.router_task.get("hypothesis") or "")[:1200],
            "technique": str(inputs.router_task.get("technique") or "")[:200],
        },
        "dossier": dict(inputs.dossier) if inputs.dossier else {},
    }


def _challenge_fields(inputs: WorkerInputs) -> dict[str, Any]:
    """Merge challenge metadata with explicit documents first."""
    merged: dict[str, Any] = {}
    sources: list[Mapping[str, Any]] = []
    document = inputs.challenge_document
    if document:
        nested = document.get("challenge")
        if isinstance(nested, Mapping):
            sources.append(nested)
        sources.append(document)
    nested = inputs.router_task.get("challenge")
    if isinstance(nested, Mapping):
        sources.append(nested)
    sources.extend((inputs.dossier, inputs.router_task))
    for source in sources:
        for key, value in source.items():
            if key != "challenge" and not _empty(value) and _empty(merged.get(key)):
                merged[key] = value
    return merged


def _questions(fields: Mapping[str, Any],
               router_task: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = fields.get("questions")
    if not isinstance(raw, list) or not raw:
        raw = router_task.get("questions")
    questions: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, Mapping):
            question_id = _text(item.get("id")) or _text(item.get("unique_code"))
            if not question_id:
                continue
            question = {"id": question_id,
                        "prompt": _text(item.get("prompt")) or _text(item.get("text"))}
            for key in ("mode", "choices", "answered_correctly", "attempts_remaining"):
                if key in item:
                    question[key] = item[key]
            questions.append(question)
        elif isinstance(item, str) and item.strip():
            questions.append({"id": item.strip(), "prompt": ""})
    return questions or [{"id": "flag", "prompt": "Submit the flag for this challenge."}]


def _attack_surface(inputs: WorkerInputs, fields: Mapping[str, Any]) -> dict[str, Any]:
    surface = inputs.router_task.get("attack_surface")
    if surface is None:
        surface = fields.get("attack_surface")
    if isinstance(surface, Mapping) and surface:
        return dict(surface)
    if isinstance(surface, (list, tuple)) and surface:
        return {"services": list(surface)}
    address = (inputs.router_task.get("container_addr")
               or inputs.dossier.get("container_addr") or fields.get("container_addr"))
    if _empty(address):
        return {}
    return dict(address) if isinstance(address, Mapping) else {"container_addr": address}


# ----------------------------------------------------------------------
# environment and import
# ----------------------------------------------------------------------
def prepare_environment(work_dir: Path, timeout: float | None = None,
                        mailbox: Mapping[str, Any] | None = None,
                        worker_id: str = "", *, worker_generation: str = "",
                        authorized_platform_env: Mapping[str, str] | None = None
                        ) -> None:
    purge_platform_environment(authorized_platform_env)
    os.environ["CTFY_WORK_DIR"] = str(work_dir)
    os.environ["CHAMPION_RUNTIME"] = "core"
    # A routed solve keeps the same worker until the challenge is solved;
    # the turn cap would stop it long before a real attempt finishes.
    os.environ["CHAMPION_MAX_TURNS"] = "0"
    os.environ["CTFY_WORKER_MODE"] = "1"
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PYTHONUTF8"] = "1"
    _set_mailbox_environment(mailbox)
    if str(worker_id or "").strip():
        os.environ["CTF_WORKER_ID"] = str(worker_id).strip()
    else:
        os.environ.pop("CTF_WORKER_ID", None)
    if worker_generation:
        os.environ["CTF_WORKER_GENERATION"] = worker_generation
    else:
        os.environ.pop("CTF_WORKER_GENERATION", None)
    if timeout and timeout > 0:
        internal = max(1.0, round(float(timeout) - TIMEOUT_GRACE_SECONDS, 3))
        # This env is not part of the champion task fingerprint, so a budget
        # extension does not invalidate an existing runtime checkpoint.
        os.environ["CHAMPION_RUN_TIMEOUT_SECONDS"] = str(internal)
    # LLM_* and CHAMPION_CONTEXT_WINDOW_TOKENS are intentionally preserved.


def _set_mailbox_environment(mailbox: Mapping[str, Any] | None) -> None:
    """Point the worker runtime at its router mailbox, when one was assigned."""
    path = ident = ""
    if isinstance(mailbox, Mapping):
        path = str(mailbox.get("path") or "").strip()
        ident = str(mailbox.get("id") or "").strip()
    if path and ident:
        os.environ["CTF_MAILBOX_DB"] = path
        os.environ["CTF_MAILBOX_ID"] = ident
    else:
        os.environ.pop("CTF_MAILBOX_DB", None)
        os.environ.pop("CTF_MAILBOX_ID", None)


def authorized_platform_environment(
        source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Retain only credential variable names needed for managed-mode purging."""
    environment = os.environ if source is None else source
    if environment.get("CTF_ROUTER_MANAGED_SUBMISSION") != "1":
        return {}
    return {
        setting: value for setting in
        ("CTF_PLATFORM_TOKEN_ENV", "CTF_PLATFORM_BASE_ENV")
        if (value := str(environment.get(setting) or "").strip())
        and PLATFORM_ENV_NAME_RE.fullmatch(value)
    }


def _platform_secret_values(
        source: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Snapshot platform token values for redaction before environment purge."""
    environment = os.environ if source is None else source
    names = {"BENCHMARK_TOKEN", "CTFY_TOKEN", "CORTEX_AGENT_TOKEN"}
    configured = str(environment.get("CTF_PLATFORM_TOKEN_ENV") or "").strip()
    if PLATFORM_ENV_NAME_RE.fullmatch(configured):
        names.add(configured)
    values: list[str] = []
    for key, raw in environment.items():
        upper = str(key).upper()
        is_named_secret = upper in {name.upper() for name in names}
        is_platform_secret = (
            _is_platform_environment_key(key)
            and any(marker in upper for marker in (
                "TOKEN", "SECRET", "PASSWORD", "PASSWD", "KEY", "COOKIE",
                "CREDENTIAL",
            ))
        )
        if not (is_named_secret or is_platform_secret):
            continue
        value = str(raw or "")
        if len(value) >= 4 and value not in values:
            values.append(value)
    return tuple(values)


def _compose_redactor(
        redact: Callable[[Any], Any] | None,
        secrets: list[str],
) -> Callable[[Any], str]:
    """Remove captured secrets before applying the optional champion redactor."""
    def scrub(value: Any) -> str:
        text = str(value)
        for secret in tuple(secrets):
            text = text.replace(secret, "[REDACTED]")
        if callable(redact):
            try:
                redacted = redact(text)
            except Exception:
                return "[redaction failed]"
            if redacted is None:
                return "[redaction failed]"
            text = str(redacted)
        return text
    return scrub


def _is_platform_environment_key(key: str) -> bool:
    upper = str(key).upper()
    return ((upper.startswith("CTF_ROUTER_")
             and upper != "CTF_ROUTER_MANAGED_SUBMISSION")
            or key in PLATFORM_ENV_KEYS or any(
        marker in upper for marker in PLATFORM_ENV_MARKERS))


def purge_platform_environment(
        authorized_platform_env: Mapping[str, str] | None = None) -> None:
    names = set()
    configured = (dict(authorized_platform_env)
                  if isinstance(authorized_platform_env, Mapping) else {})
    if os.environ.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1":
        configured.update(authorized_platform_environment())
    for setting in ("CTF_PLATFORM_TOKEN_ENV", "CTF_PLATFORM_BASE_ENV"):
        value = str(configured.get(setting) or "").strip()
        if PLATFORM_ENV_NAME_RE.fullmatch(value):
            names.add(value.upper())
    for key in list(os.environ):
        if (_is_platform_environment_key(key)
                or key.upper() in names):
            os.environ.pop(key, None)


def import_champion_agent(
        authorized_platform_env: Mapping[str, str] | None = None,
        *,
        secret_sink: Callable[[tuple[str, ...]], None] | None = None):
    authorized = (authorized_platform_environment()
                  if authorized_platform_env is None
                  else dict(authorized_platform_env))
    purge_platform_environment(authorized)
    try:
        return importlib.import_module("adapters.ctf.champion_agent")
    finally:
        if callable(secret_sink):
            secret_sink(_platform_secret_values())
        purge_platform_environment(authorized)


# ----------------------------------------------------------------------
# execution
# ----------------------------------------------------------------------
class ToolRecorder:
    """Record champion tool invocations without changing their results."""

    RECORDED_TOOLS = ("run_bash", "read_file", "browser")

    def __init__(self, redact: Callable[[str], Any] | None = None,
                 work_dir: str | Path | None = None):
        self._redact = redact if callable(redact) else None
        self._workspace = Path(work_dir) if work_dir is not None else None
        self._entries: list[ToolEntry] = []
        self._originals: dict[str, Callable[..., Any]] = {}
        self._lock, self._sequence = threading.Lock(), 0

    def install(self, module: Any) -> None:
        for name in self.RECORDED_TOOLS:
            original = getattr(module, name, None)
            if name in self._originals or not callable(original):
                continue
            self._originals[name] = original
            setattr(module, name, self._wrap(name, original))

    def uninstall(self, module: Any) -> None:
        for name, original in self._originals.items():
            try:
                setattr(module, name, original)
            except Exception:
                pass
        self._originals.clear()

    def _wrap(self, name: str, original: Callable[..., Any]):
        @functools.wraps(original)
        def wrapper(*args, **kwargs):
            output = original(*args, **kwargs)
            self._record(name, args, kwargs, output)
            return output
        return wrapper

    def _record(self, name: str, args: tuple, kwargs: dict, output: Any) -> None:
        if not isinstance(output, str) or not output:
            return
        text = _safe_redact(output, self._redact)
        with self._lock:
            self._sequence += 1
            invocation = _safe_redact(
                _invocation_text(name, args, kwargs), self._redact)
            self._entries.append(ToolEntry(
                name, invocation, text[:MAX_RECORDED_OUTPUT], self._sequence))
            del self._entries[:-MAX_RECORDED_ENTRIES]
            if self._workspace is not None:
                status = "error" if text.startswith("Error:") else "completed"
                try:
                    append_tool_line(
                        self._workspace, tool=name, command=invocation,
                        output=text[:400], status=status)
                except OSError:
                    pass

    @property
    def commands(self) -> list[str]:
        with self._lock:
            return [entry.invocation for entry in self._entries
                    if entry.tool == "run_bash"]

    def match(self, needle: str) -> ToolEntry | None:
        if not needle:
            return None
        with self._lock:
            entries = list(reversed(self._entries))
        return next((entry for entry in entries if needle in entry.output), None)


def run_champion(champion: Any, task: dict[str, Any],
                 timeout: float | None, work_dir: str | Path | None = None,
                 *, redact: Callable[[Any], Any] | None = None,
                 ) -> RunOutcome:
    effective_redact = (
        redact if callable(redact) else getattr(champion, "redact", None)
    )
    recorder = ToolRecorder(effective_redact, work_dir=work_dir)
    cancel_event, box = threading.Event(), {}

    def target() -> None:
        try:
            box["result"] = _invoke_run_agent(champion, task, cancel_event)
        except BaseException as exc:  # re-raised on the calling thread
            box["error"] = exc

    recorder.install(champion)
    started = time.monotonic()
    try:
        thread = threading.Thread(target=target, name="champion-run", daemon=True)
        thread.start()
        thread.join(timeout if timeout and timeout > 0 else None)
        if thread.is_alive():
            cancel_event.set()
            raise WorkerTimeout(float(timeout))
    finally:
        recorder.uninstall(champion)
    elapsed = time.monotonic() - started
    error = box.get("error")
    if error is not None:
        raise error
    result = box.get("result")
    if not isinstance(result, Mapping):
        raise ValueError("champion_agent.run_agent did not return an object")
    return RunOutcome(dict(result), recorder, elapsed)


def _invoke_run_agent(champion: Any, task: dict[str, Any],
                      cancel_event: threading.Event) -> Any:
    runner = getattr(champion, "run_agent", None)
    if not callable(runner):
        raise RuntimeError("champion_agent.run_agent is unavailable")
    try:
        parameters = inspect.signature(runner).parameters
    except (TypeError, ValueError):
        parameters = {}
    if "cancel_event" in parameters:
        return runner(task, cancel_event=cancel_event)
    return runner(task)


# ----------------------------------------------------------------------
# result conversion
# ----------------------------------------------------------------------
def build_result_document(outcome: RunOutcome, task: Mapping[str, Any],
                          work_dir: Path, champion: Any, *, worker_id: str = "",
                          intent_id: str = "",
                          redact: Callable[[Any], Any] | None = None
                          ) -> dict[str, Any]:
    run = outcome.result
    answers = _normalized_answers(run.get("answers"))
    question_ids = [str(item["id"]) for item in task.get("questions", [])
                    if isinstance(item, Mapping) and item.get("id")]
    effective_redact = (
        redact if callable(redact) else getattr(champion, "redact", None)
    )
    flags: list[dict[str, str]] = []
    facts: list[dict[str, str]] = []
    artifacts = {RESULT_FILE, FLAGS_FILE}
    used_paths: set[str] = set()
    skipped = 0
    for question_id, value in answers.items():
        evidence = _find_evidence(outcome.recorder, work_dir, value)
        if evidence is None:
            skipped += 1
            continue
        evidence = _redacted_evidence(evidence, effective_redact)
        safe_question_id = _safe_redact(question_id, effective_redact)
        safe_value = _safe_redact(value, effective_redact)
        reference = _write_evidence(
            work_dir, safe_question_id, safe_value, evidence, used_paths)
        artifacts.add(reference)
        source_call_id = ":".join(filter(None, (
            worker_id, intent_id,
            _safe_redact(evidence.source_call_id, effective_redact))))
        flags.append({"value": safe_value, "question_id": safe_question_id,
                      "evidence_ref": reference, "source_call_id": source_call_id})
        facts.append({"kind": "flag_candidate", "statement": safe_value,
                      "evidence_ref": reference})
    hypothesis = _safe_redact(
        run.get("next_hypothesis") or "", effective_redact)[:500]
    status = _status_for(run, answers, question_ids, flags)
    if status == STATUS_ERROR:
        recovered_facts, recovered_hypothesis = recover_persisted_facts(
            work_dir,
            redact=lambda value: _safe_redact(value, effective_redact))
        facts.extend(recovered_facts)
        artifacts.update(_artifact_references(facts, work_dir))
        if not hypothesis:
            hypothesis = recovered_hypothesis
    if (task.get("scout") and hypothesis
            and not any(item.get("kind") == "open_question"
                        and item.get("statement") == hypothesis
                        for item in facts)):
        facts.append({"kind": "open_question", "statement": hypothesis})
    return {
        "status": status,
        "flags": flags, "facts": facts,
        "commands": [_safe_redact(item, effective_redact)
                     for item in outcome.recorder.commands[-40:]],
        "output_summary": _safe_redact(
            _summary(run, answers, flags, skipped,
                     outcome.elapsed_seconds), effective_redact)[:MAX_SUMMARY],
        "context_tokens": _positive_int(run.get("input_tokens"), 0),
        "elapsed_seconds": round(outcome.elapsed_seconds, 3),
        "next_hypothesis": hypothesis,
        "artifacts": sorted(artifacts),
    }


def _status_for(run: Mapping[str, Any], answers: Mapping[str, str],
                question_ids: list[str], flags: list[dict[str, str]]) -> str:
    stop_reason = str(run.get("stop_reason") or "").strip().lower()
    if stop_reason in ERROR_STOP_REASONS:
        return STATUS_ERROR
    if os.environ.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1":
        if (stop_reason == "done" or run.get("fully_solved") is True
                or answers or flags or run.get("solved")):
            return STATUS_PROGRESS
        return STATUS_NO_PROGRESS
    if run.get("fully_solved") is True or stop_reason == "done":
        return STATUS_SOLVED
    # A question counts as answered only when its candidate passed the evidence
    # gate; the router still verifies every candidate itself.
    reported = {flag["question_id"] for flag in flags}
    if question_ids and all(item in reported for item in question_ids):
        return STATUS_SOLVED
    if answers or flags or run.get("solved"):
        return STATUS_PROGRESS
    return STATUS_NO_PROGRESS


def _summary(run: Mapping[str, Any], answers: Mapping[str, str],
             flags: list[dict[str, str]], skipped: int, elapsed: float) -> str:
    parts = [f"stop_reason={str(run.get('stop_reason') or 'unknown')}",
             f"answers={len(answers)}", f"flag_candidates={len(flags)}",
             f"turns={_positive_int(run.get('turns'), 0)}",
             f"tool_calls={_positive_int(run.get('tool_calls_made'), 0)}",
             f"elapsed={elapsed:.1f}s"]
    if skipped:
        parts.append(f"skipped_without_evidence={skipped}")
    return "; ".join(parts)


def _normalized_answers(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    answers: dict[str, str] = {}
    for key, item in value.items():
        question_id, text = str(key or "").strip(), _answer_text(item)
        if question_id and text:
            answers[question_id] = text
    return answers


def _answer_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    return ""


# ----------------------------------------------------------------------
# evidence
# ----------------------------------------------------------------------
def _find_evidence(recorder: ToolRecorder, work_dir: Path, value: str) -> Evidence | None:
    candidates = [value] + ([part for part in value.split(",") if part]
                            if "," in value else [])
    for needle in candidates:
        entry = recorder.match(needle)
        if entry is not None:
            return Evidence(f"tool:{entry.tool}", _excerpt(entry.output, needle),
                            f"{entry.tool}:{entry.sequence}", entry.invocation)
    for path, text in _iter_text_files(work_dir):
        needle = next((item for item in candidates if item in text), None)
        if needle is not None:
            relative = path.relative_to(work_dir).as_posix()
            return Evidence(f"file:{relative}", _excerpt(text, needle),
                            f"file:{relative}")
    return None


def _iter_text_files(work_dir: Path):
    scanned = total = 0
    try:
        paths = sorted(work_dir.rglob("*"))
    except OSError:
        return
    for path in paths:
        if scanned >= MAX_SCANNED_FILES or total >= MAX_SCANNED_BYTES:
            break
        try:
            relative = path.relative_to(work_dir)
            parts = relative.parts
            if not parts or not path.is_file() or parts[0] == EVIDENCE_DIR:
                continue
            if any(part.startswith(".") or part == "__pycache__" for part in parts):
                continue
            if len(parts) == 1 and (path.name in CONTROL_FILES
                                    or path.name.startswith(CONTROL_PREFIXES)):
                continue
            size = path.stat().st_size
        except OSError:
            continue
        if size <= 0 or size > MAX_SCAN_FILE_BYTES:
            continue
        scanned, total = scanned + 1, total + size
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" not in raw[:4096]:
            yield path, raw.decode("utf-8", "replace")


def _excerpt(text: str, needle: str) -> str:
    index = text.find(needle)
    if index < 0:
        return text[:MAX_EXCERPT_RADIUS * 2]
    start = max(0, index - MAX_EXCERPT_RADIUS)
    end = min(len(text), index + len(needle) + MAX_EXCERPT_RADIUS)
    return (("..." if start > 0 else "") + text[start:end]
            + ("..." if end < len(text) else ""))


def _safe_redact(value: Any,
                 redact: Callable[[Any], Any] | None = None) -> str:
    text = str(value)
    token_env = str(os.environ.get("CTF_PLATFORM_TOKEN_ENV") or "").strip()
    token = os.environ.get(token_env, "") if token_env else ""
    if token:
        text = text.replace(str(token), "[REDACTED]")
    if callable(redact):
        try:
            text = str(redact(text))
        except Exception:
            return "[redaction failed]"
    return text


def _redacted_evidence(evidence: Evidence,
                       redact: Callable[[str], Any] | None) -> Evidence:
    return Evidence(
        _safe_redact(evidence.source, redact),
        _safe_redact(evidence.excerpt, redact),
        _safe_redact(evidence.source_call_id, redact),
        _safe_redact(evidence.command, redact) if evidence.command else "")


def _write_evidence(work_dir: Path, question_id: str, value: str,
                    evidence: Evidence, used: set[str]) -> str:
    (work_dir / EVIDENCE_DIR).mkdir(parents=True, exist_ok=True)
    safe = _safe_name(question_id)
    reference = f"{EVIDENCE_DIR}/{safe}.txt"
    if reference in used or (work_dir / reference).exists():
        digest = hashlib.sha256(question_id.encode("utf-8", "replace")).hexdigest()[:8]
        reference = f"{EVIDENCE_DIR}/{safe}-{digest}.txt"
    used.add(reference)
    lines = [f"question_id: {question_id}", f"value: {value}",
             f"source: {evidence.source}", f"source_call_id: {evidence.source_call_id}"]
    if evidence.command:
        lines.append(f"command: {evidence.command}")
    lines.extend(["", "excerpt:", evidence.excerpt])
    (work_dir / reference).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return reference


def _safe_name(value: str) -> str:
    text = "".join(character if character.isalnum() or character in "-_."
                   else "_" for character in str(value or "flag"))
    return text.strip("._") or "flag"


def _invocation_text(name: str, args: tuple, kwargs: Mapping[str, Any]) -> str:
    if name == "run_bash":
        return str((args[0] if args else kwargs.get("command", "")) or "")[:500]
    if name == "read_file":
        return str((args[0] if args else kwargs.get("path", "")) or "")[:500]
    if name == "browser":
        action = args[0] if args else kwargs.get("action", "navigate")
        url = args[1] if len(args) > 1 else kwargs.get("url")
        return f"{action} {url or ''}".strip()[:500]
    return name


# ----------------------------------------------------------------------
# command line
# ----------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    authorized_platform_env = authorized_platform_environment()
    platform_secrets = list(_platform_secret_values())
    redact = _compose_redactor(None, platform_secrets)
    work_dir = _resolve_work_dir(args.work_dir)
    started = time.monotonic()
    champion: Any = None

    def remember_secrets(values: tuple[str, ...]) -> None:
        for value in values:
            if value and value not in platform_secrets:
                platform_secrets.append(value)

    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        task_path = _resolve_task_path(work_dir, args.task_json)
        inputs = load_inputs(work_dir, task_path)
        timeout = resolve_timeout(args.timeout, inputs.router_task)
        prepare_environment(
            work_dir, timeout, inputs.router_task.get("mailbox"),
            worker_id=(args.worker_id
                       or str(inputs.router_task.get("worker_id") or "")),
            worker_generation=_text(inputs.router_task.get("worker_generation")),
            authorized_platform_env=authorized_platform_env)
        champion = import_champion_agent(
            authorized_platform_env, secret_sink=remember_secrets)
        redact = _compose_redactor(
            getattr(champion, "redact", None), platform_secrets)
        task = build_champion_task(inputs, challenge_override=args.challenge)
        outcome = run_champion(
            champion, task, timeout, work_dir=work_dir, redact=redact)
        document = build_result_document(outcome, task, work_dir, champion,
                                         worker_id=args.worker_id,
                                         intent_id=args.intent_id,
                                         redact=redact)
        _write_json(work_dir / FLAGS_FILE, {"flags": document["flags"]})
        _write_json(work_dir / RESULT_FILE, document)
        return 0
    except KeyboardInterrupt:
        _write_failure(work_dir, "interrupted by keyboard", started, redact)
        return 130
    except WorkerTimeout as exc:
        _write_failure(work_dir, str(exc), started, redact)
        return 124
    except BaseException as exc:
        _write_failure(work_dir, _error_text(exc), started, redact)
        return 1


def _resolve_work_dir(raw: str) -> Path:
    """Resolve --work-dir against cwd, falling back to the process cwd.

    ``CommandWorker`` runs the worker with ``cwd=work_dir`` but substitutes
    ``{work_dir}`` with the router-relative path. Resolving that path again
    inside the worker would double it. When the process cwd already contains
    worker inputs, it is the work directory the router prepared.
    """
    path = Path(raw or ".").expanduser()
    if path.is_absolute():
        return path.resolve()
    candidate = (Path.cwd() / path).resolve()
    if _has_worker_inputs(candidate):
        return candidate
    current = Path.cwd().resolve()
    if current != REPO_ROOT and _has_worker_inputs(current):
        return current
    return candidate


def _has_worker_inputs(path: Path) -> bool:
    return any((path / name).is_file()
               for name in (TASK_FILE, CHALLENGE_FILE, DOSSIER_FILE))


def _resolve_task_path(work_dir: Path, raw: str) -> Path:
    """Resolve --task-json against the process cwd, then the work dir.

    ``CommandWorker`` substitutes {task_json} with ``Path(work_dir)/task.json``.
    When ``work_root`` is relative that string is relative to the router cwd,
    but this process already runs inside ``work_dir``. Falling back to the
    local task.json keeps the generated command usable.
    """
    if not raw:
        return work_dir / TASK_FILE
    path = Path(raw)
    if path.is_absolute():
        return path
    direct = Path.cwd() / path
    if direct.is_file():
        return direct
    local = work_dir / path
    if local.is_file():
        return local
    default = work_dir / TASK_FILE
    return default if default.is_file() else local


def resolve_timeout(requested: float | None,
                    router_task: Mapping[str, Any]) -> float:
    if requested is not None:
        return float(requested) if requested > 0 else 0.0
    override = _positive_int(router_task.get("timeout_seconds"), 0)
    if override > 0:
        return float(override)
    # Zero declares that the router did not cap this run.
    return float(_positive_int(router_task.get("budget_seconds"), 0))


def _write_failure(work_dir: Path, summary: str, started: float,
                   redact: Callable[[Any], Any] | None = None) -> None:
    facts, hypothesis = recover_persisted_facts(
        work_dir, redact=lambda value: _safe_redact(value, redact))
    artifacts = {RESULT_FILE}
    artifacts.update(_artifact_references(facts, work_dir))
    document = {"status": STATUS_ERROR, "flags": [], "facts": facts, "commands": [],
                "output_summary": _safe_redact(summary, redact)[:MAX_SUMMARY],
                "context_tokens": 0,
                "elapsed_seconds": round(max(0.0, time.monotonic() - started), 3),
                "next_hypothesis": hypothesis, "artifacts": sorted(artifacts)}
    try:
        _write_json(work_dir / RESULT_FILE, document)
    except OSError:
        pass


def _artifact_references(facts: list[dict[str, str]],
                         work_dir: Path) -> set[str]:
    artifacts: set[str] = set()
    root = work_dir.resolve()
    for fact in facts:
        reference = str(fact.get("evidence_ref") or "")
        if not reference.startswith("file:"):
            continue
        raw = reference[5:].split("#", 1)[0]
        if not raw:
            continue
        relative = Path(raw)
        if relative.is_absolute():
            continue
        try:
            candidate = (root / relative).resolve()
            candidate.relative_to(root)
        except (OSError, ValueError):
            continue
        if candidate.is_file():
            artifacts.add(candidate.relative_to(root).as_posix())
    return artifacts


def _error_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}".strip() or "worker failed"


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
def _read_json(path: Path) -> Any:
    try:
        if not path.is_file() or path.stat().st_size > MAX_STRUCTURED_FILE:
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _json_object(path: Path) -> dict[str, Any]:
    value = _read_json(path)
    return dict(value) if isinstance(value, Mapping) else {}


def _write_json(path: Path, value: Any) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    temporary.replace(path)


def _text(value: Any) -> str:
    if value is None or isinstance(value, (Mapping, list, tuple, set)):
        return ""
    return str(value).strip()


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


if __name__ == "__main__":
    raise SystemExit(main())
