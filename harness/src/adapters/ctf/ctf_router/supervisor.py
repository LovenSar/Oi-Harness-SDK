"""Router main loop: sync, fill, poll, decide, verify, close, and hand off.

The supervisor is the only component allowed to call platform lifecycle
endpoints. Ordering rules:

- acquire a lease before ``platform.start``; a failed start releases it;
- at most ``active_slots`` challenges hold remote leases; local Worker
  capacity is independent of this platform limit;
- one challenge has at most one active worker;
- solved, closed, or parked challenges are closed on the platform and refill
  in the same tick;
- workers may report ``stuck`` or ``solved``, but only a router decision and a
  platform receipt move a challenge to a terminal state.

Every transition is recorded on the board so a restarted router can recover
leases without repeating start, close, or submit calls.
"""
from __future__ import annotations

import json
import hashlib
import math
import os
import re
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import Future, TimeoutError as FutureTimeout
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Mapping
from uuid import uuid4

from adapters.ctf.router_archiver import archive_solved_case, redact_case_text
from adapters.ctf.router_vpn import (
    VpnState, contains_hostname, ensure_vpn, reset_vpn_challenge,
    resolve_vpn_address, resolve_vpn_host, rewrite_wireguard_endpoint,
    teardown_vpn_tunnels, vpn_dns_server, vpn_pending,
)
from adapters.ctf.ctf_router.capacity import (
    CapacityDecision, resolve_worker_capacity,
)
from oi_core.scheduling.gate import is_due
from oi_core.scheduling.jobs import CronJob
from oi_core.tasks.protocol import (
    SUBTASK_CONTRACT_VERSION, SubtaskGrant, SubtaskLimits, SubtaskReceipt,
)

from adapters.ctf.ctf_router import stagnation
from adapters.ctf.ctf_router.board import RouterBoard, redact_event_payload
from adapters.ctf.ctf_router.contracts import (
    ACTION_ASSIGN, ACTION_CLOSE, ACTION_CONTINUE, ACTION_EXTEND, ACTION_HANDOFF,
    ACTION_PARK, ACTION_VERIFY, BoardError, CHALLENGE_CLOSED, CHALLENGE_LEASED,
    CHALLENGE_OPEN, CHALLENGE_PARKED, CHALLENGE_SOLVED, DEFAULT_INPUT_TOKEN_BUDGET,
    DuplicateIntentError, Intent, INTENT_ACTIVE, INTENT_SUPERSEDED,
    LeaseConflictError, LeaseLimitError, MAX_ACTIVE_LEASES,
    DEFAULT_WORKER_SLOTS, MAX_WORKER_SLOTS, PLATFORM_AUTHORITY_KINDS, REPORT_ERROR,
    REPORT_NO_PROGRESS, REPORT_PROGRESS,
    REPORT_SOLVED, REPORT_STUCK, RouterDecision, TERMINAL_CHALLENGE_STATUSES,
    WorkerReport,
)
from adapters.ctf.ctf_router.commander import (
    COMMANDER_ACTIONS, Commander, CommanderAdvice, CommanderError,
)
from adapters.ctf.ctf_router.reviewer import (
    ADVISORY_ACTIONS, EXECUTABLE_ACTIONS, REVIEWER_ACTIONS,
    Reviewer, ReviewerAdvice, ReviewerConfig,
)
from adapters.ctf.ctf_router.context import RouterContextCompressor
from adapters.ctf.ctf_router.handoff import HandoffViolation, build_dossier, validate_new_intent
from adapters.ctf.ctf_router.platform import (
    ERROR_AUTH, ERROR_CAPACITY, ERROR_DUPLICATE, ERROR_INVALID_STATE,
    ERROR_NETWORK, ERROR_PAUSED,
    ERROR_RATE_LIMIT, ERROR_TASK_FINISHED, ERROR_UNKNOWN, PlatformError,
)
from adapters.ctf.ctf_router.scheduler import Scheduler
from adapters.ctf.ctf_router.strategy import ChallengePlan, build_plan
from adapters.ctf.ctf_router.supervisor_support import (
    NOT_RUNNING_RE, add_artifacts, capacity_limit, challenge_metadata,
    close_recorded, container_maybe_running, handoff_intent_fields,
    handoff_recorded, lease_seconds, queue_report_flags, store_report_facts,
    process_is_alive, process_start_token,
)
from adapters.ctf.ctf_router.verifier import (
    FLAG_CORRECT_KIND, VERIFY_AUTH_ERROR, VERIFY_DUPLICATE, VERIFY_INVALID,
    VERIFY_PROTOCOL_ERROR, VERIFY_RETRYABLE, VERIFY_RETRY_EXHAUSTED,
    VERIFY_PLATFORM_ERROR, VERIFY_TASK_FINISHED, VERIFY_UNCONFIRMED,
    VERIFY_UNKNOWN, VERIFY_WRONG, FlagVerifier, VerificationResult,
)
from adapters.ctf.ctf_router.worker import (
    DEFAULT_PARENT_ID, WorkerHandle, WorkerTask, safe_challenge_dir_name,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
if _REPO_ROOT.name == "src" and _REPO_ROOT.parent.name == "harness":
    _REPO_ROOT = _REPO_ROOT.parent.parent
DEFAULT_TICK_SECONDS = 2.0
DEFAULT_STARTUP_GRACE_SECONDS = 30.0
DEFAULT_CAPACITY_BACKOFF_SECONDS = 10.0
TEMP_SUBMISSION_LEASE_TTL_SECONDS = 120.0
ROUTER_PROCESS_LEASE_TTL_SECONDS = 30.0
MAX_STORED_REPORTS = 50
MAX_TERMINAL_WORK_DIR_CHARS = 4096
MAX_TERMINAL_SUMMARY_BYTES = 32_768
MAX_TERMINAL_SUMMARY_ITEMS = 20
MAX_TERMINAL_SUMMARY_FIELDS = 32
MAX_TERMINAL_SUMMARY_DEPTH = 4
MAX_TERMINAL_TEXT_CHARS = 512
MAX_TERMINAL_COMMAND_CHARS = 1024
_TERMINAL_WORKER_STATES = frozenset(
    {"completed", "exited", "failed", "stopped"})
_TERMINAL_REASON_STATES = {
    "worker_exited": "exited",
    "poll_error": "failed",
    "task_finished": "stopped",
}
_TERMINAL_SUMMARY_LIMITS = {
    "name": 200,
    "category": 80,
    "description": 2000,
    "scenario": 600,
    "hypothesis": 600,
    "technique": 200,
    "last_summary": 800,
    "work_dir": MAX_TERMINAL_WORK_DIR_CHARS,
    "commands": MAX_TERMINAL_COMMAND_CHARS,
    "tools": 80,
    "facts": 500,
}
_SUBMISSION_INSTANCE_EVENT_CATEGORIES = frozenset({
    ERROR_AUTH, ERROR_CAPACITY, ERROR_DUPLICATE, ERROR_INVALID_STATE,
    ERROR_NETWORK, ERROR_PAUSED, ERROR_RATE_LIMIT, ERROR_TASK_FINISHED,
    ERROR_UNKNOWN, "start_failed", "close_failed", "close_unavailable",
    "instance_not_ready", "board_state_unavailable", "lease_release_failed",
})


def _terminal_text(value: Any, limit: int, default: str = "") -> str:
    """Return one bounded JSON-friendly text field."""
    if value is None:
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    if isinstance(value, (str, int, float, bool, os.PathLike)):
        text = str(value)
    else:
        return default
    if not text:
        return default
    return text[:limit].replace("\x00", "")


def _nonnegative_finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _context_token_count(value: Any) -> int:
    if (isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= 2**63 - 1):
        return 0
    return value


def _bounded_summary_value(
        value: Any, *, depth: int = 0, field: str = "") -> Any:
    """Bound nested Worker summary data before status or event writes."""
    if depth > MAX_TERMINAL_SUMMARY_DEPTH:
        return "[truncated]"
    if isinstance(value, str):
        limit = _TERMINAL_SUMMARY_LIMITS.get(field, MAX_TERMINAL_TEXT_CHARS)
        return value[:limit].replace("\x00", "")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if -(2**63) <= value <= 2**63 - 1:
            return value
        try:
            return str(value)[:128]
        except ValueError:
            return "[integer truncated]"
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, nested) in enumerate(value.items()):
            if index >= MAX_TERMINAL_SUMMARY_FIELDS:
                break
            if not isinstance(key, str):
                continue
            safe_key = key[:80].replace("\x00", "")
            result[safe_key] = _bounded_summary_value(
                nested, depth=depth + 1, field=safe_key)
        return result
    if isinstance(value, (list, tuple)):
        return [
            _bounded_summary_value(item, depth=depth + 1, field=field)
            for item in value[:MAX_TERMINAL_SUMMARY_ITEMS]
        ]
    return _terminal_text(value, MAX_TERMINAL_TEXT_CHARS)


def _terminal_base_summary(
        worker_id: str, fields: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "challenge_code": fields["challenge_code"],
        "worker_id": worker_id,
        "mode": fields["mode"],
        "intent_id": fields["intent_id"],
        "work_dir": fields["work_dir"],
    }


def _bounded_terminal_summary(
        value: Any, fallback: Mapping[str, Any]) -> dict[str, Any]:
    """Keep a terminal row serializable within a fixed summary byte budget."""
    combined = dict(fallback)
    if isinstance(value, Mapping):
        combined.update(value)
    candidate = _bounded_summary_value(
        combined)

    def encoded_size(item: Any) -> int | None:
        try:
            return len(json.dumps(
                item, ensure_ascii=False, allow_nan=False,
                separators=(",", ":")).encode("utf-8"))
        except (TypeError, ValueError, OverflowError, RecursionError):
            return None

    size = encoded_size(candidate)
    if size is not None and size <= MAX_TERMINAL_SUMMARY_BYTES:
        return candidate
    degraded = _bounded_summary_value(dict(fallback))
    size = encoded_size(degraded)
    if size is not None and size <= MAX_TERMINAL_SUMMARY_BYTES:
        return degraded
    base = fallback if isinstance(fallback, Mapping) else {}
    return {
        "worker_id": _terminal_text(base.get("worker_id"), 128),
        "challenge_code": _terminal_text(
            base.get("challenge_code"), 256),
        "work_dir": _terminal_text(
            base.get("work_dir"), MAX_TERMINAL_WORK_DIR_CHARS),
    }


def _safe_submission_event_category(value: Any, fallback: str) -> str:
    category = str(value or "")
    if category in _SUBMISSION_INSTANCE_EVENT_CATEGORIES:
        return category
    return fallback


# Phase 1 has no context compactor, so only extreme pressure forces a handoff.
CONTEXT_HANDOFF_RATIO = 0.95
# Aim below the historical median without ever handing out a tiny budget.
MIN_MEDIAN_TARGET_SECONDS = 30
MEDIAN_TARGET_RATIO = 0.8
# A platform listing may expose the team's solve time on the raw row behind
# ``challenge_metadata``. The router never fabricates one: without a positive
# value, median scoring is skipped and the counters stay unchanged.
PLATFORM_SOLVE_TIME_KEYS = (
    "solve_time_s", "my_solve_time_s", "my_team_solve_time_s",
    "solve_time_seconds",
)
MAX_WORKER_RESTARTS = 3
# The operator is the human in front of the console; their instruction
# outranks the commander's own plan.
OPERATOR_SENDER = "operator"
MAX_OPERATOR_DIRECTIVES = 5
MAX_OPERATOR_DIRECTIVE_CHARS = 600
REAUDIT_TICK_INTERVAL = 10
# A scout retry needs both a fresh angle and a cooldown for that worker and
# challenge. New facts can earn a small number of follow-up angles.
SCOUT_RETRY_SECONDS = 60.0
MAX_SCOUT_FOLLOWUP_ANGLES = 2
SCOUT_ANGLES = (
    "map the attack surface and enumerate input classes",
    "inspect attachments and static artifacts for reusable primitives",
    "match the description against known CTF techniques and cases",
    "draft a concrete solve path with verification checkpoints",
    "challenge assumptions and test alternative interpretations",
)
# Competition sessions are separated by short pauses. Probe the next session
# periodically without counting failed starts against every challenge.
COMPETITION_PAUSED_RETRY_SECONDS = 60.0
PARKED_RETRY_SECONDS = 90.0
START_FAILED_RETRY_SECONDS = 180.0
MAX_PARKED_RESUMES_PER_AUDIT = 3
# Container creation runs outside the tick. The future gets a small extra
# grace beyond the platform client's own start budget so a slow HTTP timeout
# cannot freeze polling, verification, or status updates.
PROVISION_TIMEOUT_SECONDS = 90.0
# An instant fake or cached start may complete before the first tick returns;
# wait only long enough to preserve that fast path.
PROVISION_FAST_PATH_SECONDS = 0.05
# The platform reports a ready instance as available. Some challenges expose
# no network address (local artifacts, checker-only tasks), so the address is
# a worker hint and never a readiness condition.
CONTAINER_READY_STATUSES = frozenset({"available", "running", "started"})
LOCAL_FIRST_CATEGORIES = frozenset({
    "reverse", "pwn", "crypto", "forensics", "stego", "misc",
})
_REMOTE_HINT_RE = re.compile(
    r"\b(?:connect|nc\s|listening|service|port|http|https|remote|instance|"
    r"host|server|vpn|socket|endpoint|url|api|exploit\s+remote)\b",
    re.IGNORECASE)
_LOCAL_HINT_RE = re.compile(
    r"\b(?:attachment|binary|offline|local|download|file|image|executable|"
    r"disassemble|decompile|source|archive|zip|tar|elf|flag\s+in)\b",
    re.IGNORECASE)
_PROMOTE_HINT_RE = re.compile(
    r"\b(?:connect|nc\s|listening|service|port|remote|instance|vpn|socket|"
    r"endpoint|url|https?://)\b",
    re.IGNORECASE)
def _redact_case_text(value: str) -> str:
    """Case cards record method, never a live flag value."""
    return redact_case_text(value)


class RouterSupervisor:
    """Single-process control plane for the CTF router."""

    def __init__(self, board: RouterBoard, scheduler: Scheduler, platform: Any,
                 verifier: FlagVerifier, worker_factory: Any, *,
                 tick_seconds: float = DEFAULT_TICK_SECONDS,
                 max_workers: int = DEFAULT_WORKER_SLOTS,
                 active_slots: int = MAX_ACTIVE_LEASES,
                 clock=time.time, sleep=time.sleep, work_root: str | Path = "work",
                 capacity_backoff_seconds: float = DEFAULT_CAPACITY_BACKOFF_SECONDS,
                 startup_grace_seconds: float = DEFAULT_STARTUP_GRACE_SECONDS,
                 worker_timeout_seconds: float | None = None,
                 status_path: str | Path | None = None,
                 keep_alive: bool = False,
                 commander: Commander | None = None,
                 commander_interval: float = 60.0,
                 reviewer: Reviewer | None = None,
                 reviewer_interval: float = 600.0,
                 mailbox: Any = None,
                 event_sink=None,
                 worker_capacity: CapacityDecision | None = None,
                 redaction_secrets: Iterable[str] = ()):
        max_workers = int(max_workers)
        active_slots = int(active_slots)
        auto_workers = max_workers <= 0
        if max_workers <= 0:
            worker_capacity = resolve_worker_capacity(0)
            max_workers = worker_capacity.effective
        elif worker_capacity is not None and worker_capacity.effective != max_workers:
            raise ValueError("worker_capacity effective count must match max_workers")
        if not 1 <= max_workers <= MAX_WORKER_SLOTS:
            raise ValueError(
                f"max_workers must be between 1 and {MAX_WORKER_SLOTS}")
        if not 1 <= active_slots <= MAX_ACTIVE_LEASES:
            raise ValueError(
                f"active_slots must be between 1 and {MAX_ACTIVE_LEASES}")
        dynamic_workers = bool(
            worker_capacity is not None and worker_capacity.source == "auto")
        if float(tick_seconds) <= 0:
            raise ValueError("tick_seconds must be positive")
        self.board, self.scheduler = board, scheduler
        self._router_process_pid = os.getpid()
        self._router_process_token = process_start_token(self._router_process_pid)
        if not self._router_process_token:
            raise BoardError("Router process identity could not be verified")
        self._router_process_owner = "router-{}-{}".format(
            self._router_process_pid,
            hashlib.sha256(self._router_process_token.encode("utf-8")).hexdigest()[:16])
        previous_owner = board.router_process_lease()
        expected_owner = None
        if (previous_owner is not None
                and previous_owner.get("owner_id") != self._router_process_owner):
            alive = process_is_alive(
                int(previous_owner.get("pid") or 0),
                str(previous_owner.get("process_token") or ""))
            if alive is not False:
                raise BoardError("another Router process is alive or cannot be checked")
            expected_owner = str(previous_owner.get("owner_id") or "")
        if not board.claim_router_process_lease(
                self._router_process_owner, self._router_process_pid,
                self._router_process_token, now=time.time(),
                lease_seconds=ROUTER_PROCESS_LEASE_TTL_SECONDS,
                expected_owner_id=expected_owner):
            raise BoardError("Router process lease is owned by another process")
        if auto_workers and hasattr(self.scheduler, "worker_slots"):
            self.scheduler.worker_slots = max_workers
        try:
            board.reconcile_verified_flags()
        except Exception:
            # A read-only or older board must not stop the router.
            pass
        self.platform, self.verifier = platform, verifier
        self._worker_factory = worker_factory
        self.tick_seconds, self.max_workers = float(tick_seconds), max_workers
        self.active_slots = active_slots
        self.dynamic_workers = dynamic_workers
        self.worker_capacity = worker_capacity
        self.work_root = Path(work_root)
        self._clock, self._sleep = clock, sleep
        self._event_sink = event_sink
        if isinstance(redaction_secrets, str):
            redaction_secrets = (redaction_secrets,)
        self._redaction_secrets = tuple(
            secret for secret in redaction_secrets
            if isinstance(secret, str) and secret)
        self._capacity_backoff_seconds = float(capacity_backoff_seconds)
        self._startup_grace_seconds = float(startup_grace_seconds)
        self.worker_timeout_seconds = (float(worker_timeout_seconds)
                                       if worker_timeout_seconds else 0.0)
        self.status_path = Path(status_path) if status_path else None
        self.keep_alive = bool(keep_alive)
        self.commander = commander
        self.commander_interval = max(0.0, float(commander_interval))
        # The reviewer runs on its own slow cadence and never shares the
        # commander's interval: a global audit every ten minutes is cheap, an
        # audit every tick is a token sink. ``CronJob`` + ``is_due`` is the
        # repository's scheduling primitive; ``next_run_at`` stays in memory,
        # so a restart simply audits once on the first tick.
        self.reviewer = reviewer
        self.reviewer_interval = max(0.0, float(reviewer_interval))
        self._last_reviewer_at = 0.0
        self._reviewer_job = CronJob(
            job_id="ctf-router-reviewer", kind="ctf.reviewer",
            interval_seconds=self.reviewer_interval, durable=False,
            next_run_at=0.0)
        self.mailbox = mailbox
        self._last_commander_at = 0.0
        # Operator instructions outrank the commander, so they are kept apart
        # from the worker notes and force an early commander call.
        self._operator_directives: list[dict[str, Any]] = []
        self._commander_due = False
        self._last_decisions: dict[str, tuple[str, str, str, str]] = {}
        self._started_wall = time.time()
        # Accumulated active time per worker. It keeps counting across tasks
        # and pauses only while the worker has no live handle.
        self._worker_work: dict[str, float] = {}
        self._worker_work_since: dict[str, float] = {}
        self._worker_work_flushed_at = 0.0
        try:
            self._worker_work = dict(self.board.worker_work_seconds())
        except Exception:
            # An older board without the worker_time table must still run.
            self._worker_work = {}
        self.worker_ids = [f"worker-{index + 1}" for index in range(self.max_workers)]
        self.metrics = {
            "started": 0, "closed": 0, "solved": 0, "handoff": 0, "stagnated": 0,
            "duplicate_intent": 0, "calls": 0, "input_tokens": 0,
            "cache_read_tokens": 0, "recovered": 0, "extends": 0,
            "submits": 0, "context_compressed": 0, "beat_median": 0,
            "missed_median": 0, "restart_limits": 0,
            "capacity_probes": 0, "orphans_reaped": 0,
            "scouts_started": 0, "scout_facts": 0, "reaudits": 0,
            "start_failures": 0, "resumed": 0,
            "preempted_for_submission": 0, "submission_starts": 0,
            "commander_calls": 0, "commander_failures": 0,
            "commander_decisions": 0, "directives": 0,
            "reviewer_calls": 0, "reviewer_failures": 0,
            "reviewer_reverified": 0, "reviewer_suggestions": 0,
            "reviewer_rejected": 0,
            "operator_directives": 0}
        self._target_seconds: dict[str, int] = {}
        self._median_checked: set[str] = set()
        self._median_recorded: set[str] = set()
        self._handles: dict[str, WorkerHandle] = {}
        self._last_workers: dict[str, dict[str, Any]] = {}
        self._worker_generations: dict[str, str] = {}
        self._scouts: dict[str, str] = {}
        self._scouted: set[str] = set()
        self._scout_started_at: dict[tuple[str, str], float] = {}
        self._scout_attempts: set[tuple[str, str, str]] = set()
        self._scout_unleased_attempts: Counter[str] = Counter()
        self._scout_output_credits: Counter[str] = Counter()
        self._scout_multiflag_stage: dict[str, tuple[int, int]] = {}
        self._handle_started_tick: dict[str, int] = {}
        self._reports: dict[str, list[WorkerReport]] = {}
        # Per-worker report counter. The board deduplicates usage by
        # ``usage_id``; keying it on a worker-local sequence keeps the id
        # stable when the challenge's report list is reset or trimmed.
        self._usage_seq: dict[str, int] = {}
        self._artifacts: dict[str, set[str]] = {}
        self._pending: dict[str, list[Any]] = {}
        self._progress_at: dict[str, float] = {}
        self._progress_base: dict[str, float] = {}
        self._progress_units: dict[str, int] = {}
        self._no_progress: dict[str, int] = {}
        self._context_tokens: dict[str, int] = {}
        self._last_report: dict[str, str] = {}
        self._last_correct: dict[str, int] = {}
        self._worker_elapsed: dict[str, float] = {}
        self._worker_failures: dict[str, int] = {}
        self._start_failures: dict[str, int] = {}
        self._start_retry_at: dict[str, float] = {}
        self._parked_at: dict[str, float] = {}
        self._parked_reason: dict[str, str] = {}
        self._restart_blocked: dict[str, bool] = {}
        self._force_fresh: set[str] = set()
        self._leases_started: dict[str, float] = {}
        self._fresh_leases: set[str] = set()
        self._closed_platform: set[str] = set()
        self._handoff_codes: set[str] = set()
        self._capacity_until = 0.0
        self._capacity_failures = 0
        self._halted_reason = ""
        self._task_finished = False
        self._sync_ok = False
        self._last_reaudit_tick = 0
        self._stop_requested = False
        self._finished = False
        self._ticks = 0
        self._provisioning: dict[str, Future] = {}
        self._provision_started: dict[str, float] = {}
        self._vpn = VpnState()
        self._vpn_ready = self._vpn.ready
        self._vpn_tunnels = self._vpn.tunnels
        self._vpn_failed = self._vpn.failed
        self._vpn_dns = self._vpn.dns
        self._vpn_config_hash = self._vpn.config_hash
        self._vpn_attempts = self._vpn.attempts
        self._dns_cache = self._vpn.dns_cache
        self._local_codes: set[str] = set()
        # A scout can discover a flag without a live instance. Remember that
        # challenge so the submission path may start a temporary instance
        # instead of deferring forever on container_not_ready.
        self._submission_recovery: set[str] = set()
        self._pending_submission_closes: dict[str, str] = {}
        self._local_cache: dict[str, str] = {}
        self._replay_codes = frozenset(
            part.strip() for part in
            os.environ.get("CTF_REPLAY_CODES", "").split(",")
            if part.strip())
        self._replay_done = self._replay_completed()
        self._replay_accepted: dict[str, set[str]] = {}
        self._replay_reset: set[str] = set()
        self._claimed_solved: set[str] = set()
        try:
            for event in self.board.events(kind="worker_claimed_solved"):
                claimed = str((event.get("payload") or {}).get(
                    "challenge_code") or "")
                if claimed:
                    self._claimed_solved.add(claimed)
        except Exception:
            pass
        self._plans: dict[str, ChallengePlan] = {}
        self._phases: dict[str, float] = {}
        self._phase = "starting"
        self._phase_started = time.time()
        self._context_compressor = RouterContextCompressor(self.board)
        self._dependency_cache: dict[str, tuple[str, ...]] = {}
        self._worker_updates: list[dict[str, Any]] = []
        self._command_state_history: list[dict[str, Any]] = []
        self._restore_terminal_workers()

    # ------------------------------------------------------------------
    # public loop
    # ------------------------------------------------------------------
    def tick(self) -> dict[str, Any]:
        self._renew_router_process_lease()
        self._ticks += 1
        # Tunnel installation and DNS probing are synchronous on Windows.
        # One setup per tick keeps the heartbeat well inside the watchdog's
        # stale window even when several instances start together.
        self._vpn_setup_budget = 1
        summary = {"tick": self._ticks, "synced": 0, "reports": 0, "verified": 0,
                   "decisions": 0, "closed": 0, "started": 0, "halted": ""}
        if self._halted_reason and self._finish_halted_tick(summary):
            return summary
        self._set_phase("sync")
        summary["synced"] = self.sync_challenges()
        self._resume_after_finish()
        if self._task_finished:
            self._stop_all_workers("task_finished")
        if self._finish_halted_tick(summary):
            return summary
        self._drain_provisioning()
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("recover")
        self._recover()
        if self._finish_halted_tick(summary):
            return summary
        self.reap()
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("poll")
        summary["reports"] = self.poll_workers()
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("verify")
        summary["verified"] = len(self.verify())
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("decide")
        summary["decisions"] = len(self.decide())
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("review")
        review = self._reviewer_pass()
        summary["reviewed"] = int(bool(review.get("called")))
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("close")
        summary["closed"] = self.close_finished()
        if self._finish_halted_tick(summary):
            return summary
        self._finalize_dead_handles()
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("fill")
        summary["started"] = self.fill_slots()
        if self._finish_halted_tick(summary):
            return summary
        # Scouts read descriptions and attachments without a platform slot,
        # so they must keep running while a capacity backoff blocks starts.
        if self.scheduler.global_allows():
            summary["started"] += self._fill_scouts()
            if self._finish_halted_tick(summary):
                return summary
        if (self._task_finished or self._board_complete()
                or not self._has_actionable_challenge()
                or len(self.board.active_leases()) < self.active_slots):
            self._reaudit_if_idle()
            if self._finish_halted_tick(summary):
                return summary
        self._flush_worker_work()
        if self._finish_halted_tick(summary):
            return summary
        self._set_phase("tick_done")
        self._write_status()
        return summary

    def _finish_halted_tick(self, summary: dict[str, Any]) -> bool:
        reason = self._halted_reason or (
            "task_finished" if self._task_finished else "")
        if not reason:
            return False
        summary["halted"] = reason
        self._set_phase("tick_done")
        self._write_status()
        return True

    def run(self, duration: float | None = None,
            max_ticks: int | None = None) -> dict[str, Any]:
        self._emit("router_started", {
            "max_workers": self.max_workers, "active_slots": self.active_slots,
            "tick_seconds": self.tick_seconds})
        deadline = self._now() + float(duration) if duration is not None else None
        last: dict[str, Any] = {}
        while not self._stop_requested and not self._halted_reason:
            if max_ticks is not None and self._ticks >= int(max_ticks):
                break
            if deadline is not None and self._now() >= deadline:
                break
            last = self.tick()
            if deadline is not None and self._now() >= deadline:
                break
            if self._sleep is not None:
                self._sleep(self.tick_seconds)
        self._finished = True
        self._set_phase("finished")
        self._write_status()
        self._emit("router_stopped", {
            "ticks": self._ticks, "halted": self._halted_reason,
            "metrics": dict(self.metrics)})
        return {"ticks": self._ticks, "halted": self._halted_reason,
                "metrics": dict(self.metrics), "last": last}

    def stop(self) -> None:
        self._stop_requested = True

    def shutdown(self, *, close_containers: bool = False) -> None:
        """Stop workers and release leases; optionally close their containers."""
        self._stop_requested = True
        self._finished = True
        self._set_phase("stopping")
        codes = {lease.challenge_code for lease in self.board.active_leases()
                 if not lease.worker_id.startswith("submission:")}
        self._stop_all_workers("router_shutdown")
        if close_containers:
            for code in sorted(codes):
                try:
                    self.platform.close(code)
                except PlatformError as exc:
                    self._handle_platform_error("close", exc, code=code)
            submission_leases = {
                lease.lease_id: lease
                for lease in self.board.active_leases()
                if lease.worker_id.startswith("submission:")}
            for lease in submission_leases.values():
                owner = self.board.submission_instance_owner(lease.lease_id)
                if owner is None:
                    if lease.lease_id not in self._pending_submission_closes:
                        self._emit("submission_lease_owner_unknown", {
                            "challenge_code": lease.challenge_code,
                            "lease_id": lease.lease_id})
                        continue
                elif (owner.get("owner_id") != self._router_process_owner
                      and process_is_alive(
                          int(owner.get("pid") or 0),
                          str(owner.get("process_token") or "")) is not False):
                    continue
                code = self._pending_submission_closes.get(
                    lease.lease_id, lease.challenge_code)
                try:
                    self._end_temporary_submission_instance(
                        code, lease, reason="router_shutdown_submission")
                except Exception:
                    pass
        teardown_vpn_tunnels(self._vpn, run_command=subprocess.run)
        self._emit("router_shutdown", {"close_containers": bool(close_containers)})
        self._set_phase("stopped")
        self._write_status()

    # ------------------------------------------------------------------
    # sync
    # ------------------------------------------------------------------
    def sync_challenges(self) -> int:
        try:
            remote = self.platform.list_challenges()
        except PlatformError as exc:
            self._sync_ok = False
            self._handle_platform_error("sync", exc)
            return 0
        self._sync_ok = True
        replay_open = self._replay_codes - self._replay_done
        # A checker challenge may be auto-solved by the platform without a
        # verifier receipt. If a worker already claimed it, keep the platform
        # count and close it instead of reopening it forever.
        claimed_replay = replay_open & self._claimed_solved
        if claimed_replay:
            self._replay_done.update(claimed_replay)
            replay_open -= claimed_replay
        # The superseded counts are needed to spot a flag gained between two
        # listings; ``upsert_challenges`` overwrites them before the loop.
        previous_flags = {challenge.code: challenge.correct_flags
                          for challenge in self.board.list_challenges()}
        upsert_items = []
        for item in remote:
            # Carry the observed instance handle so the board can detect a
            # container replaced underneath an unchanged challenge row.
            observed_instance = self._instance_id_for(item)
            if str(getattr(item, "code", "")) in replay_open:
                item = replace(item, correct_flags=0)
            upsert_items.append(replace(
                item, instance_id=str(observed_instance or item.instance_id)))
        changed = self.board.upsert_challenges(upsert_items)
        solved_now = 0
        for item in remote:
            local = self.board.get_challenge(item.code)
            if local is None:
                continue
            complete = item.flag_count > 0 and item.correct_flags >= item.flag_count
            replay_open_code = (local.code in self._replay_codes
                                and local.code not in self._replay_done)
            gained = (not replay_open_code
                      and item.correct_flags
                      > previous_flags.get(local.code, item.correct_flags))
            if complete and (local.status not in TERMINAL_CHALLENGE_STATUSES
                             or replay_open_code):
                if replay_open_code:
                    if local.code not in self._replay_reset:
                        self.board.reset_challenge_progress(
                            local.code, reason="replay_start")
                        self._replay_reset.add(local.code)
                        self._claimed_solved.discard(local.code)
                        self._emit("challenge_reopened_for_replay", {
                            "challenge_code": local.code})
                else:
                    self.board.set_challenge_status(
                        local.code, CHALLENGE_SOLVED, reason="platform_listing")
                    self._stop_workers(local.code, reason="solved_on_platform")
                    self.metrics["solved"] += 1
                    solved_now += 1
                    self._record_median_result(local.code)
            elif (local.status == CHALLENGE_LEASED
                  and item.container_status == "stopped"):
                self._release_stale_lease(local.code, "platform_container_stopped")
            if gained:
                # A multi-flag challenge gained a flag, or the listing showed
                # the win before the board did. The listing row is the only
                # receipt the router gets now, so the score is recorded from
                # whatever solve time it exposes.
                self._record_median_result(local.code)
        self._reap_orphans(remote)
        if self._halted_reason or self._task_finished:
            return changed
        self._emit("challenges_synced", {
            "remote": len(remote), "changed": changed, "solved": solved_now})
        return changed

    def _reap_orphans(self, remote: Iterable[Any]) -> int:
        """Close platform containers that no live lease or worker owns.

        A crashed campaign or an expired lease can leave a container running
        and consume one of the platform's active slots. ``close_finished`` only
        handles terminal challenges; this pass handles the remaining orphans.
        """
        if self._halted_reason or self._task_finished:
            return 0
        active = {lease.challenge_code for lease in self.board.active_leases()}
        # Scouts read local copies and own no instance. Treating them as busy
        # kept expired containers alive and consumed the team's three slots.
        busy = {
            str(getattr(handle, "challenge_code", ""))
            for handle in self._handles.values()
            if str(getattr(getattr(handle, "task", None), "mode", ""))
            != "scout"}
        reaped = 0
        for item in remote:
            code = str(getattr(item, "code", "") or "")
            if not code or code in active or code in busy:
                continue
            local = self.board.get_challenge(code)
            if local is None or local.status in TERMINAL_CHALLENGE_STATUSES:
                continue
            status = str(getattr(item, "container_status", "") or "").lower()
            if status not in {"available", "running", "started"}:
                continue
            try:
                receipt = self.platform.close(code)
            except PlatformError as exc:
                if (exc.category == ERROR_INVALID_STATE
                        and NOT_RUNNING_RE.search(exc.message)):
                    receipt = {"closed": True, "already_stopped": True}
                else:
                    self._handle_platform_error("close", exc, code=code)
                    if self._halted_reason or self._task_finished:
                        return reaped
                    continue
            self.board.upsert_challenges([replace(
                item, container_status="stopped", container_addr=None)])
            self._closed_platform.add(code)
            self.metrics["orphans_reaped"] += 1
            reaped += 1
            self._emit("orphan_reaped", {
                "challenge_code": code, "container_status": status,
                "already_stopped": bool(receipt.get("already_stopped"))})
        return reaped

    def _release_stale_lease(self, challenge_code: str, reason: str) -> bool:
        lease = self._lease_for(challenge_code)
        if lease is None:
            return False
        started = self._leases_started.get(lease.lease_id)
        if started is not None and self._now() - started < self._startup_grace_seconds:
            return False
        self.board.release_lease(lease.lease_id, reason=reason)
        self._stop_workers(challenge_code, reason=reason, release_lease=False)
        # A stopped instance may come back with a different VPN network.
        # Reinstall and re-resolve on the next start.
        reset_vpn_challenge(self._vpn, challenge_code)
        self._emit("lease_released", {"challenge_code": challenge_code,
                                      "reason": reason})
        return True

    # ------------------------------------------------------------------
    # fill
    # ------------------------------------------------------------------
    def fill_slots(self) -> int:
        if (self._halted_reason or self._task_finished
                or self._now() < self._capacity_until):
            return 0
        if not self.scheduler.global_allows():
            self._emit("global_budget_exhausted", self.scheduler.global_remaining())
            return 0
        limit = min(self.active_slots,
                    int(getattr(self.scheduler, "lease_limit", self.active_slots)))
        # An active lease is worth more than a read-only scout, but only when
        # there is an actual remote candidate. Otherwise a long-lived
        # multi-flag lease would repeatedly evict the scouts that are helping
        # with its remaining flags.
        candidates = self.scheduler.next_candidates(limit=limit)
        active_candidates = [challenge for challenge in candidates
                             if not self._local_first_reason(challenge)]
        needed = min(limit - len(self.board.active_leases()),
                     len(active_candidates))
        needed = max(0, needed)
        while needed > 0 and len(self._free_worker_ids()) < needed:
            # Reconnaissance is the cheapest work to pause. A local solver
            # that already has progress or a flag waiting for verification is
            # protected until it goes quiet.
            if self._scouts:
                worker_id = next(iter(self._scouts))
                self._stop_handle(worker_id, "reclaimed_for_active_slot",
                                  release_lease=False)
                continue
            local = self._preemptible_local_worker()
            if local is not None:
                self._stop_handle(local, "reclaimed_for_active_slot",
                                  release_lease=False)
                continue
            break
        local_codes = self._local_candidate_codes()
        excluded = set(local_codes)
        # A live solve handle owns its challenge even if its lease has just
        # expired; reap stops the handle first, and this guard keeps a second
        # solver from starting on the same challenge in the same pass.
        excluded.update(
            str(getattr(handle, "challenge_code", ""))
            for handle in self._handles.values()
            if bool(getattr(handle, "alive", False))
            and str(getattr(getattr(handle, "task", None), "mode", "")) != "scout")
        now = self._now()
        excluded.update(code for code, retry_at in self._start_retry_at.items()
                        if retry_at > now)
        started = 0
        for worker_id in self._free_worker_ids():
            if len(self.board.active_leases()) >= limit:
                break
            try:
                decision = self.scheduler.assign(
                    worker_id, exclude=excluded)
            except LeaseLimitError:
                break
            except (LeaseConflictError, DuplicateIntentError, BoardError) as exc:
                self._emit("assign_failed", {"worker_id": worker_id,
                                             "reason": str(exc)[:300]})
                continue
            if decision is None:
                break
            if decision.action != ACTION_ASSIGN:
                continue
            code = decision.challenge_code
            if self._restart_blocked.pop(code, False):
                self._park(code, "worker_restart_limit")
                continue
            # A scout may still be reading this queued challenge. The solver
            # now owns the resource; hand over and let the solver proceed.
            for scout_worker, scout_code in list(self._scouts.items()):
                if scout_code == code:
                    self._stop_handle(scout_worker, "solver_took_over",
                                      release_lease=False)
            challenge = self.board.get_challenge(code)
            lease = self._lease_for(code)
            if lease is not None:
                self._leases_started[lease.lease_id] = self._now()
                self._fresh_leases.add(lease.lease_id)
            if challenge is None:
                if lease is not None:
                    self.board.release_lease(lease.lease_id, reason="unknown_challenge")
                continue
            self._target_for(code)
            try:
                ready = self._ensure_container(challenge)
            except PlatformError as exc:
                if lease is not None:
                    self.board.release_lease(
                        lease.lease_id, reason=f"start_failed:{exc.category}")
                self._handle_platform_error("start", exc, code=code)
                if self._halted_reason or self._task_finished:
                    return started
                break
            if not ready:
                # The lease stays with this worker while the platform starts
                # the instance in the background; another free worker can
                # still take a different challenge in this same tick.
                continue
            challenge = self.board.get_challenge(code) or challenge
            challenge = self._ensure_vpn(challenge)
            if self._vpn_pending(challenge):
                continue
            intent = self._ensure_intent(challenge, worker_id)
            if intent is None:
                if lease is not None:
                    self.board.release_lease(lease.lease_id, reason="intent_failed")
                continue
            self._download_attachments(challenge)
            # Re-dispatching a challenge that already has a journal resumes
            # the same session instead of archiving it. The worker keeps its
            # notes, ledger, and runtime history, which is the long-session
            # path; a first assignment still starts fresh.
            prior = self._has_prior_context(code)
            fresh = code in self._force_fresh or not prior
            if self._start_handle(self._worker_task(
                    challenge, worker_id, intent,
                    fresh=fresh, resume=not fresh)) is None:
                if lease is not None:
                    self.board.release_lease(lease.lease_id,
                                             reason="worker_start_failed")
                continue
            if lease is not None:
                self._fresh_leases.discard(lease.lease_id)
            self.metrics["started"] += 1
            started += 1
        if self._halted_reason or self._task_finished:
            return started
        started += self._fill_local_solvers(local_codes)
        return started

    def _ensure_container(self, challenge) -> bool:
        """Return True when the instance is ready, False while it is pending.

        ``platform.start`` is executed by a daemon thread so a slow platform
        cannot freeze polling, verification, or the status heartbeat. Only
        this thread mutates the board; the worker thread returns a receipt.
        """
        if self._container_ready(challenge):
            return True
        code = str(challenge.code)
        future = self._provisioning.get(code)
        if future is None:
            future = Future()
            self._provisioning[code] = future
            self._provision_started[code] = self._now()
            self._set_phase(f"provision:{code}")
            self._emit("platform_provisioning", {
                "challenge_code": code,
                "container_status": challenge.container_status})
            thread = threading.Thread(
                target=self._run_provision, args=(code, future),
                name=f"ctf-provision-{safe_challenge_dir_name(code)}",
                daemon=True)
            thread.start()
        try:
            receipt = future.result(timeout=PROVISION_FAST_PATH_SECONDS)
        except FutureTimeout:
            started = self._provision_started.get(code, self._now())
            if self._now() - started < PROVISION_TIMEOUT_SECONDS:
                return False
            self._provisioning.pop(code, None)
            self._provision_started.pop(code, None)
            raise PlatformError(
                f"instance start for {code} did not complete within "
                f"{int(PROVISION_TIMEOUT_SECONDS)}s",
                category=ERROR_INVALID_STATE, retryable=True)
        except Exception as exc:
            self._provisioning.pop(code, None)
            self._provision_started.pop(code, None)
            if isinstance(exc, PlatformError):
                raise
            raise PlatformError(
                f"instance start failed: {str(exc)[:240]}",
                category=ERROR_UNKNOWN) from exc
        self._provisioning.pop(code, None)
        self._provision_started.pop(code, None)
        if not isinstance(receipt, Mapping):
            raise PlatformError("instance start returned no receipt",
                                category=ERROR_UNKNOWN)
        addr = (receipt.get("container_addr") or receipt.get("address")
                or challenge.container_addr)
        status = str(receipt.get("container_status") or "available").strip().lower()
        self.board.upsert_challenges([replace(
            challenge, container_status=status or "available", container_addr=addr)])
        self._start_failures.pop(code, None)
        self._start_retry_at.pop(code, None)
        self._capacity_failures = 0
        self._emit("platform_started", {
            "challenge_code": code, "container_status": status})
        self._set_phase("fill")
        return True

    @property
    def _vpn_setup_budget(self) -> int:
        return self._vpn.setup_budget

    @_vpn_setup_budget.setter
    def _vpn_setup_budget(self, value: int) -> None:
        self._vpn.setup_budget = value

    @staticmethod
    def _vpn_dns_server(config: str) -> str:
        return vpn_dns_server(config)

    def _resolve_vpn_host(self, host: str, server: str) -> str:
        """Resolve one challenge host through its tunnel's private DNS."""
        return resolve_vpn_host(
            host, server, dns_cache=self._dns_cache, run_command=subprocess.run)

    @staticmethod
    def _contains_hostname(value: Any) -> bool:
        return contains_hostname(value)

    def _rewrite_wireguard_endpoint(self, config: str) -> str:
        """Resolve the peer endpoint before handing the config to WireGuard."""
        return rewrite_wireguard_endpoint(
            config, dns_cache=self._dns_cache, run_command=subprocess.run)

    def _resolve_vpn_address(self, value: Any, server: str) -> Any:
        return resolve_vpn_address(
            value, server, dns_cache=self._dns_cache, run_command=subprocess.run)

    def _ensure_vpn(self, challenge):
        """Install the tunnel and return a challenge with tunnel-resolved hosts."""
        return ensure_vpn(
            challenge,
            state=self._vpn,
            platform=self.platform,
            board=self.board,
            work_root=self.work_root,
            local_first_reason=self._local_first_reason,
            emit=self._emit,
            safe_dir_name=safe_challenge_dir_name,
            run_command=subprocess.run,
        )

    def _vpn_pending(self, challenge) -> bool:
        """True when a worker must wait for this challenge's tunnel setup."""
        return vpn_pending(
            challenge,
            state=self._vpn,
            platform=self.platform,
            local_first_reason=self._local_first_reason,
        )

    def _run_provision(self, code: str, future: Future) -> None:
        try:
            receipt = self.platform.start(code)
        except Exception as exc:
            future.set_exception(exc)
        else:
            future.set_result(receipt)

    def _drain_provisioning(self) -> None:
        """Drop completed futures already covered by a live worker."""
        for code, future in list(self._provisioning.items()):
            if not future.done():
                continue
            if (self._handle_for_challenge(code) is None
                    and self._lease_for(code) is not None):
                continue  # _recover will consume the receipt this tick
            self._provisioning.pop(code, None)
            self._provision_started.pop(code, None)

    def _ensure_intent(self, challenge, worker_id: str) -> Intent | None:
        for intent in self.board.active_intents(challenge.code):
            if intent.worker_id == worker_id:
                return intent
            self.board.touch_intent(intent.intent_id, status=INTENT_SUPERSEDED)
        attempt = len(self.board.intents(challenge.code)) + 1
        plan = self._plan_for(challenge)
        return self._create_intent(
            challenge, worker_id,
            hypothesis=plan.mission(attempt),
            technique=plan.technique_for(attempt),
            prefix=f"{plan.technique}:{challenge.code}:{attempt}")

    def _create_intent(self, challenge, worker_id: str, *, hypothesis: str,
                       technique: str, prefix: str) -> Intent | None:
        signature = prefix
        for attempt in range(1, 6):
            try:
                return self.board.create_intent(Intent(
                    intent_id="", challenge_code=challenge.code, worker_id=worker_id,
                    hypothesis=hypothesis, technique=technique, signature=signature))
            except DuplicateIntentError:
                signature = f"{prefix}:{attempt + 1}"
            except BoardError as exc:
                self._emit("intent_failed", {
                    "challenge_code": challenge.code, "reason": str(exc)[:300]})
                return None
        return None

    def _free_worker_ids(self) -> list[str]:
        busy = {lease.worker_id for lease in self.board.active_leases()}
        busy.update(self._handles)
        return [worker_id for worker_id in self.worker_ids if worker_id not in busy]

    def _ensure_worker_ids(self, count: int) -> None:
        while len(self.worker_ids) < max(1, int(count)):
            self.worker_ids.append(f"worker-{len(self.worker_ids) + 1}")

    def _preemptible_local_worker(self) -> str | None:
        """Return a quiet local solver, never one with a pending claim."""
        now = self._now()
        for worker_id, handle in self._handles.items():
            if str(getattr(getattr(handle, "task", None), "mode", "")) != "local":
                continue
            code = str(getattr(handle, "challenge_code", ""))
            if (self._pending.get(code)
                    or self._last_report.get(code) == REPORT_PROGRESS):
                continue
            if now - self._progress_at.get(code, now) < 30.0:
                continue
            return worker_id
        return None

    def _local_candidate_codes(self) -> set[str]:
        codes: set[str] = set()
        for challenge in self.scheduler.next_candidates():
            if challenge.status in TERMINAL_CHALLENGE_STATUSES:
                continue
            if self._local_first_reason(challenge):
                codes.add(challenge.code)
        return codes

    def _fill_local_solvers(self, codes: Iterable[str]) -> int:
        """Run attachment-only work without consuming a platform slot."""
        started = 0
        for code in sorted(codes):
            free = self._free_worker_ids()
            if not free:
                break
            challenge = self.board.get_challenge(code)
            if (challenge is None
                    or challenge.status in TERMINAL_CHALLENGE_STATUSES
                    or challenge.status == CHALLENGE_PARKED
                    or self._handle_for_challenge(code) is not None):
                continue
            worker_id = free[0]
            if not self._start_local_solver(challenge, worker_id):
                continue
            started += 1
            self.metrics["started"] += 1
        return started

    def _start_local_solver(self, challenge, worker_id: str) -> bool:
        code = str(challenge.code)
        budget = self.scheduler.budget_for(challenge)
        if self.board.get_budget(code) is None:
            self.board.set_budget(code, max_seconds=budget)
        attempt = len(self.board.intents(code)) + 1
        plan = self._plan_for(challenge)
        intent = self._create_intent(
            challenge, worker_id,
            hypothesis=plan.mission(attempt),
            technique=plan.technique_for(attempt),
            prefix=f"{plan.technique}:{code}:{attempt}")
        if intent is None:
            return False
        work_dir = self.work_root / safe_challenge_dir_name(code)
        self._download_attachments(challenge, work_dir=work_dir)
        prior = self._has_prior_context(code)
        fresh = code in self._force_fresh or not prior
        task = self._worker_task(
            challenge, worker_id, intent, fresh=fresh, resume=not fresh,
            mode="local", work_dir=work_dir, budget_seconds=budget)
        if self._start_handle(task) is None:
            return False
        self._local_codes.add(code)
        self._emit("local_solver_started", {
            "challenge_code": code, "worker_id": worker_id,
            "reason": self._local_first_reason(challenge),
            "budget_seconds": budget})
        return True

    def _scout_targets(self, *, prefer_local: bool = False
                       ) -> list[tuple[Any, bool]]:
        """Return challenges a scout may read, in allocation order.

        Open, unleased challenges come first in scheduler order. Parked
        challenges are still unsolved and a scout reads them without a
        platform slot, so they remain available while the router waits out a
        capacity or start failure. A leased challenge is included only when
        it has multiple flags, because extra scouts can work on the remaining
        flags alongside the solver without competing for its lease. When the
        platform is paused or out of capacity, offline challenges sort first
        because scouts can make real progress on them without an instance.
        """
        targets: list[tuple[Any, bool]] = []
        seen: set[str] = set()
        solver_codes = {
            str(getattr(handle, "challenge_code", ""))
            for handle in self._handles.values()
            if str(getattr(getattr(handle, "task", None), "mode", ""))
            not in {"scout"}}

        def add(challenge, leased: bool = False) -> None:
            code = str(getattr(challenge, "code", "") or "")
            if not code or code in seen:
                return
            if challenge.status in TERMINAL_CHALLENGE_STATUSES:
                return
            flags = int(getattr(challenge, "flag_count", 0) or 0)
            correct = int(getattr(challenge, "correct_flags", 0) or 0)
            if flags > 0 and correct >= flags:
                return
            if leased and flags <= 1:
                return
            if code in solver_codes and not leased:
                return
            targets.append((challenge, leased))
            seen.add(code)

        for challenge in self.scheduler.next_candidates(
                include_multiflag=True):
            add(challenge)
        for challenge in self.board.list_challenges():
            if challenge.status == CHALLENGE_PARKED:
                add(challenge)
        leased_codes = {lease.challenge_code
                        for lease in self.board.active_leases()}
        for challenge in self.board.list_challenges():
            if challenge.code in leased_codes:
                add(challenge, leased=True)
        if prefer_local:
            def capacity_priority(item: tuple[Any, bool]) -> int:
                challenge, leased = item
                code = str(challenge.code)
                if self._local_first_reason(challenge):
                    return 0
                if (leased and challenge.flag_count > 1
                        and challenge.correct_flags < challenge.flag_count):
                    return 1
                if (self._pending.get(code)
                        or code in self._submission_recovery
                        or code in self._handoff_codes):
                    return 2
                return 3

            targets.sort(key=capacity_priority)
        return targets

    def _available_scout_angle(self, challenge_code: str, worker_id: str,
                               planned: set[str]) -> str | None:
        used = planned | {
            angle for code, _worker, angle in self._scout_attempts
            if code == challenge_code}
        return next((angle for angle in SCOUT_ANGLES
                     if angle not in used
                     and (challenge_code, worker_id, angle)
                     not in self._scout_attempts), None)

    def _plan_scouts(self, targets: list[tuple[Any, bool]],
                     available: list[str], now: float
                     ) -> list[tuple[Any, bool, str, str]]:
        """Allocate free workers to unseen targets and bounded follow-ups."""
        active_counts = Counter(self._scouts.values())
        planned: list[tuple[Any, bool, str, str]] = []
        planned_counts: Counter[str] = Counter()
        planned_stage_counts: Counter[tuple[str, int]] = Counter()
        planned_unleased_counts: Counter[str] = Counter()
        planned_angles: dict[str, set[str]] = {}

        def plan(challenge, leased: bool, *,
                 uncovered_only: bool = False) -> bool:
            code = str(challenge.code)
            parked = challenge.status == CHALLENGE_PARKED
            flags = int(challenge.flag_count)
            stage = int(challenge.correct_flags)
            multi_stage = flags > 1 and not parked
            if (uncovered_only and not leased and not parked
                    and self._scout_unleased_attempts[code] > 0):
                return False
            if multi_stage:
                remaining = max(1, flags - stage)
                wanted = min(remaining, 3)
                current = self._scout_multiflag_stage.get(code)
                stage_attempts = (current[1] if current is not None
                                  and current[0] == stage else 0)
                if (stage_attempts + planned_stage_counts[(code, stage)]
                        >= wanted
                        or active_counts[code] + planned_counts[code]
                        >= wanted):
                    return False
            elif not parked:
                allowed = 1 + min(
                    MAX_SCOUT_FOLLOWUP_ANGLES,
                    self._scout_output_credits[code])
                if (self._scout_unleased_attempts[code]
                        + planned_unleased_counts[code] >= allowed):
                    return False
            for worker_id in available:
                if (now - self._scout_started_at.get(
                        (code, worker_id), 0.0) < SCOUT_RETRY_SECONDS):
                    continue
                angle = self._available_scout_angle(
                    code, worker_id, planned_angles.setdefault(code, set()))
                if angle is None:
                    continue
                planned.append((challenge, leased, worker_id, angle))
                available.remove(worker_id)
                planned_angles[code].add(angle)
                planned_counts[code] += 1
                if multi_stage:
                    planned_stage_counts[(code, stage)] += 1
                if not leased:
                    planned_unleased_counts[code] += 1
                return True
            return False

        for challenge, leased in targets:
            plan(challenge, leased, uncovered_only=True)
        for challenge, leased in targets:
            if int(challenge.flag_count) > 1:
                while available and plan(challenge, leased):
                    pass
        while available:
            added = False
            for challenge, leased in targets:
                if challenge.status == CHALLENGE_PARKED:
                    added = plan(challenge, leased) or added
            if not added:
                break
        for challenge, leased in targets:
            code = str(challenge.code)
            if leased or challenge.status == CHALLENGE_PARKED:
                continue
            if self._scout_unleased_attempts[code] == 0:
                continue
            while available and plan(challenge, leased):
                pass
        return planned

    def _start_scouts(self, planned: list[tuple[Any, bool, str, str]],
                      now: float) -> int:
        """Start the planned read-only workers and record bounded attempts."""
        started = 0
        for challenge, leased, worker_id, angle in planned:
            code = str(challenge.code)
            work_dir = (self.work_root / "scouts"
                        / safe_challenge_dir_name(code) / worker_id)
            self._download_attachments(challenge, work_dir=work_dir)
            remaining = max(1, int(challenge.flag_count)
                            - int(challenge.correct_flags))
            hypothesis = (
                f"read-only reconnaissance for the remaining {remaining} "
                f"flag(s); {angle}" if leased else
                f"read-only reconnaissance; {angle}")
            intent = Intent(
                intent_id=f"scout:{worker_id}:{challenge.code}",
                challenge_code=challenge.code, worker_id=worker_id,
                hypothesis=hypothesis,
                technique="scout", signature=f"scout:{challenge.code}:{worker_id}")
            task = self._worker_task(
                challenge, worker_id, intent, fresh=True, mode="scout",
                work_dir=work_dir, budget_seconds=min(
                    300, self.scheduler.budget_for(challenge)))
            if self._start_handle(task) is None:
                continue
            self._scouted.add(code)
            self._scout_attempts.add((code, worker_id, angle))
            self._scout_started_at[(code, worker_id)] = now
            self._scouts[worker_id] = code
            if not leased:
                self._scout_unleased_attempts[code] += 1
            if (int(challenge.flag_count) > 1
                    and challenge.status != CHALLENGE_PARKED):
                stage = int(challenge.correct_flags)
                previous = self._scout_multiflag_stage.get(code)
                attempts = (previous[1] + 1 if previous is not None
                            and previous[0] == stage else 1)
                self._scout_multiflag_stage[code] = (stage, attempts)
            self.metrics["scouts_started"] += 1
            started += 1
            self._emit("scout_started", {
                "challenge_code": code, "worker_id": worker_id,
                "difficulty": challenge.difficulty,
                "flag_count": challenge.flag_count,
                "remaining_flags": remaining, "leased": leased,
                "angle": angle, "work_dir": str(work_dir)})
        return started

    def _fill_scouts(self) -> int:
        """Use reserve workers on uncovered targets and bounded follow-ups."""
        now = self._now()
        available = self._free_worker_ids()
        if not available:
            return 0
        targets = self._scout_targets(prefer_local=now < self._capacity_until)
        if not targets:
            return 0
        planned = self._plan_scouts(targets, available, now)
        return self._start_scouts(planned, now)

    def _worker_task(self, challenge, worker_id: str, intent: Intent, *,
                     fresh: bool, resume: bool = False,
                     dossier: Mapping[str, Any] | None = None,
                     mode: str = "solve",
                     work_dir: str | Path | None = None,
                     budget_seconds: int | None = None) -> WorkerTask:
        budget = self.board.get_budget(challenge.code)
        if budget_seconds is not None:
            seconds = int(budget_seconds)
        elif mode in {"scout", "local"}:
            seconds = int(budget.max_seconds if budget is not None
                          else self.scheduler.budget_for(challenge))
        else:
            # A solve run has no wall-clock cap. The worker must stay on the
            # same challenge until it is solved or its context is exhausted.
            seconds = 0
        if mode not in {"scout", "local"}:
            # Fetch the median target for post-solve scoring only. Capping
            # the run at a few dozen seconds left no room for a real attempt.
            self._target_for(challenge.code)
        # Scout and local runs share one wall-clock budget; a solve run has
        # none. A zero second budget means "no limit", not "instantly out".
        limits = (SubtaskLimits(max_seconds=int(seconds),
                                deadline_epoch=self._now() + float(seconds))
                  if int(seconds) > 0 else SubtaskLimits())
        grant = SubtaskGrant(
            contract_version=SUBTASK_CONTRACT_VERSION, child_id=worker_id,
            parent_id=DEFAULT_PARENT_ID, depth=1, limits=limits)
        return WorkerTask(
            worker_id=worker_id, challenge_code=challenge.code,
            intent_id=intent.intent_id,
            work_dir=(Path(work_dir) if work_dir is not None else
                      self.work_root / safe_challenge_dir_name(challenge.code)),
            container_addr=(None if mode in {"scout", "local"}
                            else challenge.container_addr),
            budget_seconds=int(seconds),
            hypothesis=intent.hypothesis, technique=intent.technique,
            dossier=dossier,
            challenge=challenge_metadata(self.platform, challenge),
            fresh=fresh, resume=resume, mode=mode,
            timeout_seconds=int(self.worker_timeout_seconds),
            # A scout shares the challenge mailbox id with the solver; letting
            # both poll would consume each other's directives.
            mailbox=(None if mode == "scout"
                     else self._mailbox_descriptor(challenge.code)),
            grant=grant.to_dict())

    def _local_first_reason(self, challenge) -> str:
        """Return a reason when a challenge can be solved without a live slot.

        Reverse, pwn, crypto, forensics, and misc work often ships an
        attachment. If the description does not point at a remote service,
        the worker can solve locally and the router can leave the active
        platform slot for a web challenge. Any remote hint keeps the
        challenge interactive and therefore lease-bound.
        """
        code = str(getattr(challenge, "code", "") or "")
        if code in self._local_cache:
            return self._local_cache[code]
        metadata: Mapping[str, Any] = {}
        getter = getattr(self.platform, "challenge_metadata", None)
        if callable(getter):
            try:
                value = getter(code)
                if isinstance(value, Mapping):
                    metadata = value
            except Exception:
                metadata = {}
        if bool(metadata.get("is_qa_only")):
            # Q&A-only challenges have no instance at all. Their description
            # often contains the word "instance" in a negation, so the flag is
            # more reliable than text hints.
            self._local_cache[code] = "qa_only_no_instance"
            return "qa_only_no_instance"
        category = str(metadata.get("category")
                       or getattr(challenge, "category", "") or "").strip().lower()
        if category not in LOCAL_FIRST_CATEGORIES:
            self._local_cache[code] = ""
            return ""
        tags = metadata.get("tags") or getattr(challenge, "tags", ()) or ()
        text = " ".join(str(part or "") for part in (
            getattr(challenge, "name", ""), getattr(challenge, "description", ""),
            metadata.get("name"), metadata.get("description"),
            " ".join(str(item) for item in tags
                     if isinstance(item, (str, int, float))),
        ))
        attachments = metadata.get("attachments")
        has_attachment = isinstance(attachments, list) and bool(attachments)
        if _REMOTE_HINT_RE.search(text):
            reason = ""
        elif has_attachment or _LOCAL_HINT_RE.search(text):
            reason = "local_attachment_no_remote_service"
        else:
            reason = ""
        self._local_cache[code] = reason
        return reason

    def _plan_for(self, challenge) -> ChallengePlan:
        code = str(challenge.code)
        cached = self._plans.get(code)
        if cached is not None:
            return cached
        metadata: Mapping[str, Any] = {}
        getter = getattr(self.platform, "challenge_metadata", None)
        if callable(getter):
            try:
                value = getter(code)
                if isinstance(value, Mapping):
                    metadata = value
            except Exception:
                metadata = {}
        local_reason = self._local_first_reason(challenge)
        plan = build_plan(
            code,
            category=str(metadata.get("category") or ""),
            mode="local" if local_reason else "interactive",
            flag_count=int(getattr(challenge, "flag_count", 1) or 1),
            description=str(metadata.get("description")
                            or getattr(challenge, "description", "") or ""))
        self._plans[code] = plan
        return plan

    def _schedule_info(self, challenge) -> dict[str, Any]:
        local = self._local_first_reason(challenge)
        plan = self._plan_for(challenge)
        if local:
            return {"mode": "local", "preemptible": True, "reason": local,
                    "technique": plan.technique_for(1),
                    "mission": plan.objective}
        metadata: Mapping[str, Any] = {}
        getter = getattr(self.platform, "challenge_metadata", None)
        if callable(getter):
            try:
                value = getter(challenge.code)
                if isinstance(value, Mapping):
                    metadata = value
            except Exception:
                metadata = {}
        category = str(metadata.get("category") or "").strip().lower()
        if category in LOCAL_FIRST_CATEGORIES:
            reason = "remote_interaction_requires_slot"
        elif category == "web":
            reason = "continuous_web_interaction"
        else:
            reason = ""
        return {"mode": "interactive", "preemptible": False,
                "reason": reason, "technique": plan.technique_for(1),
                "mission": plan.objective}

    def _local_handle_for(self, challenge_code: str):
        handle = self._handle_for_challenge(challenge_code)
        if handle is not None and str(getattr(
                getattr(handle, "task", None), "mode", "")) == "local":
            return handle
        return None

    def _target_for(self, challenge_code: str) -> int | None:
        """Median-derived task budget, fetched once per challenge."""
        code = str(challenge_code or "").strip()
        if not code:
            return None
        if code in self._target_seconds:
            return self._target_seconds[code]
        if code in self._median_checked:
            return None
        getter = getattr(self.platform, "median_solve_seconds", None)
        if not callable(getter):
            self._median_checked.add(code)
            return None
        self._median_checked.add(code)
        try:
            median = getter(code)
        except PlatformError as exc:
            self._emit("median_failed", {
                "challenge_code": code, "category": exc.category,
                "reason": str(exc)[:300]})
            return None
        except Exception as exc:
            self._emit("median_failed", {"challenge_code": code,
                                         "reason": str(exc)[:300]})
            return None
        if median is None:
            return None
        try:
            value = float(median)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        target = max(MIN_MEDIAN_TARGET_SECONDS,
                     int(value * MEDIAN_TARGET_RATIO))
        self._target_seconds[code] = target
        self._emit("median_target", {
            "challenge_code": code, "median_solve_seconds": value,
            "target_seconds": target})
        return target

    def _download_attachments(self, challenge,
                              work_dir: str | Path | None = None) -> None:
        """Best-effort attachment fetch; a failure never blocks the worker."""
        downloader = getattr(self.platform, "download_attachments", None)
        if not callable(downloader):
            return
        code = challenge.code
        work_dir = (Path(work_dir) if work_dir is not None else
                    self.work_root / safe_challenge_dir_name(code))
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            files = downloader(
                code, work_dir,
                instance_id=self._instance_id_for(challenge) or None)
        except Exception as exc:
            self._emit("attachment_download_failed", {
                "challenge_code": code, "reason": str(exc)[:300]})
            return
        try:
            count = len(files)
        except TypeError:
            count = 0
        self._emit("attachments_downloaded", {
            "challenge_code": code, "files": count})

    def _instance_id_for(self, challenge) -> str:
        getter = getattr(self.platform, "challenge_metadata", None)
        if not callable(getter):
            return ""
        try:
            raw = getter(challenge.code)
        except Exception:
            return ""
        if not isinstance(raw, Mapping):
            return ""
        return str(raw.get("instance_id") or "").strip()

    def _start_handle(self, task: WorkerTask) -> WorkerHandle | None:
        task = replace(task, worker_generation=uuid4().hex)
        try:
            factory = self._worker_factory
            handle = (factory.start(task) if hasattr(factory, "start")
                      else factory(task))
        except Exception as exc:
            self._emit("worker_start_failed", {
                "challenge_code": task.challenge_code, "worker_id": task.worker_id,
                "reason": str(exc)[:300]})
            return None
        if not hasattr(handle, "poll") or not hasattr(handle, "stop"):
            self._emit("worker_start_failed", {
                "challenge_code": task.challenge_code, "worker_id": task.worker_id,
                "reason": "invalid worker handle"})
            return None
        self._handles[task.worker_id] = handle
        self._worker_generations[task.worker_id] = task.worker_generation
        self._force_fresh.discard(task.challenge_code)
        self._handle_started_tick[task.worker_id] = self._ticks
        self._worker_elapsed[task.worker_id] = 0.0
        now = self._now()
        self._worker_work_since.setdefault(task.worker_id, now)
        self._progress_at[task.challenge_code] = now
        self._progress_base.setdefault(task.challenge_code, now)
        self._no_progress[task.challenge_code] = 0
        self._last_report.pop(task.challenge_code, None)
        # A replacement has a fresh conversation. Keeping the previous
        # worker's cumulative usage here makes the next decision see immediate
        # context pressure and hands off again on every tick.
        self._context_tokens[task.challenge_code] = 0
        self._clear_command_state(task.challenge_code, task.worker_id)
        self._emit("worker_started", {
            "challenge_code": task.challenge_code, "worker_id": task.worker_id,
            "intent_id": task.intent_id, "resume": task.resume,
            "budget_seconds": task.budget_seconds, "mode": task.mode,
            "fresh": task.fresh,
            "hypothesis": _terminal_text(task.hypothesis, 1200),
            "technique": _terminal_text(task.technique, 200),
            "work_dir": _terminal_text(
                task.work_dir, MAX_TERMINAL_WORK_DIR_CHARS)})
        return handle

    # ------------------------------------------------------------------
    # poll
    # ------------------------------------------------------------------
    def poll_workers(self) -> int:
        count = 0
        for worker_id, handle in list(self._handles.items()):
            code = str(getattr(handle, "challenge_code", ""))
            try:
                report = handle.poll()
            except Exception as exc:
                self._emit("worker_poll_failed", {
                    "challenge_code": code, "worker_id": worker_id,
                    "reason": str(exc)[:300]})
                self._finalize_handle(worker_id, reason="poll_error")
                continue
            if report is None:
                tokens = int(getattr(handle, "context_tokens", 0) or 0)
                if tokens > 0:
                    self._context_tokens[code] = tokens
                continue
            self._ingest_report(handle, report)
            count += 1
        return count

    def _ingest_report(self, handle: WorkerHandle, report: WorkerReport) -> None:
        code = str(getattr(handle, "challenge_code", ""))
        worker_id = str(getattr(handle, "worker_id", ""))
        if report.challenge_code and report.challenge_code != code:
            self._emit("worker_report_rejected", {
                "challenge_code": code, "worker_id": worker_id,
                "reported_challenge": report.challenge_code})
            return
        task = getattr(handle, "task", None)
        intent_id = report.intent_id or getattr(task, "intent_id", "") or ""
        report = replace(report, worker_id=worker_id, challenge_code=code,
                         intent_id=intent_id)
        receipt = self._validated_receipt(code, worker_id, report)
        stored = self._reports.setdefault(code, [])
        stored.append(report)
        del stored[:-MAX_STORED_REPORTS]
        if report.status == REPORT_ERROR:
            detail = " ".join((str(report.output_summary or ""),
                               str(report.next_hypothesis or "")))
            if "runtime_journal" in detail or "runtime_state" in detail:
                # A broken checkpoint cannot be resumed; the next worker must
                # archive it and start a fresh CTF journal.
                self._force_fresh.add(code)
        new_facts = store_report_facts(self.board, code, worker_id, intent_id,
                                       report, self._emit)
        pending = self._pending.setdefault(code, [])
        new_flags = queue_report_flags(pending, report)
        if new_facts or new_flags:
            self._scout_output_credits[code] = min(
                MAX_SCOUT_FOLLOWUP_ANGLES,
                self._scout_output_credits[code] + new_facts + new_flags)
        if new_flags and worker_id in self._scouts:
            self._submission_recovery.add(code)
        if not pending:
            self._pending.pop(code, None)
        add_artifacts(self._artifacts.setdefault(code, set()), report)
        now = self._now()
        if new_facts or new_flags:
            self._progress_at[code] = now
            self._no_progress[code] = 0
            self._progress_units[code] = self._progress_units.get(code, 0) + 1
            self._clear_command_state(code, worker_id)
        else:
            self._no_progress[code] = self._no_progress.get(code, 0) + 1
        if (report.status in {REPORT_ERROR, REPORT_NO_PROGRESS, REPORT_STUCK}
                or (report.status == REPORT_SOLVED
                    and not report.flags and not new_facts)):
            failures = self._worker_failures.get(code, 0) + 1
            self._worker_failures[code] = failures
            if failures >= MAX_WORKER_RESTARTS:
                self._restart_blocked[code] = True
                self.metrics["restart_limits"] += 1
                self._emit("worker_restart_limit", {
                    "challenge_code": code, "worker_id": worker_id,
                    "failures": failures,
                    "reason": report.output_summary[:300]})
        if intent_id and not intent_id.startswith("scout:"):
            self.board.touch_intent(intent_id, progress=bool(new_facts or new_flags))
        if worker_id in self._scouts:
            self.metrics["scout_facts"] += new_facts
        if report.context_tokens > 0:
            self._context_tokens[code] = report.context_tokens
        self._last_report[code] = report.status
        tool_calls, input_tokens = _usage_counters(report, receipt)
        self.metrics["calls"] += tool_calls
        self.metrics["input_tokens"] += input_tokens
        previous_elapsed = self._worker_elapsed.get(worker_id, 0.0)
        elapsed = max(0.0, float(report.elapsed_seconds) - previous_elapsed)
        self._worker_elapsed[worker_id] = max(previous_elapsed,
                                               float(report.elapsed_seconds))
        self._record_worker_usage(code, worker_id, intent_id, report,
                                  seconds=elapsed, receipt=receipt,
                                  counters=(tool_calls, input_tokens))
        self._emit("worker_report", {
            "challenge_code": code, "worker_id": worker_id, "intent_id": intent_id,
            "status": report.status, "new_facts": new_facts,
            "new_flags": new_flags, "context_tokens": report.context_tokens,
            "commands": len(report.commands), "summary": report.output_summary[:300]})
        if report.status == REPORT_SOLVED or report.flags:
            self._claimed_solved.add(code)
            self._emit("worker_claimed_solved", {
                "challenge_code": code, "worker_id": worker_id,
                "flags": len(report.flags)})
        self._promote_local_if_remote(handle, report)

    def _promote_local_if_remote(self, handle, report: WorkerReport) -> None:
        """Let a local worker request a live slot when its evidence says so."""
        task = getattr(handle, "task", None)
        if str(getattr(task, "mode", "")) != "local" or report.flags:
            return
        code = str(getattr(handle, "challenge_code", ""))
        texts = [report.output_summary, report.next_hypothesis]
        texts.extend(str(fact.statement or "") for fact in report.facts)
        if not _PROMOTE_HINT_RE.search(" ".join(texts)):
            return
        self._local_cache[code] = ""
        self._local_codes.discard(code)
        worker_id = str(getattr(handle, "worker_id", ""))
        self._stop_handle(worker_id, "local_needs_remote_environment",
                          release_lease=False)
        self._emit("local_promoted", {
            "challenge_code": code, "worker_id": worker_id,
            "reason": "worker evidence names a remote service"})

    def _validated_receipt(self, code: str, worker_id: str,
                           report: WorkerReport) -> SubtaskReceipt | None:
        """Parse the report's receipt and check it describes this worker.

        A receipt from another worker, another domain, or another report
        status is dropped with an event. The caller then falls back to the
        legacy report fields, so a malformed receipt can never corrupt usage.
        """
        if report.receipt is None:
            return None
        try:
            receipt = SubtaskReceipt.from_dict(dict(report.receipt))
        except (TypeError, ValueError) as exc:
            self._emit("worker_receipt_rejected", {
                "challenge_code": code, "worker_id": worker_id,
                "reason": f"invalid receipt: {exc}"[:300]})
            return None
        mismatch = ""
        if receipt.child_id != worker_id:
            mismatch = f"child_id {receipt.child_id!r} != {worker_id!r}"
        elif receipt.domain and receipt.domain != "ctf":
            mismatch = f"domain {receipt.domain!r}"
        elif receipt.domain_status and receipt.domain_status != report.status:
            mismatch = (f"domain_status {receipt.domain_status!r} "
                        f"!= {report.status!r}")
        if mismatch:
            self._emit("worker_receipt_rejected", {
                "challenge_code": code, "worker_id": worker_id,
                "reason": mismatch[:300]})
            return None
        return receipt

    def _record_worker_usage(self, code: str, worker_id: str, intent_id: str,
                             report: WorkerReport, *, seconds: float = 0.0,
                             receipt: SubtaskReceipt | None = None,
                             counters: tuple[int, int] | None = None) -> None:
        tool_calls, input_tokens = (counters if counters is not None
                                    else _usage_counters(report, receipt))
        if tool_calls <= 0 and input_tokens <= 0 and seconds <= 0:
            return
        # ``run_id`` anchors the id to one worker grant. The per-worker
        # sequence keeps successive reports distinct without depending on the
        # challenge report list, which is trimmed and reset on restart.
        seq = self._usage_seq.get(worker_id, 0)
        self._usage_seq[worker_id] = seq + 1
        run_id = (receipt.run_id if receipt is not None else "") or (
            f"{code}:{worker_id}:{intent_id}")
        try:
            self.board.record_usage(
                code, seconds=seconds, tool_calls=tool_calls,
                input_tokens=input_tokens,
                usage_id=f"report:{run_id}:{seq}")
        except BoardError as exc:
            self._emit("usage_failed", {"challenge_code": code,
                                        "reason": str(exc)[:200]})

    # ------------------------------------------------------------------
    # verify
    # ------------------------------------------------------------------
    def verify(self, codes: Iterable[str] | None = None) -> list[VerificationResult]:
        if self._task_finished or self._halted_reason:
            return []
        self._renew_router_process_lease()
        allowed = {str(code) for code in codes} if codes is not None else None
        results: list[VerificationResult] = []
        processed_submissions: set[str] = set()
        for code, pending in list(self._pending.items()):
            if allowed is not None and code not in allowed:
                continue
            challenge = self.board.get_challenge(code)
            if (challenge is None
                    or challenge.status in TERMINAL_CHALLENGE_STATUSES):
                self._pending.pop(code, None)
                continue
            handle = self._handle_for_challenge(code)
            worker_id = getattr(handle, "worker_id", "") if handle else ""
            candidates = list(pending)
            for index, candidate in enumerate(candidates):
                result = self.verifier.submit(
                    code, candidate,
                    worker_artifacts=self._artifacts.get(code, ()),
                    worker_id=worker_id,
                    before_submit=self._prepare_submission_instance)
                results.append(result)
                if result.submission_id:
                    processed_submissions.add(result.submission_id)
                self._handle_verification_result(code, worker_id, result)
                if self._task_finished or self._halted_reason:
                    if index + 1 < len(candidates):
                        self._pending[code] = candidates[index + 1:]
                    break
            else:
                self._pending.pop(code, None)
                self._submission_recovery.discard(code)
            if self._task_finished or self._halted_reason:
                return results
        for result in self.verifier.recover(
                allowed, exclude_submission_ids=processed_submissions,
                before_submit=self._prepare_submission_instance):
            results.append(result)
            self._handle_verification_result(
                result.challenge_code, result.source_worker, result)
            if self._task_finished or self._halted_reason:
                break
        if self._task_finished or self._halted_reason:
            return results
        if self._replay_codes:
            self._replay_done.update(self._replay_completed())
        return results

    def _prepare_submission_instance(self, request):
        """Prepare an instance only after the submission claim exists."""
        code = str(request.challenge_code)
        if self._submission_challenge_is_terminal(code):
            return False, None
        ready_check = getattr(self.platform, "submission_instance_ready", None)
        if (not callable(ready_check)
                or self.verifier.coordinator.adapter is None):
            return True, None
        try:
            if ready_check(code):
                if self._submission_challenge_is_terminal(code):
                    return False, None
                return True, None
        except Exception:
            pass
        lease, ready = self._begin_temporary_submission_instance(code)
        if not ready or lease is None:
            return False, None
        def cleanup():
            return self._end_temporary_submission_instance(
                code, lease, reason="submission_complete")
        return True, cleanup

    def _begin_temporary_submission_instance(self, challenge_code: str):
        """Reserve a free slot and synchronously prepare one CTFy instance."""
        code = str(challenge_code)
        if self._submission_challenge_is_terminal(code):
            return None, False
        try:
            slot_limit = min(
                self.active_slots,
                int(getattr(self.board, "lease_limit", self.active_slots)))
            self.board.lease_limit = slot_limit
            if len(self.board.active_leases()) >= slot_limit:
                return None, False
            worker_id = (f"submission:{self._router_process_owner}:"
                         f"{uuid4().hex}")
            lease = self.board.acquire_lease(
                code, worker_id, ttl_seconds=TEMP_SUBMISSION_LEASE_TTL_SECONDS,
                process_owner_id=self._router_process_owner,
                process_pid=self._router_process_pid,
                process_token=self._router_process_token)
        except (BoardError, LeaseConflictError, LeaseLimitError):
            return None, False
        if self._submission_challenge_is_terminal(code):
            self._release_submission_lease_locally(
                code, lease, reason="terminal_before_submission_start")
            return None, False
        try:
            receipt = self.platform.start(code)
        except Exception as exc:
            try:
                self._end_temporary_submission_instance(
                    code, lease, reason="submission_instance_start_failed")
            except Exception:
                pass
            category = _safe_submission_event_category(
                getattr(exc, "category", ""), "start_failed")
            self._emit("submission_instance_unavailable", {
                "challenge_code": code, "error_category": category})
            return None, False
        if self._submission_challenge_is_terminal(code):
            try:
                self._end_temporary_submission_instance(
                    code, lease, reason="terminal_after_submission_start")
            except Exception:
                pass
            return None, False
        ready_check = getattr(self.platform, "submission_instance_ready", None)
        if callable(ready_check):
            try:
                ready = bool(ready_check(code))
            except Exception:
                ready = False
            if not ready:
                try:
                    self._end_temporary_submission_instance(
                        code, lease, reason="submission_instance_not_ready")
                except Exception:
                    pass
                self._emit("submission_instance_unavailable", {
                    "challenge_code": code,
                    "error_category": "instance_not_ready"})
                return None, False
        if self._submission_challenge_is_terminal(code):
            try:
                self._end_temporary_submission_instance(
                    code, lease, reason="terminal_after_submission_readiness")
            except Exception:
                pass
            return None, False
        try:
            challenge = self.board.get_challenge(code)
            terminal_after_state_read = (
                challenge is None
                or challenge.status in TERMINAL_CHALLENGE_STATUSES)
            if not terminal_after_state_read:
                receipt = receipt if isinstance(receipt, Mapping) else {}
                self.board.upsert_challenges([replace(
                    challenge,
                    container_status=str(receipt.get("container_status")
                                         or "available"),
                    container_addr=(receipt.get("container_addr")
                                    or receipt.get("address")
                                    or challenge.container_addr))])
                terminal_after_state_read = (
                    self._submission_challenge_is_terminal(code))
        except Exception:
            terminal_after_state_read = False
            state_unavailable = True
        else:
            state_unavailable = False
        if terminal_after_state_read:
            try:
                self._end_temporary_submission_instance(
                    code, lease, reason="terminal_after_submission_state")
            except Exception:
                pass
            return None, False
        if state_unavailable:
            try:
                self._end_temporary_submission_instance(
                    code, lease, reason="submission_instance_state_unavailable")
            except Exception:
                pass
            self._emit("submission_instance_unavailable", {
                "challenge_code": code,
                "error_category": "board_state_unavailable"})
            return None, False
        self._emit("submission_instance_ready", {
            "challenge_code": code, "lease_id": lease.lease_id})
        return lease, True

    def _submission_challenge_is_terminal(self, challenge_code: str) -> bool:
        """Fail closed when terminal state cannot be confirmed locally."""
        try:
            challenge = self.board.get_challenge(str(challenge_code))
        except Exception:
            return True
        return (challenge is None
                or challenge.status in TERMINAL_CHALLENGE_STATUSES)

    def _release_submission_lease_locally(self, challenge_code: str, lease,
                                          *, reason: str) -> bool:
        """Release a temporary lease without contacting a terminal platform."""
        try:
            return self.board.release_lease(lease.lease_id, reason=reason)
        except Exception:
            self._emit("submission_instance_unavailable", {
                "challenge_code": str(challenge_code),
                "error_category": "lease_release_failed"})
            return False

    def _end_temporary_submission_instance(self, challenge_code: str,
                                           lease, *, reason: str) -> bool:
        code = str(challenge_code)
        closed = False
        close = getattr(self.platform, "close", None)
        if callable(close):
            try:
                close(code)
                closed = True
            except PlatformError as exc:
                if (exc.category == ERROR_INVALID_STATE
                        and NOT_RUNNING_RE.search(str(exc))):
                    closed = True
                else:
                    category = _safe_submission_event_category(
                        getattr(exc, "category", ""), "close_failed")
                    self._emit("submission_instance_close_failed", {
                        "challenge_code": code, "error_category": category})
            except Exception as exc:
                category = _safe_submission_event_category(
                    getattr(exc, "category", ""), "close_failed")
                self._emit("submission_instance_close_failed", {
                    "challenge_code": code, "error_category": category})
        else:
            self._emit("submission_instance_close_failed", {
                "challenge_code": code,
                "error_category": "close_unavailable"})
        if not closed:
            self._pending_submission_closes[lease.lease_id] = code
            renewed = self.board.renew_lease(
                lease.lease_id, ttl_seconds=TEMP_SUBMISSION_LEASE_TTL_SECONDS,
                now=self._now())
            if not renewed:
                raise BoardError("temporary submission lease could not be retained")
            return False
        released = self.board.release_lease(lease.lease_id, reason=reason)
        if not released:
            self._pending_submission_closes[lease.lease_id] = code
            renewed = self.board.renew_lease(
                lease.lease_id, ttl_seconds=TEMP_SUBMISSION_LEASE_TTL_SECONDS,
                now=self._now())
            if not renewed:
                raise BoardError("temporary submission lease could not be retained")
            return False
        self._pending_submission_closes.pop(lease.lease_id, None)
        if closed:
            challenge = self.board.get_challenge(code)
            if challenge is not None:
                self.board.upsert_challenges([replace(
                    challenge, container_status="stopped", container_addr=None)])
        return True

    def _handle_verification_result(self, code: str, worker_id: str,
                                    result: VerificationResult) -> None:
        if result.accepted:
            if result.status != VERIFY_DUPLICATE:
                self.metrics["submits"] += 1
            self._worker_failures[code] = 0
            self._restart_blocked.pop(code, None)
            self._record_median_result(code)
            if result.accepted and code in self._replay_codes:
                question_id = str(result.question_id or "flag")
                accepted = self._replay_accepted.setdefault(code, set())
                accepted.add(question_id)
                current = self.board.get_challenge(code)
                if (current is not None
                        and len(accepted) >= max(1, int(current.flag_count or 1))):
                    self._replay_done.add(code)
            if result.solved:
                self.metrics["solved"] += 1
                self._local_codes.discard(code)
                self._submission_recovery.discard(code)
                self._archive_solved_case(code)
                self._stop_workers(code, reason="solved_by_receipt")
                self._emit("router_decision", RouterDecision(
                    action=ACTION_CLOSE, challenge_code=code,
                    worker_id=worker_id, reason="platform_receipt").to_dict())
            return
        if result.status == VERIFY_TASK_FINISHED:
            self._halt("task_finished", result.reason)
        elif result.status == VERIFY_AUTH_ERROR:
            self._halt("platform_auth_failed", result.reason)
        elif result.status == VERIFY_PROTOCOL_ERROR:
            self._emit("submission_terminal_error", {
                "challenge_code": code, "question_id": result.question_id,
                "error_category": result.error_category})
        elif result.status == VERIFY_UNCONFIRMED:
            self._worker_failures[code] = 0
            self._emit("flag_candidate_recorded", {
                "challenge_code": code, "question_id": result.question_id,
                "request_fingerprint": result.request_fingerprint,
                "transport": "not_configured"})
        elif result.status in {VERIFY_RETRYABLE, VERIFY_UNKNOWN}:
            self._worker_failures[code] = 0
        elif result.status == VERIFY_RETRY_EXHAUSTED:
            self._emit("flag_submission_exhausted", {
                "challenge_code": code, "question_id": result.question_id,
                "request_fingerprint": result.request_fingerprint,
                "error_category": result.error_category})
        elif result.status in {VERIFY_WRONG, VERIFY_INVALID}:
            self._penalize_rejected_flag(code, worker_id, result)
            self._emit("flag_invalid", {
                "challenge_code": code, "question_id": result.question_id,
                "status": result.status,
                "request_fingerprint": result.request_fingerprint})
        elif result.status == VERIFY_PLATFORM_ERROR:
            self._emit("submission_error", {
                "challenge_code": code, "question_id": result.question_id,
                "error_category": result.error_category})

    def _penalize_rejected_flag(self, challenge_code: str, worker_id: str,
                                result: VerificationResult) -> None:
        """Stop a worker that keeps producing rejected flag values."""
        if result.status not in {VERIFY_WRONG, VERIFY_INVALID}:
            return
        failures = self._worker_failures.get(challenge_code, 0) + 1
        self._worker_failures[challenge_code] = failures
        self._emit("flag_attempt_rejected", {
            "challenge_code": challenge_code, "worker_id": worker_id,
            "question_id": result.question_id, "reason": result.reason[:300],
            "failures": failures})
        if failures < MAX_WORKER_RESTARTS:
            return
        self._restart_blocked[challenge_code] = True
        self.metrics["restart_limits"] += 1
        self._pending.pop(challenge_code, None)
        self._stop_workers(challenge_code, reason="flag_attempts_exhausted",
                           release_lease=True)
        self._emit("worker_restart_limit", {
            "challenge_code": challenge_code, "worker_id": worker_id,
            "failures": failures, "reason": "rejected_flag_values"})

    def _record_median_result(self, challenge_code: str) -> None:
        """Score one platform-observed solve against the stored median target.

        The Router owns the platform receipt. The solve time comes from the platform
        listing row behind ``challenge_metadata`` when the platform exposes
        one. Without a positive value the challenge is skipped and the median
        counters stay unchanged.
        """
        code = str(challenge_code or "").strip()
        if not code or code in self._median_recorded:
            return
        target = self._target_seconds.get(code)
        if target is None:
            return
        solve_time = self._platform_solve_time(code)
        if solve_time is None:
            return
        self._median_recorded.add(code)
        beat = solve_time <= target
        self._emit("median_result", {
            "challenge_code": code, "solve_time_s": solve_time,
            "target_seconds": target, "beat_median": beat})
        self.metrics["beat_median" if beat else "missed_median"] += 1

    def _platform_solve_time(self, challenge_code: str) -> float | None:
        """Read the team's solve time from platform metadata, when provided."""
        getter = getattr(self.platform, "challenge_metadata", None)
        if not callable(getter):
            return None
        try:
            metadata = getter(challenge_code)
        except Exception:
            return None
        if not isinstance(metadata, Mapping):
            return None
        for key in PLATFORM_SOLVE_TIME_KEYS:
            value = metadata.get(key)
            if value is None or isinstance(value, bool):
                continue
            try:
                seconds = float(value)
            except (TypeError, ValueError):
                continue
            if seconds > 0:
                return seconds
        return None

    # ------------------------------------------------------------------
    # decide
    # ------------------------------------------------------------------
    def decide(self) -> list[RouterDecision]:
        self._drain_worker_messages()
        codes = {lease.challenge_code for lease in self.board.active_leases()}
        codes.update(
            handle.challenge_code for worker_id, handle in self._handles.items()
            if worker_id not in self._scouts)
        rule_decisions: dict[str, RouterDecision] = {}
        signals_by_code: dict[str, stagnation.StagnationSignals] = {}
        for code in sorted(codes):
            challenge = self.board.get_challenge(code)
            if challenge is None or challenge.status in TERMINAL_CHALLENGE_STATUSES:
                continue
            signals = self._signals(challenge)
            signals_by_code[code] = signals
            rule_decisions[code] = stagnation.evaluate(signals)

        sources = {code: "rules" for code in rule_decisions}
        advice = self._commander_advice(rule_decisions, signals_by_code)
        if advice is not None:
            for code, decision in self._merge_commander_advice(
                    advice, rule_decisions, signals_by_code).items():
                rule_decisions[code] = decision
                sources[code] = "model"

        for code in list(self._last_decisions):
            if code not in rule_decisions:
                del self._last_decisions[code]
        decisions: list[RouterDecision] = []
        for code in sorted(rule_decisions):
            decision = rule_decisions[code]
            signals = signals_by_code[code]
            decisions.append(decision)
            payload = decision.to_dict()
            payload["source"] = sources[code]
            # An unchanged continue is the tick's default no-op. Recording it
            # every couple of seconds buries the transitions that matter.
            fingerprint = (decision.action, decision.reason, sources[code],
                           decision.worker_id)
            if self._last_decisions.get(code) != fingerprint:
                self._last_decisions[code] = fingerprint
                self._emit("router_decision", payload)
            if signals.duplicate_intent:
                self.metrics["duplicate_intent"] += 1
            if decision.action == ACTION_CONTINUE:
                if decision.reason == "context_pressure_compress":
                    context = self._context_compressor.compress_challenge(
                        code, self._reports.get(code, ()))
                    self.metrics["context_compressed"] += 1
                    self._emit("context_compressed", {
                        "challenge_code": code,
                        "context_ratio": signals.context_ratio,
                        "facts": len(context.facts),
                        "ruled_out": len(context.ruled_out),
                        "commands": len(context.commands),
                        "open_questions": len(context.open_questions),
                        "summary_chars": len(context.summary),
                        "dropped": dict(context.dropped)})
                if sources[code] == "model":
                    self._post_directive(code, decision, signals)
                continue
            if decision.action == ACTION_VERIFY:
                self.verify([code])
            elif decision.action == ACTION_EXTEND:
                extended = self.scheduler.extend_budget(code, signals.progress_rate)
                if extended:
                    self.metrics["extends"] += 1
                    if sources[code] == "model":
                        self._post_directive(code, decision, signals)
            elif decision.action == ACTION_HANDOFF:
                handle = self._handle_for_challenge(code)
                mode = str(getattr(getattr(handle, "task", None), "mode", ""))
                if handle is not None and mode == "local":
                    # A local solver holds no lease, so replacing it does not
                    # free a platform slot. Handing off on every quiet report
                    # restarts the same long turn from scratch.
                    self._emit("handoff_skipped", {
                        "challenge_code": code, "reason": "local_mode",
                        "worker_id": getattr(handle, "worker_id", "")})
                    continue
                if "stagnat" in decision.reason:
                    self.metrics["stagnated"] += 1
                self.handoff(code, reason=decision.reason)
            elif decision.action == ACTION_PARK:
                self._park(code, decision.reason)
            elif decision.action == ACTION_CLOSE:
                self._close_solved(code, decision.reason)
        return decisions

    def _drain_worker_messages(self) -> None:
        """Move worker progress notes from the mailbox into the router trace."""
        if self.mailbox is None:
            return
        try:
            page = self.mailbox.take("router", limit=25)
        except Exception as exc:  # a broken mailbox must not stop the tick
            self._emit("router_worker_message_failed",
                       {"error": str(exc)[:200]})
            return
        for message in page.get("messages", ()):
            payload = message.get("payload")
            if not isinstance(payload, Mapping):
                continue
            text = str(payload.get("text") or "")[:400]
            if self._is_operator_directive(message, payload):
                self._record_operator_directive(message, text)
                continue
            message_kind = str(message.get("kind") or "").strip().lower()
            if "command_state" in payload or message_kind == "command_state":
                command_state = self._validated_command_state(message, payload)
                if command_state is None:
                    self._emit("router_command_state_rejected", {
                        "reason": "invalid_payload"})
                else:
                    code = command_state["challenge_code"]
                    worker_id = command_state["worker_id"]
                    if (command_state["worker_generation"]
                            != self._worker_generations.get(worker_id)):
                        self._emit("router_command_state_rejected", {
                            "reason": "stale_generation",
                            "challenge_code": code, "worker_id": worker_id})
                        continue
                    handle = self._handles.get(worker_id)
                    if getattr(handle, "challenge_code", None) != code:
                        lease = self._lease_for(code)
                        if lease is None or lease.worker_id != worker_id:
                            self._emit("router_command_state_rejected", {
                                "reason": "inactive_worker",
                                "challenge_code": code, "worker_id": worker_id})
                            continue
                    history = getattr(self, "_command_state_history", None)
                    if history is None:
                        history = []
                        self._command_state_history = history
                    history.append(command_state)
                    del history[:-40]
                    self._emit("router_command_state", command_state)
                if message_kind == "command_state":
                    continue
            update = {
                "seq": message.get("seq"),
                "sender": str(message.get("sender") or ""),
                "challenge_code": str(payload.get("challenge_code") or ""),
                "worker_id": str(payload.get("worker_id") or ""),
                "turn": payload.get("turn"),
                "tool_calls": payload.get("tool_calls"),
                "status": str(payload.get("status") or ""),
                "text": text,
                "message": text[:160],
            }
            self._worker_updates.append(update)
            del self._worker_updates[:-40]
            self._emit("router_worker_message", update)

    @staticmethod
    def _validated_command_state(
            message: Mapping[str, Any],
            payload: Mapping[str, Any]) -> dict[str, Any] | None:
        raw = payload.get("command_state")
        if not isinstance(raw, Mapping) or len(raw) > 24:
            return None
        action = str(raw.get("action") or "").strip().lower()
        if action not in {"continue", "review", "handoff"}:
            return None
        challenge_code = str(payload.get("challenge_code") or "").strip()
        worker_id = str(payload.get("worker_id") or "").strip()
        sender = str(message.get("sender") or "").strip()
        if (not challenge_code or len(challenge_code) > 96
                or not worker_id or len(worker_id) > 96
                or sender != challenge_code):
            return None

        worker_generation = payload.get("worker_generation")
        if (not isinstance(worker_generation, str)
                or re.fullmatch(r"[0-9a-f]{32}", worker_generation) is None):
            return None

        sequence = raw.get("command_sequence")
        if (isinstance(sequence, bool) or not isinstance(sequence, int)
                or sequence < 1 or sequence > 2_147_483_647):
            return None
        counts: dict[str, int] = {}
        for name in ("consecutive_no_progress", "repeat_count",
                     "next_check_in"):
            value = raw.get(name)
            if (isinstance(value, bool) or not isinstance(value, int)
                    or value < 0 or value > 1_000_000):
                return None
            counts[name] = value
        numbers: dict[str, float] = {}
        for name in ("weight", "stall_score", "threshold"):
            value = raw.get(name)
            if (isinstance(value, bool)
                    or not isinstance(value, (int, float))):
                return None
            number = float(value)
            if not math.isfinite(number) or number < 0 or number > 1_000_000:
                return None
            numbers[name] = round(number, 3)
        digests: dict[str, str] = {}
        for name in ("command_digest", "output_digest"):
            value = str(raw.get(name) or "").lower()
            if re.fullmatch(r"[0-9a-f]{64}", value) is None:
                return None
            digests[name] = value
        bounded = {}
        for name, limit in (("reason", 80), ("command_class", 48),
                            ("tool", 32), ("progress_kind", 48)):
            value = raw.get(name)
            if not isinstance(value, str) or len(value) > limit:
                return None
            bounded[name] = value
        mailbox_seq = message.get("seq")
        if (isinstance(mailbox_seq, bool)
                or not isinstance(mailbox_seq, int)
                or mailbox_seq < 0):
            mailbox_seq = None
        return {
            "challenge_code": challenge_code,
            "worker_id": worker_id,
            "worker_generation": worker_generation,
            "mailbox_seq": mailbox_seq,
            "command_sequence": sequence,
            "action": action,
            **bounded, **numbers, **counts, **digests,
        }

    def _clear_command_state(self, challenge_code: str | None,
                             worker_id: str) -> None:
        history = getattr(self, "_command_state_history", None)
        if history is None:
            return
        self._command_state_history = [
            item for item in history
            if not (item.get("worker_id") == worker_id
                    and (challenge_code is None
                         or item.get("challenge_code") == challenge_code))]

    @staticmethod
    def _is_operator_directive(message: Mapping[str, Any],
                               payload: Mapping[str, Any]) -> bool:
        """Report whether a mailbox message is an instruction from the operator."""
        if str(payload.get("operator_directive") or "").strip():
            return True
        return str(message.get("sender") or "") == OPERATOR_SENDER

    def _record_operator_directive(self, message: Mapping[str, Any],
                                   text: str) -> None:
        """Keep an operator instruction and make the commander think again.

        The operator outranks the commander, so a new instruction must not
        wait for the next commander interval: the next tick asks the model
        again with the instruction in the brief.
        """
        directive = {
            "seq": message.get("seq"),
            "text": text[:MAX_OPERATOR_DIRECTIVE_CHARS],
            "at": self._now(),
        }
        self._operator_directives.append(directive)
        del self._operator_directives[:-MAX_OPERATOR_DIRECTIVES]
        self._commander_due = True
        self.metrics["operator_directives"] += 1
        self._emit("router_operator_directive", dict(directive))

    def _commander_advice(
            self, rules: Mapping[str, RouterDecision],
            signals_by_code: Mapping[str, stagnation.StagnationSignals],
    ) -> CommanderAdvice | None:
        """Ask the commander model at most once per interval; keep rules on failure."""
        if self.commander is None or not rules:
            return None
        now = self._now()
        if now - self._last_commander_at < self.commander_interval and not self._commander_due:
            return None
        self._last_commander_at = now
        self._commander_due = False
        brief = self._commander_brief(rules, signals_by_code)
        model = str(getattr(getattr(self.commander, "config", None),
                            "model", "") or "")
        prompt = ""
        prompt_method = getattr(self.commander, "system_prompt", None)
        if callable(prompt_method):
            try:
                prompt = str(prompt_method())[:4000]
            except Exception:
                prompt = ""
        self._emit("commander_requested", {
            "tick": self._ticks, "model": model,
            "challenge_codes": sorted(rules), "brief": brief,
            "system_prompt": prompt})
        # The model call can take up to its own 60s timeout. Publish the tick
        # so the watchdog sees a live heartbeat before that blocking call.
        self._write_status()
        started = time.monotonic()
        try:
            advice = self.commander.advise(brief)
        except CommanderError as exc:
            self.metrics["commander_failures"] += 1
            self._emit("router_commander_failed", {
                "error": str(exc)[:300],
                "duration_seconds": round(time.monotonic() - started, 3)})
            return None
        self.metrics["commander_calls"] += 1
        self._emit("router_commander", {
            "model": advice.model or model,
            "thought": advice.thought[:1200],
            "decisions": [dict(item) for item in advice.decisions][:8],
            "reasoning": advice.reasoning[:8000],
            "content": advice.content[:8000],
            "duration_seconds": (
                advice.duration_seconds if advice.duration_seconds is not None
                else round(time.monotonic() - started, 3)),
            "usage": dict(advice.usage or {}),
        })
        return advice

    def _commander_brief(
            self, rules: Mapping[str, RouterDecision],
            signals_by_code: Mapping[str, stagnation.StagnationSignals],
    ) -> dict[str, Any]:
        """Bound the situation report so one tick cannot grow the prompt."""
        challenges = []
        for code in sorted(signals_by_code):
            challenge = self.board.get_challenge(code)
            if challenge is None:
                continue
            signals = signals_by_code[code]
            budget = self.board.get_budget(code)
            reports = self._reports.get(code, ())
            last = reports[-1] if reports else None
            metadata = challenge_metadata(self.platform, challenge)
            raw_solves = metadata.get(
                "solves_count", metadata.get("solve_count"))
            try:
                platform_solves = int(raw_solves)
            except (TypeError, ValueError):
                platform_solves = None
            challenges.append({
                "code": code,
                "difficulty": challenge.difficulty,
                "points": challenge.points,
                "flags": f"{challenge.correct_flags}/{challenge.flag_count}",
                "platform_solves": platform_solves,
                "status": challenge.status,
                "rule": {"action": rules[code].action,
                         "reason": rules[code].reason[:200]},
                "worker_id": signals.worker_id,
                "seconds_since_progress": round(signals.seconds_since_progress, 1),
                "no_progress_calls": signals.consecutive_no_progress_calls,
                "duplicate_intent": signals.duplicate_intent,
                "context_ratio": round(signals.context_ratio, 3),
                "progress_rate": round(signals.progress_rate, 4),
                "pending_flags": signals.pending_flags,
                "budget_seconds": budget.max_seconds if budget else None,
                "budget_used": budget.used_seconds if budget else None,
                "extensions": budget.extensions if budget else 0,
                "last_report": last.status if last else "",
                "last_summary": str(
                    getattr(last, "output_summary", "") or "")[:200],
            })
        workers = []
        for worker_id, handle in self._handles.items():
            task = getattr(handle, "task", None)
            workers.append({
                "worker_id": worker_id,
                "challenge_code": str(getattr(handle, "challenge_code", "") or ""),
                "alive": bool(getattr(handle, "alive", False)),
                "mode": str(getattr(task, "mode", "") or ""),
                "context_tokens": int(getattr(handle, "context_tokens", 0) or 0),
            })
        counts = Counter(
            challenge.status for challenge in self.board.list_challenges())
        return {
            "elapsed_seconds": round(self._now() - self._started_wall, 1),
            "active_slots": self.active_slots,
            "max_workers": self.max_workers,
            "board": dict(counts),
            "queue": [item.code for item in self.scheduler.next_candidates(limit=20)],
            "challenges": challenges[:20],
            "workers": workers[:self.max_workers],
            "worker_messages": self._worker_updates[-10:],
            "operator_directives": self._operator_directives[-3:],
        }

    def _merge_commander_advice(
            self, advice: CommanderAdvice,
            rules: Mapping[str, RouterDecision],
            signals_by_code: Mapping[str, stagnation.StagnationSignals],
    ) -> dict[str, RouterDecision]:
        """Accept only decisions the rule engine is allowed to delegate."""
        updated: dict[str, RouterDecision] = {}
        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for item in advice.decisions:
            code = str(item.get("challenge_code") or "")
            action = str(item.get("action") or "")
            rule = rules.get(code)
            if rule is None:
                rejected.append({**dict(item), "reason_rejected": "unknown_challenge"})
                continue
            if rule.action in (ACTION_CLOSE, ACTION_VERIFY):
                rejected.append({**dict(item), "reason_rejected": "rule_owned"})
                continue
            signals = signals_by_code.get(code)
            if signals is not None and signals.command_stalled:
                rejected.append({**dict(item), "reason_rejected": "rule_owned"})
                continue
            if action not in COMMANDER_ACTIONS:
                rejected.append({**dict(item), "reason_rejected": "unknown_action"})
                continue
            if action == ACTION_EXTEND:
                if signals is None or not self.scheduler.can_extend(
                        code, signals.progress_rate):
                    rejected.append({**dict(item), "reason_rejected": "extend_not_allowed"})
                    continue
            updated[code] = RouterDecision(
                action=action, challenge_code=code, worker_id=rule.worker_id,
                reason=(str(item.get("reason") or "")[:300] or "commander"))
            accepted.append({"challenge_code": code, "action": action,
                             "reason": updated[code].reason})
        self.metrics["commander_decisions"] += len(accepted)
        self._emit("router_commander_merge", {
            "accepted": accepted[:8], "rejected": rejected[:8],
        })
        return updated

    # ------------------------------------------------------------------
    # periodic global reviewer (D2)
    # ------------------------------------------------------------------
    def _reviewer_pass(self) -> dict[str, Any]:
        """Run one global audit at most once per reviewer interval.

        The reviewer is advice-only.  ``reverify_fact`` is the one action that
        changes durable state, and it goes through the board's own guard, so a
        platform receipt can never be demoted.  Advisory actions are recorded
        for the next commander pass instead of rewriting the schedule from a
        model opinion.  Any failure leaves the tick exactly as it was.
        """
        if self.reviewer is None:
            return {"called": False}
        now = self._now()
        if not is_due(self._reviewer_job, now):
            return {"called": False}
        # Advance the schedule before the blocking call: a slow reviewer must
        # not cause a second audit on the very next tick.
        self._reviewer_job = replace(
            self._reviewer_job, next_run_at=now + self.reviewer_interval)
        self._last_reviewer_at = now
        brief = self._reviewer_brief()
        model = str(getattr(getattr(self.reviewer, "config", None),
                            "model", "") or "")
        prompt = ""
        prompt_method = getattr(self.reviewer, "system_prompt", None)
        if callable(prompt_method):
            try:
                prompt = str(prompt_method())[:4000]
            except Exception:
                prompt = ""
        self._emit("reviewer_requested", {
            "tick": self._ticks, "model": model, "brief": brief,
            "system_prompt": prompt})
        # Publish the tick before the blocking call so the watchdog keeps
        # seeing a live heartbeat while the reviewer thinks.
        self._write_status()
        started = time.monotonic()
        try:
            advice = self.reviewer.advise(brief)
        except CommanderError as exc:
            self.metrics["reviewer_failures"] += 1
            self._emit("router_reviewer_failed", {
                "error": str(exc)[:300],
                "duration_seconds": round(time.monotonic() - started, 3)})
            return {"called": False, "error": str(exc)[:300]}
        self.metrics["reviewer_calls"] += 1
        self._emit("router_reviewer", {
            "model": advice.model or model,
            "thought": advice.thought[:1200],
            "decisions": [dict(item) for item in advice.decisions][:8],
            "duration_seconds": (
                advice.duration_seconds if advice.duration_seconds is not None
                else round(time.monotonic() - started, 3)),
            "usage": dict(advice.usage or {}),
        })
        applied, suggestions, rejected = self._apply_reviewer_advice(advice)
        return {"called": True, "applied": applied,
                "suggestions": suggestions, "rejected": rejected}

    def _reviewer_brief(self) -> dict[str, Any]:
        """Bound the audit input: conclusions first, then board and budget."""
        facts: list[dict[str, Any]] = []
        for fact in self.board.facts():
            if fact.kind in PLATFORM_AUTHORITY_KINDS:
                # A receipt is the platform's verdict; showing it would only
                # tempt the model into an action the board will reject.
                continue
            facts.append({
                "fact_id": fact.fact_id,
                "challenge_code": fact.challenge_code,
                "kind": fact.kind,
                "status": fact.status,
                "epoch": int(fact.epoch),
                "has_evidence": bool(str(fact.evidence_ref or "").strip()),
                "statement": str(fact.statement or "")[:160],
                "source_worker": fact.source_worker,
            })
        # Newest first, capped: an old verdict matters less than a fresh one,
        # and an unbounded list would grow the prompt every tick.
        facts.sort(key=lambda item: (item["status"] != "active",
                                     -int(item["epoch"])))
        challenges: list[dict[str, Any]] = []
        for challenge in self.board.list_challenges():
            reports = self._reports.get(challenge.code, ())
            last = reports[-1] if reports else None
            challenges.append({
                "code": challenge.code,
                "status": challenge.status,
                "points": challenge.points,
                "flags": f"{challenge.correct_flags}/{challenge.flag_count}",
                "epoch": int(challenge.epoch),
                "instance_id": challenge.instance_id,
                "last_report": last.status if last else "",
                "last_summary": str(
                    getattr(last, "output_summary", "") or "")[:160],
            })
        try:
            budget = dict(self.board.budget_totals())
        except Exception:
            budget = {}
        return {
            "elapsed_seconds": round(self._now() - self._started_wall, 1),
            "tick": self._ticks,
            "active_slots": self.active_slots,
            "max_workers": self.max_workers,
            "facts": facts[:40],
            "challenges": challenges[:20],
            "budget": budget,
            "metrics": {key: self.metrics.get(key, 0) for key in (
                "solved", "submits", "handoff", "stagnated",
                "commander_calls", "reviewer_calls")},
        }

    def _apply_reviewer_advice(
            self, advice: ReviewerAdvice
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]],
               list[dict[str, Any]]]:
        """Apply only reverify_fact; record everything else as a suggestion."""
        applied: list[dict[str, Any]] = []
        suggestions: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for item in advice.decisions:
            action = str(item.get("action") or "")
            target = str(item.get("target") or "")
            reason = str(item.get("reason") or "")[:300]
            if action == "reverify_fact":
                try:
                    changed = self.board.mark_fact_reverify(
                        target, reason=reason, actor="reviewer")
                except BoardError as exc:
                    self.metrics["reviewer_rejected"] += 1
                    rejected.append({"target": target, "action": action,
                                     "reason_rejected": str(exc)[:200]})
                    continue
                self.metrics["reviewer_reverified"] += int(changed)
                applied.append({"fact_id": target, "changed": bool(changed),
                                "reason": reason})
                continue
            if action in ADVISORY_ACTIONS:
                self.metrics["reviewer_suggestions"] += 1
                suggestions.append({"target": target, "action": action,
                                    "reason": reason})
                continue
            self.metrics["reviewer_rejected"] += 1
            rejected.append({"target": target, "action": action,
                             "reason_rejected": "unknown_action"})
        self._emit("router_reviewer_merge", {
            "applied": applied[:8], "suggestions": suggestions[:8],
            "rejected": rejected[:8]})
        # Suggestions are visible to the next commander pass through the
        # operator-directive channel's neighbour key; keeping them in one
        # bounded deque avoids a growing prompt.
        if suggestions:
            self._reviewer_suggestions = (
                list(getattr(self, "_reviewer_suggestions", [])) + suggestions
            )[-8:]
        return applied, suggestions, rejected

    def _post_directive(self, challenge_code: str, decision: RouterDecision,
                        signals: stagnation.StagnationSignals) -> None:
        """Deliver a model decision to whichever worker holds the challenge."""
        if self.mailbox is None:
            return
        worker_id = (decision.worker_id
                     or getattr(signals, "worker_id", "") or "")
        try:
            record = self.mailbox.post(
                challenge_code, sender="router", kind="directive",
                payload={"action": decision.action,
                         "reason": decision.reason[:300],
                         "challenge_code": challenge_code,
                         "worker_id": worker_id, "tick": self._ticks})
        except Exception as exc:  # a broken mailbox must not stop the tick
            self._emit("router_directive_failed", {
                "challenge_code": challenge_code, "error": str(exc)[:200]})
            return
        self.metrics["directives"] += 1
        self._emit("router_directive", {
            "challenge_code": challenge_code, "worker_id": worker_id,
            "action": decision.action, "reason": decision.reason[:200],
            "mailbox_seq": record.get("seq") if isinstance(record, Mapping) else None})

    def _mailbox_descriptor(self, challenge_code: str) -> dict[str, str] | None:
        """Name the mailbox a worker for this challenge should poll."""
        if self.mailbox is None:
            return None
        raw = str(getattr(self.mailbox, "path", "") or "")
        if not raw or raw == ":memory:":
            return None
        return {"path": str(Path(raw).expanduser().resolve()),
                "id": str(challenge_code)}

    def _signals(self, challenge) -> stagnation.StagnationSignals:
        now = self._now()
        lease = self._lease_for(challenge.code)
        budget = self.board.get_budget(challenge.code)
        intents = self.board.intents(challenge.code)
        active = [intent for intent in intents if intent.status == INTENT_ACTIVE]
        intent = active[0] if active else (intents[-1] if intents else None)
        signature = intent.signature if intent is not None else ""
        baseline = self._progress_at.get(challenge.code)
        if baseline is None:
            baseline = self._progress_base.get(challenge.code, now)
        elapsed = max(0.0, now - baseline)
        progress_rate = (self._progress_units.get(challenge.code, 0)
                         / max(1.0, now - self._progress_base.get(
                             challenge.code, now)))
        context_tokens = self._context_tokens.get(challenge.code, 0)
        max_tokens = (budget.max_input_tokens if budget is not None
                      else DEFAULT_INPUT_TOKEN_BUDGET)
        context_ratio = (context_tokens / max_tokens) if max_tokens else 0.0
        solved = (challenge.status == CHALLENGE_SOLVED
                  or (challenge.flag_count > 0
                      and challenge.correct_flags >= challenge.flag_count))
        previous = self._last_correct.get(challenge.code, challenge.correct_flags)
        self._last_correct[challenge.code] = challenge.correct_flags
        duplicate = bool(signature) and any(
            item.intent_id != getattr(intent, "intent_id", "")
            and item.signature == signature for item in active)
        stuck = self._last_report.get(challenge.code) == REPORT_STUCK
        current_worker_id = (lease.worker_id if lease else
                             (intent.worker_id if intent else ""))
        current_generation = self._worker_generations.get(current_worker_id)
        command_states = getattr(self, "_command_state_history", ())
        latest_command_state = next(
            (item for item in reversed(command_states)
             if current_generation is not None
             and item.get("worker_generation") == current_generation
             and item.get("challenge_code") == challenge.code
             and item.get("worker_id") == current_worker_id),
            None)
        command_stalled = bool(
            latest_command_state
            and latest_command_state.get("action") == "handoff")
        return stagnation.StagnationSignals(
            challenge_code=challenge.code,
            worker_id=lease.worker_id if lease else (
                intent.worker_id if intent else ""),
            difficulty=challenge.difficulty, flag_count=challenge.flag_count,
            seconds_since_progress=elapsed,
            consecutive_no_progress_calls=self._no_progress.get(challenge.code, 0),
            repeated_signature_count=sum(
                1 for item in intents if item.signature == signature)
            if signature else 0,
            duplicate_intent=duplicate, context_ratio=context_ratio,
            compression_failed=context_ratio >= CONTEXT_HANDOFF_RATIO,
            score_delta=float(challenge.correct_flags - previous),
            already_handoff=self._handoff_recorded(challenge.code), solved=solved,
            command_stalled=command_stalled,
            pending_flags=len(self._pending.get(challenge.code, [])),
            progress_rate=progress_rate,
            budget_extensions=budget.extensions if budget is not None else 0,
            worker_reported_stuck=stuck, stuck=stuck,
            threshold_seconds=(budget.max_seconds if budget is not None else None))

    # ------------------------------------------------------------------
    # handoff
    # ------------------------------------------------------------------
    def handoff(self, challenge_code: str, *, reason: str = "") -> bool:
        code = str(challenge_code or "").strip()
        challenge = self.board.get_challenge(code)
        if challenge is None or challenge.status in TERMINAL_CHALLENGE_STATUSES:
            return False
        self._worker_failures.pop(code, None)
        self._restart_blocked.pop(code, None)
        lease = self._lease_for(code)
        old_worker = lease.worker_id if lease is not None else ""
        old_handle = self._handles.get(old_worker)
        if old_handle is None:
            for worker_id, handle in self._handles.items():
                if str(getattr(handle, "challenge_code", "")) == code:
                    old_worker, old_handle = worker_id, handle
                    break
        try:
            dossier = build_dossier(
                self.board, code,
                reports=list(self._reports.get(code, [])),
                compressor=self._context_compressor)
        except HandoffViolation as exc:
            self._emit("handoff_failed", {"challenge_code": code,
                                          "reason": str(exc)[:300]})
            return False
        # Validate the replacement before touching the running worker.
        new_worker = self._next_free_worker(
            exclude={old_worker} if old_worker else None)
        if new_worker is None:
            self._emit("handoff_deferred", {"challenge_code": code,
                                            "reason": "no free worker slot"})
            return False
        number = len(self.board.intents(code)) + 1
        hypothesis, signature = handoff_intent_fields(dossier, number)
        technique = f"alternate-{number}"
        try:
            validate_new_intent(dossier, signature, technique=technique,
                                hypothesis=hypothesis)
        except HandoffViolation as exc:
            self._emit("handoff_failed", {"challenge_code": code,
                                          "reason": str(exc)[:300]})
            return False
        if old_handle is not None or old_worker:
            self._stop_handle(old_worker, f"handoff: {reason}", release_lease=False)
        for intent in self.board.active_intents(code):
            self.board.touch_intent(intent.intent_id, status=INTENT_SUPERSEDED)
        if lease is not None:
            self.board.release_lease(lease.lease_id, reason=f"handoff: {reason}")
            self._leases_started.pop(lease.lease_id, None)
        intent = self._create_intent(
            challenge, new_worker, hypothesis=hypothesis, technique=technique,
            prefix=signature)
        if intent is None:
            return False
        try:
            new_lease = self.board.acquire_lease(
                code, new_worker,
                ttl_seconds=lease_seconds(self.scheduler, challenge))
        except (LeaseLimitError, LeaseConflictError, BoardError) as exc:
            self._emit("handoff_deferred", {"challenge_code": code,
                                            "reason": str(exc)[:200]})
            return False
        self._leases_started[new_lease.lease_id] = self._now()
        self.board.emit_event("challenge_reassigned", {
            "challenge_code": code, "worker_id": new_worker,
            "lease_id": new_lease.lease_id, "reason": reason})
        if self._start_handle(self._worker_task(
                challenge, new_worker, intent, fresh=True, resume=False,
                dossier=dossier.to_dict())) is None:
            self.board.release_lease(new_lease.lease_id,
                                     reason="handoff_worker_start_failed")
            return False
        self.metrics["handoff"] += 1
        self._handoff_codes.add(code)
        self._emit("handoff", {
            "challenge_code": code, "from_worker": old_worker,
            "to_worker": new_worker, "signature": signature, "reason": reason,
            "confirmed": len(dossier.confirmed_facts),
            "avoid_repeating": list(dossier.avoid_repeating)})
        return True

    # ------------------------------------------------------------------
    # close / park
    # ------------------------------------------------------------------
    def close_finished(self) -> int:
        if self._halted_reason or self._task_finished:
            return 0
        closed = 0
        for challenge in self.board.list_challenges():
            if challenge.status not in {
                    CHALLENGE_SOLVED, CHALLENGE_CLOSED, CHALLENGE_PARKED}:
                continue
            if challenge.status == CHALLENGE_SOLVED:
                # A challenge can be solved on the platform by a replay or
                # another actor; archive it here as well so the knowledge
                # base does not depend on which local path observed the win.
                self._archive_solved_case(challenge.code)
            running = container_maybe_running(challenge)
            if ((challenge.code in self._closed_platform
                 or self._close_recorded(challenge.code)) and not running):
                self._closed_platform.add(challenge.code)
                continue
            if not running:
                self._closed_platform.add(challenge.code)
                continue
            try:
                receipt = self.platform.close(challenge.code)
            except PlatformError as exc:
                if (exc.category == ERROR_INVALID_STATE
                        and NOT_RUNNING_RE.search(exc.message)):
                    receipt = {"closed": True, "already_stopped": True}
                else:
                    self._handle_platform_error("close", exc, code=challenge.code)
                    if self._halted_reason or self._task_finished:
                        return closed
                    continue
            self.board.upsert_challenges([replace(
                challenge, container_status="stopped", container_addr=None)])
            self._closed_platform.add(challenge.code)
            self.metrics["closed"] += 1
            closed += 1
            self._emit("platform_close", {
                "challenge_code": challenge.code, "ok": True,
                "status": challenge.status,
                "already_stopped": bool(receipt.get("already_stopped"))})
        return closed

    def _close_solved(self, challenge_code: str, reason: str) -> None:
        challenge = self.board.get_challenge(challenge_code)
        if challenge is None:
            return
        if challenge.status != CHALLENGE_SOLVED:
            self.board.set_challenge_status(challenge_code, CHALLENGE_SOLVED,
                                            reason=reason)
        self._archive_solved_case(challenge_code)
        self._stop_workers(challenge_code, reason="solved")
        self._pending.pop(challenge_code, None)
        self._submission_recovery.discard(challenge_code)

    def _archive_solved_case(self, challenge_code: str) -> None:
        """Write or refresh a reusable case card, without copying flag values."""
        archive_solved_case(
            challenge_code,
            board=self.board,
            reports=self._reports.get(challenge_code, ()),
            repo_root=_REPO_ROOT,
            emit=self._emit,
            safe_dir_name=safe_challenge_dir_name,
            board_error_types=(BoardError,),
        )

    def _park(self, challenge_code: str, reason: str) -> None:
        challenge = self.board.get_challenge(challenge_code)
        if challenge is None or challenge.status in TERMINAL_CHALLENGE_STATUSES:
            return
        lease = self._lease_for(challenge_code)
        self._stop_workers(challenge_code, reason=f"park: {reason}",
                           release_lease=False)
        if lease is not None:
            self.board.release_lease(lease.lease_id, reason=f"park: {reason}")
        self.board.set_challenge_status(challenge_code, CHALLENGE_PARKED,
                                        reason=reason)
        self._parked_at[challenge_code] = self._now()
        self._parked_reason[challenge_code] = str(reason)
        self._local_codes.discard(challenge_code)
        self._submission_recovery.discard(challenge_code)
        self._pending.pop(challenge_code, None)
        self._start_failures.pop(challenge_code, None)
        self._start_retry_at.pop(challenge_code, None)
        self._worker_failures.pop(challenge_code, None)
        self._restart_blocked.pop(challenge_code, None)
        self._emit("challenge_parked", {"challenge_code": challenge_code,
                                        "reason": reason})

    def _close_recorded(self, challenge_code: str) -> bool:
        return close_recorded(self.board.events(kind="platform_close"),
                              challenge_code)

    def _handoff_recorded(self, challenge_code: str) -> bool:
        if challenge_code in self._handoff_codes:
            return True
        if not handoff_recorded(self.board.events(kind="handoff"),
                                challenge_code):
            return False
        self._handoff_codes.add(challenge_code)
        return True

    # ------------------------------------------------------------------
    # reap / recovery
    # ------------------------------------------------------------------
    def reap(self) -> None:
        by_code = {lease.challenge_code: lease for lease in self.board.active_leases()}
        for worker_id, handle in list(self._handles.items()):
            code = str(getattr(handle, "challenge_code", ""))
            challenge = self.board.get_challenge(code)
            if (challenge is None
                    or challenge.status in TERMINAL_CHALLENGE_STATUSES
                    or challenge.status == CHALLENGE_PARKED):
                self._stop_handle(worker_id, "challenge_terminal",
                                  release_lease=True)
                continue
            mode = str(getattr(getattr(handle, "task", None), "mode", ""))
            if worker_id in self._scouts or mode == "local":
                # Scouts and local solvers hold no lease; they are allowed to
                # run while an interactive solver owns the active slot.
                continue
            lease = by_code.get(code)
            authority_lost = (lease is None or lease.worker_id != worker_id)
            if authority_lost and bool(getattr(handle, "alive", False)):
                # Stop live duplicate work, but let a dead handle be polled:
                # its result file may hold the last flag or evidence.
                self._stop_handle(
                    worker_id, "lease_missing" if lease is None
                    else "lease_reassigned", release_lease=False)
        if len(self._handles) > self.max_workers:
            for worker_id in list(self._handles)[self.max_workers:]:
                self._stop_handle(worker_id, "worker_slot_limit",
                                  release_lease=True)

    def _finalize_dead_handles(self) -> None:
        for worker_id, handle in list(self._handles.items()):
            if bool(getattr(handle, "alive", True)):
                continue
            if self._handle_started_tick.get(worker_id) == self._ticks:
                # Started after this tick's poll; read its result next tick.
                continue
            challenge = self.board.get_challenge(handle.challenge_code)
            keep_session = (challenge is not None
                            and challenge.status == CHALLENGE_OPEN
                            and self._has_prior_context(handle.challenge_code))
            self._stop_handle(worker_id, "worker_exited",
                              release_lease=not keep_session)

    def _finalize_handle(self, worker_id: str, *, reason: str) -> None:
        self._stop_handle(worker_id, reason, release_lease=True)

    def _has_prior_context(self, challenge_code: str) -> bool:
        """True when a challenge already has durable evidence to resume."""
        code = str(challenge_code or "")
        for report in self._reports.get(code, ()):
            if (report.status != REPORT_ERROR
                    and (report.facts or report.flags or report.commands)):
                return True
        try:
            return bool(self.board.facts(code))
        except Exception:
            return False

    def _stop_handle(self, worker_id: str, reason: str, *,
                     release_lease: bool) -> None:
        handle = self._handles.get(worker_id)
        if not worker_id or handle is None:
            return
        generation = self._worker_generations.get(worker_id, "")
        code = _terminal_text(getattr(handle, "challenge_code", ""), 256)
        now = self._now()
        run_started = _nonnegative_finite(
            self._worker_work_since.get(worker_id))
        run_elapsed = (max(0.0, now - run_started)
                       if run_started is not None else 0.0)
        reported_elapsed = _nonnegative_finite(
            self._worker_elapsed.get(worker_id, 0.0)) or 0.0
        matching_lease = None
        if code:
            try:
                candidate = self._lease_for(code)
            except Exception:
                candidate = None
            if candidate is not None and candidate.worker_id == worker_id:
                matching_lease = candidate
        terminal = self._terminal_worker_snapshot(
            worker_id, handle, reason, generation=generation)
        lease_started = _nonnegative_finite(
            self._leases_started.get(matching_lease.lease_id)
            if matching_lease is not None else None)
        if lease_started is not None:
            session_elapsed = max(0.0, now - lease_started)
        else:
            session_elapsed = max(run_elapsed, reported_elapsed)
        terminal["elapsed_seconds"] = round(
            _nonnegative_finite(session_elapsed) or 0.0, 3)
        if code:
            try:
                challenge = self.board.get_challenge(code)
            except Exception:
                challenge = None
            if challenge is not None:
                try:
                    summary = self._worker_summary(
                        handle, challenge, matching_lease)
                    terminal["summary"] = _bounded_terminal_summary(
                        summary, _terminal_base_summary(
                            worker_id, terminal))
                except Exception:
                    pass
        self._pause_worker_work(worker_id)
        terminal["work_seconds"] = round(
            self._worker_work_total(worker_id), 3)
        # Publish the terminal snapshot before removing the handle so a
        # concurrent projection can only observe live or terminal state.
        self._last_workers[worker_id] = terminal
        self._handles.pop(worker_id, None)
        self._worker_generations.pop(worker_id, None)
        self._scouts.pop(worker_id, None)
        self._handle_started_tick.pop(worker_id, None)
        self._worker_elapsed.pop(worker_id, None)
        self._clear_command_state(code or None, worker_id)
        try:
            handle.stop(reason)
        except Exception:
            pass
        if bool(getattr(handle, "alive", False)):
            try:
                handle.kill()
            except Exception:
                pass
        self._emit("worker_stopped", {
            "challenge_code": code, "worker_id": worker_id,
            "reason": _terminal_text(reason, 500),
            "state": terminal["state"], "work_dir": terminal["work_dir"],
            "mode": terminal["mode"], "intent_id": terminal["intent_id"],
            "elapsed_seconds": terminal["elapsed_seconds"],
            "work_seconds": terminal["work_seconds"],
            "context_tokens": terminal["context_tokens"],
            "generation": terminal["generation"],
            "stopped_at": terminal["stopped_at"],
            "summary": terminal["summary"]})
        if release_lease and code:
            lease = self._lease_for(code)
            if lease is not None and lease.worker_id == worker_id:
                self.board.release_lease(lease.lease_id, reason=reason)
                self._leases_started.pop(lease.lease_id, None)

    def _terminal_worker_snapshot(
            self, worker_id: str, handle: Any, reason: str, *,
            generation: str) -> dict[str, Any]:
        """Freeze the last observable state without retaining a live handle."""
        task = getattr(handle, "task", None)
        code = _terminal_text(
            getattr(handle, "challenge_code", ""), 256)
        mode = _terminal_text(
            getattr(task, "mode", "solve"), 64, "solve") or "solve"
        intent_id = _terminal_text(getattr(task, "intent_id", ""), 512)
        work_dir = _terminal_text(
            getattr(task, "work_dir", ""),
            MAX_TERMINAL_WORK_DIR_CHARS).strip()
        stop_reason = _terminal_text(reason, 500)
        state = _TERMINAL_REASON_STATES.get(stop_reason, "stopped")
        fields = {
            "challenge_code": code,
            "mode": mode,
            "intent_id": intent_id,
            "work_dir": work_dir,
        }
        summary = _terminal_base_summary(worker_id, fields)
        summary.update({
            "hypothesis": _terminal_text(
                getattr(task, "hypothesis", ""), 600),
            "technique": _terminal_text(
                getattr(task, "technique", ""), 200),
        })
        tokens = _context_token_count(
            getattr(handle, "context_tokens", 0))
        return {
            "worker_id": worker_id,
            "state": state,
            "mode": mode,
            "alive": False,
            "pid": None,
            "challenge_code": code,
            "intent_id": intent_id,
            "work_dir": work_dir,
            "elapsed_seconds": 0.0,
            "work_seconds": round(self._worker_work_total(worker_id), 3),
            "context_tokens": tokens,
            "summary": _bounded_terminal_summary(summary, summary),
            "generation": _terminal_text(
                generation or getattr(task, "worker_generation", ""), 128),
            "stop_reason": stop_reason,
            "stopped_at": round(time.time(), 3),
        }

    def _restore_terminal_workers(self) -> None:
        """Restore terminal Workers from matching status plus the event ledger."""
        persisted = self._restore_status_terminal_workers()
        self._restore_ledger_terminal_workers(persisted)

    def _restore_status_terminal_workers(self) -> dict[str, dict[str, Any]]:
        """Read bounded, uniquely slotted rows from the matching status file."""
        if self.status_path is None:
            return {}
        try:
            previous = json.loads(
                self.status_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, RecursionError):
            return {}
        if not isinstance(previous, dict):
            return {}
        previous_db = previous.get("db")
        board_db = str(getattr(self.board, "path", "") or "")
        if (not isinstance(previous_db, str)
                or len(previous_db) > 32768
                or "\x00" in previous_db):
            return {}
        try:
            if Path(previous_db.strip()).resolve() != Path(board_db).resolve():
                return {}
        except (OSError, ValueError, RuntimeError):
            return {}
        rows = previous.get("workers")
        if not isinstance(rows, list):
            return {}
        allowed = set(self.worker_ids)
        unique: dict[str, dict[str, Any]] = {}
        scan_limit = max(1, len(self.worker_ids)) * 4
        for raw in rows[:scan_limit]:
            if not isinstance(raw, dict):
                continue
            worker_id = raw.get("worker_id")
            if (not isinstance(worker_id, str)
                    or worker_id not in allowed
                    or worker_id in unique):
                continue
            unique[worker_id] = raw
            restored = self._restored_terminal_snapshot(raw)
            if restored is not None:
                self._last_workers[worker_id] = restored
            if len(unique) >= len(self.worker_ids):
                break
        return unique

    def _restore_ledger_terminal_workers(
            self, persisted: Mapping[str, Mapping[str, Any]]) -> None:
        """Pair durable Worker events and overlay the last stopped session."""
        loaded: dict[str, list[dict[str, Any]]] = {}
        for kind in ("worker_started", "worker_report", "worker_stopped"):
            try:
                loaded[kind] = list(self.board.events(kind=kind))
            except Exception:
                loaded[kind] = []
        stopped = loaded["worker_stopped"]
        if not stopped:
            return
        allowed = set(self.worker_ids)
        events: list[tuple[int, str, dict[str, Any]]] = []
        for kind in ("worker_started", "worker_report", "worker_stopped"):
            for event in loaded[kind]:
                payload = event.get("payload")
                worker_id = (
                    payload.get("worker_id")
                    if isinstance(payload, Mapping) else None)
                if (not isinstance(worker_id, str)
                        or worker_id not in allowed):
                    continue
                try:
                    seq = int(event.get("seq"))
                except (TypeError, ValueError):
                    continue
                events.append((seq, kind, {
                    "seq": seq,
                    "payload": dict(payload),
                    "created_at": event.get("created_at"),
                }))
        events.sort(key=lambda item: item[0])
        sessions: dict[str, dict[str, Any]] = {}
        for _seq, kind, event in events:
            worker_id = str(event["payload"]["worker_id"])
            if kind == "worker_started":
                sessions[worker_id] = {
                    "started": event, "report": None, "stopped": None}
            elif kind == "worker_report":
                session = sessions.setdefault(
                    worker_id,
                    {"started": None, "report": None, "stopped": None})
                session["report"] = event
            else:
                session = sessions.setdefault(
                    worker_id,
                    {"started": None, "report": None, "stopped": None})
                session["stopped"] = event
        for worker_id, session in sessions.items():
            if session["stopped"] is None:
                if session["started"] is not None:
                    self._last_workers.pop(worker_id, None)
                continue
            raw = self._ledger_terminal_row(
                worker_id, session, persisted.get(worker_id, {}))
            restored = self._restored_terminal_snapshot(raw)
            if restored is not None:
                self._last_workers[worker_id] = restored

    def _ledger_terminal_row(
            self, worker_id: str, session: Mapping[str, Any],
            persisted: Mapping[str, Any]) -> dict[str, Any]:
        started_event = session.get("started") or {}
        report_event = session.get("report") or {}
        stopped_event = session.get("stopped") or {}
        started = started_event.get("payload") or {}
        report = report_event.get("payload") or {}
        stopped = stopped_event.get("payload") or {}

        def first_text(name: str, limit: int, default: str = "") -> str:
            for source in (stopped, started, persisted):
                value = source.get(name)
                if (isinstance(value, (str, int, float, bool))
                        and str(value).strip()):
                    return _terminal_text(value, limit)
            return default

        work_dir = first_text(
            "work_dir", MAX_TERMINAL_WORK_DIR_CHARS).strip()
        reason = _terminal_text(
            stopped.get("reason") or stopped.get("stop_reason"), 500)
        state = stopped.get("state")
        if (not isinstance(state, str)
                or state.lower() not in _TERMINAL_WORKER_STATES):
            state = _TERMINAL_REASON_STATES.get(reason, "stopped")

        token_values = [
            _context_token_count(source.get("context_tokens"))
            if "context_tokens" in source else None
            for source in (stopped, report, started)
        ]
        tokens = next(
            (value for value in token_values if value), 0)
        if not any("context_tokens" in source
                   for source in (stopped, report, started)):
            tokens = _context_token_count(persisted.get("context_tokens"))
        elapsed = _nonnegative_finite(stopped.get("elapsed_seconds"))
        if elapsed is None:
            stop_at = _nonnegative_finite(stopped_event.get("created_at"))
            start_at = _nonnegative_finite(started_event.get("created_at"))
            elapsed = (max(0.0, stop_at - start_at)
                       if stop_at is not None and start_at is not None else 0.0)
        summary: dict[str, Any] = {}
        for source in (persisted.get("summary"), stopped.get("summary")):
            if isinstance(source, Mapping):
                summary.update(source)
        summary.setdefault("challenge_code", first_text("challenge_code", 256))
        summary.setdefault("worker_id", worker_id)
        summary.setdefault("mode", first_text("mode", 64, "solve"))
        summary.setdefault("intent_id", first_text("intent_id", 512))
        summary.setdefault("hypothesis", _terminal_text(
            started.get("hypothesis"), 600))
        summary.setdefault("technique", _terminal_text(
            started.get("technique"), 200))
        summary.setdefault("work_dir", work_dir)
        report_summary = report.get("summary")
        if isinstance(report_summary, str) and report_summary:
            summary.setdefault("last_summary", report_summary[:800])
        ordered_summary = {
            "challenge_code": first_text("challenge_code", 256),
            "worker_id": worker_id,
            "mode": first_text("mode", 64, "solve") or "solve",
            "intent_id": first_text("intent_id", 512),
            "work_dir": work_dir,
        }
        for key, value in summary.items():
            if key not in ordered_summary:
                ordered_summary[key] = value
        work_seconds = _nonnegative_finite(stopped.get("work_seconds"))
        if work_seconds is None:
            work_seconds = _nonnegative_finite(
                persisted.get("work_seconds"))
        return {
            "worker_id": worker_id,
            "state": state,
            "mode": first_text("mode", 64, "solve") or "solve",
            "challenge_code": first_text("challenge_code", 256),
            "intent_id": first_text("intent_id", 512),
            "work_dir": work_dir,
            "elapsed_seconds": elapsed,
            "work_seconds": work_seconds,
            "context_tokens": tokens,
            "summary": ordered_summary,
            "generation": first_text("generation", 128),
            "stop_reason": reason,
            "stopped_at": stopped_event.get("created_at"),
        }

    def _restored_terminal_snapshot(
            self, raw: Any) -> dict[str, Any] | None:
        """Validate one persisted terminal row before retaining it."""
        if not isinstance(raw, dict):
            return None
        worker_id = raw.get("worker_id")
        if (not isinstance(worker_id, str)
                or worker_id not in self.worker_ids):
            return None
        state = str(raw.get("state") or "").lower()
        if state not in _TERMINAL_WORKER_STATES:
            return None
        fields: dict[str, str] = {}
        for name, limit, default in (
                ("work_dir", MAX_TERMINAL_WORK_DIR_CHARS, ""),
                ("mode", 64, "reserve"),
                ("challenge_code", 256, ""),
                ("intent_id", 512, ""),
                ("generation", 128, ""),
                ("stop_reason", 500, "")):
            fields[name] = _terminal_text(raw.get(name), limit, default)
        fields["work_dir"] = fields["work_dir"].strip()
        if not fields["work_dir"]:
            return None
        base_summary = _terminal_base_summary(worker_id, fields)
        summary_value = (
            dict(raw["summary"])
            if isinstance(raw.get("summary"), Mapping) else {})
        summary_value.update(base_summary)
        summary = _bounded_terminal_summary(summary_value, base_summary)
        elapsed_number = _nonnegative_finite(raw.get("elapsed_seconds")) or 0.0
        work_seconds = self._worker_work_total(worker_id)
        event_work = _nonnegative_finite(raw.get("work_seconds"))
        if event_work is not None:
            work_seconds = max(work_seconds, event_work)
        context_tokens = _context_token_count(raw.get("context_tokens"))
        stopped_at = raw.get("stopped_at")
        if isinstance(stopped_at, bool) or not isinstance(
                stopped_at, (int, float)):
            stopped_at = None
        else:
            try:
                if not math.isfinite(float(stopped_at)):
                    stopped_at = None
            except (OverflowError, ValueError):
                stopped_at = None
        return {
            "worker_id": worker_id,
            "state": state,
            "mode": fields["mode"],
            "alive": False,
            "pid": None,
            "challenge_code": fields["challenge_code"],
            "intent_id": fields["intent_id"],
            "work_dir": fields["work_dir"],
            "elapsed_seconds": round(max(0.0, elapsed_number), 3),
            "work_seconds": round(work_seconds, 3),
            "context_tokens": context_tokens,
            "summary": summary,
            "generation": fields["generation"],
            "stop_reason": fields["stop_reason"],
            "stopped_at": stopped_at,
        }

    def _stop_workers(self, challenge_code: str, *, reason: str,
                      release_lease: bool = True) -> None:
        for worker_id, handle in list(self._handles.items()):
            if str(getattr(handle, "challenge_code", "")) == challenge_code:
                self._stop_handle(worker_id, reason, release_lease=release_lease)

    def _pause_worker_work(self, worker_id: str) -> None:
        """Freeze one worker's active clock when its handle stops."""
        started = self._worker_work_since.pop(worker_id, None)
        if started is None:
            return
        elapsed = max(0.0, self._now() - started)
        if elapsed <= 0:
            return
        total = self._worker_work.get(worker_id, 0.0) + elapsed
        self._worker_work[worker_id] = total
        self._persist_worker_work(worker_id, total)

    def _persist_worker_work(self, worker_id: str, seconds: float) -> None:
        try:
            self.board.set_worker_work_seconds(worker_id, seconds)
        except Exception:
            # Telemetry must never interrupt dispatch.
            pass

    def _flush_worker_work(self) -> None:
        """Checkpoint running totals so a restart loses at most half a minute."""
        now = self._now()
        if now - self._worker_work_flushed_at < 30.0:
            return
        self._worker_work_flushed_at = now
        for worker_id, started in list(self._worker_work_since.items()):
            total = self._worker_work.get(worker_id, 0.0) + max(0.0, now - started)
            self._persist_worker_work(worker_id, total)

    def _worker_work_total(self, worker_id: str) -> float:
        total = self._worker_work.get(worker_id, 0.0)
        started = self._worker_work_since.get(worker_id)
        if started is not None:
            total += max(0.0, self._now() - started)
        return total

    def _recover(self) -> None:
        """Adopt board leases after a restart without repeating platform calls."""
        if self._halted_reason or self._task_finished:
            return
        leases = list(self.board.active_leases())
        leases_by_id = {lease.lease_id: lease for lease in leases}
        pending_submission_close_ids = set(self._pending_submission_closes)
        for lease_id, code in list(self._pending_submission_closes.items()):
            lease = leases_by_id.get(lease_id)
            if lease is None:
                continue
            try:
                self._end_temporary_submission_instance(
                    code, lease, reason="recovery_submission_lease")
            except Exception:
                pass
        if self._now() < self._capacity_until:
            return
        recovered = 0
        for lease in leases:
            if self._halted_reason or self._task_finished:
                return
            code = lease.challenge_code
            if lease.worker_id.startswith("submission:"):
                if lease.lease_id in pending_submission_close_ids:
                    continue
                owner = self.board.submission_instance_owner(lease.lease_id)
                if owner is None:
                    self._emit("submission_lease_owner_unknown", {
                        "challenge_code": code,
                        "lease_id": lease.lease_id})
                    continue
                alive = process_is_alive(
                    int(owner.get("pid") or 0),
                    str(owner.get("process_token") or ""))
                if alive is not False:
                    continue
                closed = self._end_temporary_submission_instance(
                    code, lease, reason="recovery_submission_lease")
                if closed:
                    self._emit("submission_lease_recovered", {
                        "challenge_code": code, "lease_id": lease.lease_id})
                continue
            if any(str(getattr(handle, "challenge_code", "")) == code
                   for handle in self._handles.values()):
                continue
            challenge = self.board.get_challenge(code)
            if (challenge is None
                    or challenge.status in TERMINAL_CHALLENGE_STATUSES
                    or challenge.status == CHALLENGE_PARKED):
                self.board.release_lease(lease.lease_id, reason="recovery_terminal")
                continue
            provisioning = self._provisioning.get(code)
            if (provisioning is not None and provisioning.done()
                    and self._container_ready(challenge)):
                self._provisioning.pop(code, None)
                self._provision_started.pop(code, None)
            if self._start_retry_at.get(code, 0.0) > self._now():
                continue
            if not self._container_ready(challenge):
                # A restarted router loses the old provisioning thread. Start
                # a fresh one and keep the lease; releasing it here would
                # throw away the worker's assignment on every restart.
                try:
                    ready = self._ensure_container(challenge)
                except PlatformError as exc:
                    self.board.release_lease(
                        lease.lease_id,
                        reason=f"recovery_start_failed:{exc.category}")
                    self._handle_platform_error("start", exc, code=code)
                    if self._halted_reason or self._task_finished:
                        return
                    self._emit("recovery_released", {
                        "challenge_code": code,
                        "reason": f"start_failed:{exc.category}"})
                    continue
                if not ready:
                    continue  # the background start will continue next tick
                challenge = self.board.get_challenge(code) or challenge
            challenge = self._ensure_vpn(challenge)
            if self._vpn_pending(challenge):
                continue
            # A lease created by this process is a fresh assignment whose
            # container was still starting. A lease from the durable board
            # after a restart resumes the existing work instead.
            fresh = (lease.lease_id in self._fresh_leases
                     or code in self._force_fresh)
            intents = self.board.active_intents(code)
            intent = next((item for item in intents
                           if item.worker_id == lease.worker_id), None)
            if intent is None:
                # An intent belongs to the worker that created it. Reusing
                # another worker's intent makes reports and status point at
                # the wrong owner, so supersede stale intents and create one
                # for the worker that actually holds the lease.
                for item in intents:
                    self.board.touch_intent(item.intent_id,
                                            status=INTENT_SUPERSEDED)
                attempt = len(self.board.intents(code)) + 1
                if fresh:
                    plan = self._plan_for(challenge)
                    hypothesis = plan.mission(attempt)
                    technique = plan.technique_for(attempt)
                    prefix = f"{plan.technique}:{code}:{attempt}"
                else:
                    hypothesis = "resume work from the board state"
                    technique = "resume"
                    prefix = f"resume:{code}"
                intent = self._create_intent(
                    challenge, lease.worker_id, hypothesis=hypothesis,
                    technique=technique, prefix=prefix)
            if intent is None:
                self.board.release_lease(lease.lease_id, reason="recovery_no_intent")
                continue
            task = self._worker_task(challenge, lease.worker_id, intent,
                                     fresh=fresh, resume=not fresh)
            if self._start_handle(task) is None:
                self.board.release_lease(lease.lease_id,
                                         reason="recovery_worker_failed")
                continue
            self._leases_started[lease.lease_id] = self._now()
            self._fresh_leases.discard(lease.lease_id)
            recovered += 1
            self._emit("recovered_lease", {
                "challenge_code": code, "worker_id": lease.worker_id,
                "container_status": challenge.container_status})
        if recovered:
            self.metrics["recovered"] += recovered

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _dependencies_for(self, code: str) -> tuple[str, ...]:
        if code in self._dependency_cache:
            return self._dependency_cache[code]
        getter = getattr(self.platform, "challenge_metadata", None)
        if not callable(getter):
            self._dependency_cache[code] = ()
            return ()
        try:
            raw = getter(code)
        except Exception:
            self._dependency_cache[code] = ()
            return ()
        if not isinstance(raw, Mapping):
            self._dependency_cache[code] = ()
            return ()
        value: Any = None
        for key in ("prerequisites", "prereqs", "depends_on", "requires",
                    "dependencies", "unlock_after"):
            if raw.get(key) not in (None, "", [], {}):
                value = raw.get(key)
                break
        if isinstance(value, str):
            items = [item.strip() for item in value.split(",")]
        elif isinstance(value, (list, tuple, set)):
            items = [str(item).strip() for item in value]
        else:
            items = []
        dependencies = tuple(dict.fromkeys(item for item in items if item and item != code))
        self._dependency_cache[code] = dependencies
        return dependencies

    def _worker_summary(self, handle, challenge, lease) -> dict[str, Any]:
        """A compact, router-owned brief for one worker and challenge."""
        task = getattr(handle, "task", None)
        metadata = getattr(task, "challenge", None) or {}
        if not isinstance(metadata, Mapping):
            metadata = {}
        reports = self._reports.get(challenge.code, [])
        facts = []
        try:
            facts = self.board.facts(challenge.code)
        except Exception:
            pass
        commands = []
        for report in reports[-8:]:
            commands.extend(
                _terminal_text(command, MAX_TERMINAL_COMMAND_CHARS)
                for command in report.commands[-8:])
        tools = []
        for command in commands:
            token = command.strip().split(maxsplit=1)[0].lower()
            if token and token not in tools:
                tools.append(token)
        return {
            "challenge_code": _terminal_text(challenge.code, 256),
            "name": _terminal_text(metadata.get("name"), 200),
            "category": _terminal_text(metadata.get("category"), 80),
            "description": _terminal_text(
                metadata.get("description") or challenge.description, 2000),
            "scenario": _terminal_text(
                metadata.get("description") or challenge.description, 600),
            "difficulty": challenge.difficulty,
            "points": int(challenge.points),
            "flag_count": int(challenge.flag_count),
            "correct_flags": int(challenge.correct_flags),
            "status": challenge.status,
            "worker_id": str(getattr(handle, "worker_id", "")),
            "mode": str(getattr(task, "mode", "solve")),
            "intent_id": str(getattr(task, "intent_id", "")),
            "hypothesis": _terminal_text(
                getattr(task, "hypothesis", ""), 600),
            "technique": _terminal_text(
                getattr(task, "technique", ""), 200),
            "attempts": len(reports),
            "tool_calls": sum(len(report.commands) for report in reports),
            "tools": tools[:20],
            "commands": commands[-10:],
            "facts": [
                _terminal_text(fact.statement, 500)
                for fact in facts[-8:]
            ],
            "last_summary": (
                _terminal_text(reports[-1].output_summary, 800)
                if reports else ""),
            "work_dir": _terminal_text(
                getattr(task, "work_dir", ""),
                MAX_TERMINAL_WORK_DIR_CHARS),
            "lease_id": lease.lease_id if lease is not None else "",
        }

    def status_snapshot(self) -> dict[str, Any]:
        """A JSON-safe, read-only view for the local web console."""
        try:
            challenges = self.board.list_challenges()
            leases = self.board.active_leases()
        except Exception:
            challenges, leases = [], []
        counts = Counter(challenge.status for challenge in challenges)
        leased = {lease.challenge_code for lease in leases}
        workers = []
        for worker_id in self.worker_ids:
            handle = self._handles.get(worker_id)
            lease = next((item for item in leases if item.worker_id == worker_id), None)
            if handle is None and worker_id in self._last_workers:
                terminal = dict(self._last_workers[worker_id])
                work_seconds = self._worker_work_total(worker_id)
                restored_work = _nonnegative_finite(
                    terminal.get("work_seconds"))
                if restored_work is not None:
                    work_seconds = max(work_seconds, restored_work)
                terminal["work_seconds"] = round(work_seconds, 3)
                workers.append(terminal)
                continue
            process = getattr(handle, "process", None)
            task = getattr(handle, "task", None)
            mode = _terminal_text(
                getattr(task, "mode", "solve"), 64, "solve") or "solve"
            challenge_code = _terminal_text(
                lease.challenge_code if lease else
                getattr(handle, "challenge_code", ""), 256)
            work_dir = _terminal_text(
                getattr(task, "work_dir", ""),
                MAX_TERMINAL_WORK_DIR_CHARS)
            intent_id = _terminal_text(
                getattr(task, "intent_id", ""), 512)
            challenge = self.board.get_challenge(
                (lease.challenge_code if lease else
                 str(getattr(handle, "challenge_code", ""))))
            alive = bool(getattr(handle, "alive", False)) if handle else False
            summary: dict[str, Any] = {}
            if handle is not None and challenge is not None:
                try:
                    raw_summary = self._worker_summary(
                        handle, challenge, lease)
                    summary = _bounded_terminal_summary(
                        raw_summary, _terminal_base_summary(
                            worker_id, {
                                "challenge_code": challenge_code,
                                "mode": mode,
                                "intent_id": intent_id,
                                "work_dir": work_dir,
                            }))
                except Exception:
                    summary = _terminal_base_summary(
                        worker_id, {
                            "challenge_code": challenge_code,
                            "mode": mode,
                            "intent_id": intent_id,
                            "work_dir": work_dir,
                        })
            workers.append({
                "worker_id": worker_id,
                "state": ("exited" if handle is not None and not alive
                          else "scouting" if worker_id in self._scouts
                          else "local" if mode == "local"
                          else "running" if handle is not None
                          else "starting" if lease is not None else "reserve"),
                "mode": (mode if handle is not None
                         else "solve" if lease is not None else "reserve"),
                "alive": bool(getattr(handle, "alive", False)) if handle else False,
                "pid": getattr(process, "pid", None) if process else None,
                "challenge_code": challenge_code,
                "intent_id": intent_id,
                "work_dir": work_dir,
                "elapsed_seconds": round(max(0.0, self._now() - self._leases_started.get(
                    lease.lease_id, self._now())) if lease else 0.0, 3),
                "work_seconds": round(self._worker_work_total(worker_id), 3),
                "context_tokens": _context_token_count(
                    getattr(handle, "context_tokens", 0)),
                "summary": summary,
            })
        return {
            "schema": 1,
            "pid": os.getpid(),
            "started_at": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(self._started_wall)),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "updated_ts": time.time(),
            "uptime_seconds": round(max(0.0, time.time() - self._started_wall), 3),
            "tick": self._ticks,
            "halted": self._halted_reason,
            "task_finished": self._task_finished,
            "keep_alive": self.keep_alive,
            "stopped": bool(self._stop_requested or self._finished),
            "phase": self._phase,
            "phase_seconds": round(max(0.0, time.time() - self._phase_started), 3),
            "provisioning": [{
                "challenge_code": code,
                "age_seconds": round(max(
                    0.0, time.time() - self._provision_started.get(code, 0.0)), 3),
                "done": bool(future.done()),
            } for code, future in self._provisioning.items()],
            "active_slots": self.active_slots,
            "max_workers": self.max_workers,
            "dynamic_workers": self.dynamic_workers,
            "active_workers": len(self._handles),
            "scouts": len(self._scouts),
            "active_leases": len(leases),
            "worker_timeout_seconds": self.worker_timeout_seconds,
            "db": str(getattr(self.board, "path", "")),
            "status_path": str(self.status_path or ""),
            "metrics": dict(self.metrics),
            "counts": dict(sorted(counts.items())),
            "queue": [challenge.code for challenge in challenges
                      if challenge.status == "open"
                      and challenge.code not in leased],
            "workers": workers,
            "leases": [{
                "lease_id": lease.lease_id,
                "challenge_code": lease.challenge_code,
                "worker_id": lease.worker_id,
                "acquired_at": lease.acquired_at,
                "expires_at": lease.expires_at,
                "status": lease.status,
            } for lease in leases],
            "challenges": [{
                "code": challenge.code,
                "difficulty": challenge.difficulty,
                "points": challenge.points,
                "flag_count": challenge.flag_count,
                "correct_flags": challenge.correct_flags,
                "status": challenge.status,
                "container_status": challenge.container_status,
                "container_addr": challenge.container_addr,
                "assigned_worker": challenge.assigned_worker,
                "lease_id": challenge.lease_id,
                "prerequisites": list(self._dependencies_for(challenge.code)),
                "scheduling": self._schedule_info(challenge),
            } for challenge in challenges],
            "dependencies": [{
                "challenge": challenge.code,
                "requires": list(self._dependencies_for(challenge.code)),
            } for challenge in challenges
                if self._dependencies_for(challenge.code)],
        }

    def _write_status(self) -> None:
        if self.status_path is None:
            return
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.status_path.with_name(self.status_path.name + ".tmp")
            temporary.write_text(
                json.dumps(
                    self.status_snapshot(), ensure_ascii=False,
                    allow_nan=False, indent=2),
                encoding="utf-8")
            temporary.replace(self.status_path)
        except (OSError, TypeError, ValueError):
            # The console is observability; it must never stop the router.
            return

    def _set_phase(self, phase: str) -> None:
        name = str(phase or "unknown")
        now = time.time()
        if name != self._phase:
            self._phases[name] = self._phases.get(name, 0.0)
            self._phase = name
            self._phase_started = now

    def _now(self) -> float:
        return float(self._clock())

    def _renew_router_process_lease(self) -> None:
        self.board.renew_router_process_lease(
            self._router_process_owner, self._router_process_pid,
            self._router_process_token, now=self._now(),
            lease_seconds=ROUTER_PROCESS_LEASE_TTL_SECONDS)

    def _lease_for(self, challenge_code: str):
        for lease in self.board.active_leases():
            if lease.challenge_code == challenge_code:
                return lease
        return None

    def _handle_for_challenge(self, challenge_code: str):
        for handle in self._handles.values():
            if str(getattr(handle, "challenge_code", "")) == challenge_code:
                return handle
        return None

    def _replay_completed(self) -> set[str]:
        done: set[str] = set()
        for code in self._replay_codes:
            challenge = self.board.get_challenge(code)
            if challenge is None:
                continue
            facts = [fact for fact in self.board.facts(code)
                     if fact.kind == FLAG_CORRECT_KIND]
            if len(facts) >= max(1, int(challenge.flag_count or 1)):
                done.add(code)
        return done

    @staticmethod
    def _container_ready(challenge) -> bool:
        status = str(getattr(challenge, "container_status", "") or "").lower()
        return status in CONTAINER_READY_STATUSES

    def _next_free_worker(self, exclude: set[str] | None = None) -> str | None:
        excluded = exclude or set()
        free = [worker_id for worker_id in self._free_worker_ids()
                if worker_id not in excluded]
        if free:
            return free[0]
        # A stalled solver must get a replacement even when every spare worker
        # is scouting or solving a local attachment. Pause reconnaissance
        # first; only a quiet local solver is a safe second choice.
        for worker_id in list(self._scouts):
            if worker_id in excluded:
                continue
            self._stop_handle(worker_id, "reclaimed_for_handoff",
                              release_lease=False)
            return worker_id
        local = self._preemptible_local_worker()
        if local is not None and local not in excluded:
            self._stop_handle(local, "reclaimed_for_handoff",
                              release_lease=False)
            return local
        return None

    def _emit(self, kind: str, payload: Mapping[str, Any] | None = None) -> int:
        data = redact_event_payload(
            payload or {}, secrets=getattr(self, "_redaction_secrets", ()))
        seq = self.board.emit_event(kind, data)
        if self._event_sink is not None:
            try:
                self._event_sink(kind, data)
            except Exception:
                pass
        return seq

    def _handle_platform_error(self, stage: str, exc: PlatformError, *,
                               code: str = "") -> None:
        payload = {"stage": stage, "category": exc.category,
                   "status_code": exc.status_code, "retryable": exc.retryable,
                   "reason": str(exc)[:300]}
        if code:
            payload["challenge_code"] = code
        kind = {"start": "platform_start_failed",
                "close": "platform_close_failed"}.get(stage, "platform_error")
        self._emit(kind, payload)
        if exc.category == ERROR_PAUSED:
            # Between competition sessions every instance call is rejected.
            # Keep the board and scouts alive, but do not burn a start
            # attempt or park a challenge because of the clock.
            retry_at = self._now() + COMPETITION_PAUSED_RETRY_SECONDS
            self._capacity_until = max(self._capacity_until, retry_at)
            self._emit("competition_paused", {
                "retry_in_seconds": COMPETITION_PAUSED_RETRY_SECONDS})
            return
        if exc.category == ERROR_CAPACITY:
            self._apply_capacity_limit(exc.message)
        if (stage == "start" and code
                and exc.category not in {ERROR_AUTH, ERROR_TASK_FINISHED}):
            failures = self._start_failures.get(code, 0) + 1
            self._start_failures[code] = failures
            self.metrics["start_failures"] += 1
            delay = self._capacity_backoff_seconds * min(2 ** (failures - 1), 4)
            self._start_retry_at[code] = self._now() + delay
            if exc.category in {ERROR_CAPACITY, ERROR_RATE_LIMIT}:
                # Capacity is team-wide. Escalate on repeated busy replies
                # instead of probing a new challenge every base interval and
                # repeatedly evicting the scouts that are doing useful work.
                self._capacity_failures += 1
                global_delay = self._capacity_backoff_seconds * min(
                    2 ** (self._capacity_failures - 1), 6)
                self._capacity_until = max(
                    self._capacity_until,
                    self._now() + max(delay, global_delay))
            limit = (MAX_WORKER_RESTARTS * 2 if exc.retryable
                     else MAX_WORKER_RESTARTS)
            if failures >= limit:
                self._park(code, f"start_failed:{exc.category}")
        if (stage == "start" and code and exc.category == ERROR_AUTH
                and self._sync_ok):
            # Reading the challenge list succeeded, so the token is valid.
            # A 403 here is challenge-specific (static or already closed);
            # skip that challenge instead of halting the whole fleet.
            failures = self._start_failures.get(code, 0) + 1
            self._start_failures[code] = failures
            self.metrics["start_failures"] += 1
            self._start_retry_at[code] = (
                self._now() + self._capacity_backoff_seconds)
            if failures >= MAX_WORKER_RESTARTS:
                self._park(code, "start_forbidden")
            return
        if exc.category == ERROR_TASK_FINISHED:
            # A terminal signal from start/close invalidates this tick's
            # listing as evidence that the platform has reopened the task.
            self._sync_ok = False
            self._halt("task_finished", str(exc))
        elif exc.category == ERROR_AUTH:
            self._halt("auth", str(exc))

    def _apply_capacity_limit(self, message: str) -> None:
        """Clamp configured slots to the platform's reported active limit."""
        limit = capacity_limit(message)
        if limit is None or limit >= self.active_slots:
            return
        previous = self.active_slots
        self.active_slots = limit
        if hasattr(self.scheduler, "lease_limit"):
            self.scheduler.lease_limit = min(
                int(getattr(self.scheduler, "lease_limit", limit)), limit)
        if hasattr(self.board, "lease_limit"):
            self.board.lease_limit = min(
                int(getattr(self.board, "lease_limit", limit)), limit)
        self.metrics["capacity_probes"] += 1
        self._emit("capacity_probed", {
            "previous_active_slots": previous, "active_slots": limit,
            "reason": str(message)[:300]})

    def _resume_after_finish(self) -> None:
        """A new platform listing can reopen work after the task-end signal."""
        if not self._task_finished or not self._sync_ok:
            return
        if not self._has_actionable_challenge():
            return
        self._task_finished = False
        self._emit("task_resumed", {
            "reason": "platform_listing_has_open_challenges",
            "open": sum(1 for challenge in self.board.list_challenges()
                        if challenge.status not in TERMINAL_CHALLENGE_STATUSES
                        and challenge.status != CHALLENGE_PARKED)})

    def _board_complete(self) -> bool:
        challenges = self.board.list_challenges()
        return bool(challenges) and all(
            item.status in TERMINAL_CHALLENGE_STATUSES for item in challenges)

    def _has_actionable_challenge(self) -> bool:
        return any(
            item.status not in TERMINAL_CHALLENGE_STATUSES
            and item.status != CHALLENGE_PARKED
            for item in self.board.list_challenges())

    def _reaudit_if_idle(self) -> None:
        """Keep the governor alive and periodically consolidate a finished board."""
        if self._ticks - self._last_reaudit_tick < REAUDIT_TICK_INTERVAL:
            return
        self._last_reaudit_tick = self._ticks
        challenges = self.board.list_challenges()
        now = self._now()
        resumed = 0
        for challenge in challenges:
            if resumed >= MAX_PARKED_RESUMES_PER_AUDIT:
                break
            if challenge.status != CHALLENGE_PARKED:
                continue
            if (challenge.flag_count > 0
                    and challenge.correct_flags >= challenge.flag_count):
                continue
            parked_at = self._parked_at.get(challenge.code, 0.0)
            reason = self._parked_reason.get(challenge.code, "")
            cooldown = (START_FAILED_RETRY_SECONDS
                        if reason.startswith("start_failed:")
                        else PARKED_RETRY_SECONDS)
            if parked_at and now - parked_at < cooldown:
                continue
            self.board.set_challenge_status(
                challenge.code, CHALLENGE_OPEN, reason="reaudit_resume")
            self._parked_at.pop(challenge.code, None)
            self._parked_reason.pop(challenge.code, None)
            self._worker_failures.pop(challenge.code, None)
            self._restart_blocked.pop(challenge.code, None)
            self._start_failures.pop(challenge.code, None)
            self._start_retry_at.pop(challenge.code, None)
            self._local_codes.discard(challenge.code)
            resumed += 1
            self.metrics["resumed"] += 1
            self._emit("challenge_resumed", {
                "challenge_code": challenge.code,
                "reason": "reaudit_after_park", "previous": reason})
        self.metrics["reaudits"] += 1
        self._emit("board_reaudit", {
            "challenges": len(challenges),
            "solved": sum(1 for item in challenges if item.status == CHALLENGE_SOLVED),
            "facts": sum(len(self.board.facts(item.code)) for item in challenges),
            "resumed": resumed,
            "open": sum(1 for item in challenges
                        if item.status not in TERMINAL_CHALLENGE_STATUSES)})

    def _halt(self, reason: str, detail: str = "") -> None:
        if self._halted_reason:
            return
        if reason == "task_finished" and self.keep_alive:
            # The platform run ended, not the governor. Stop paid work, keep
            # syncing, and resume automatically if new challenges appear.
            if self._task_finished:
                return
            self._task_finished = True
            self._stop_all_workers("task_finished")
            self._emit("task_finished", {
                "reason": reason, "detail": detail[:300],
                "router_kept_alive": True})
            return
        self._halted_reason = reason
        self._stop_all_workers(reason)
        self._emit("task_finished" if reason == "task_finished" else "router_halted",
                   {"reason": reason, "detail": detail[:300]})

    def _stop_all_workers(self, reason: str) -> None:
        for worker_id in list(self._handles):
            self._stop_handle(worker_id, reason, release_lease=True)
        # A halt may precede _recover after restart, leaving durable worker
        # leases without local handles. Submission leases use their own
        # owner/PID and close-retry recovery path, so keep them untouched here.
        for lease in list(self.board.active_leases()):
            if lease.worker_id.startswith("submission:"):
                continue
            self.board.release_lease(lease.lease_id, reason=reason)
            self._leases_started.pop(lease.lease_id, None)


def _usage_counters(report: WorkerReport,
                    receipt: SubtaskReceipt | None) -> tuple[int, int]:
    """Return ``(tool_calls, input_tokens)`` for one report.

    A validated receipt wins for the counters it actually observed. None
    stays None instead of being read as zero, so a partial receipt falls back
    to the legacy field for that counter only.
    """
    tool_calls = len(report.commands)
    input_tokens = max(0, report.context_tokens)
    if receipt is None:
        return tool_calls, input_tokens
    usage = receipt.usage
    if usage.tool_uses is not None:
        tool_calls = max(0, usage.tool_uses)
    if usage.input_tokens is not None or usage.output_tokens is not None:
        input_tokens = max(0, (usage.input_tokens or 0) + (usage.output_tokens or 0))
    elif usage.tokens is not None:
        input_tokens = max(0, usage.tokens)
    return tool_calls, input_tokens


__all__ = ["RouterSupervisor", "DEFAULT_TICK_SECONDS"]
