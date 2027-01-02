"""Minimal HTTP/SSE console for one AgentRuntime conversation.

Routes:
  GET  /              single-page UI
  GET  /api/state     current messages, run status, live token counters
  GET  /api/history   full durable transcript for restoring the conversation UI
  GET  /api/trajectory  read-only run/turn/tool projection from the journal
  GET  /api/queue     queued and steer messages for the session
  GET  /api/session/recovery  interrupted / reconciliation state
  GET  /api/goal             current Goal projection
  GET  /api/goal/events      Goal-only SSE stream with cursor recovery
  GET  /api/worktree  read-only Git metadata for the active session workspace
  GET  /api/events    SSE stream of kernel events, deltas, tool calls, logs
  POST /api/chat      {"message": "...", "mode": "send|queue|steer"}
  POST /api/goal      {"action": "plan|replan|approve_plan|start|start_engineer_batch|reconcile_engineer_batch|checkpoint|takeover|resume|revise_budget|recover|continue_after_reconciliation|rollback_handoff|stop", ...}
  POST /api/queue/take|remove|edit|promote|start  queue editing for the browser
  POST /api/session/recover|reconcile  restore an interrupted session or resolve calls
  POST /api/settings  {"reasoning_effort": "auto|low|medium|high|xhigh|max"}
  POST /api/approve   {"run_id", "call_id", "remember": true|false}
  POST /api/reject    {"run_id", "call_id"}
  POST /api/sessions/delete  {"session_id"} moves one session directory to trash
  POST /api/reset     clears the conversation
"""
from __future__ import annotations

import ipaddress
import hashlib
import inspect
import json
import logging
import math
import os
import sys
import threading
import time
import traceback
from contextvars import ContextVar, copy_context
from collections import deque
from copy import deepcopy
from functools import wraps
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from oi_core.capabilities import DomainCapabilities, default_capabilities
from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import PromptProfile, RunStatus, ToolCall, ToolResult
from oi_core.context import LlmAutoCompactor
from oi_core.context_handoff import ContextHandoff
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.engine.hooks import HookRegistration
from oi_core.goal import (
    GoalContractBundle, GoalContractBundleSet, GoalController, GoalSpec, GoalState,
    _MAX_EVIDENCE_REF_LENGTH, _MAX_EVIDENCE_REFS,
)
from oi_core.orchestration import AdvisorPlanService
from oi_core.engineer_envelope import (
    BinaryGrade, BinaryScore, EngineerBudgetContract, EngineerReceipt,
    evidence_ref_satisfies,
    EngineerTaskEnvelope,
    envelope_path_allowed,
    _rubric_hash,
)
from oi_core.file_versions import resolve_workspace_path
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.model_capabilities import (
    CapabilitySource, adapter_capabilities, advertised_window, capabilities_from_catalog,
    catalog_entry, resolve_model_capabilities,
)
from oi_core.policy import AllowAllPolicy, CapabilityPolicy, PolicyAction
from oi_core.presentation import MessageDelta, ToolStarted, present
from oi_core.storage.atomic import atomic_json
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from oi_core.storage.engineer_batches import ENGINEER_CHILD_STATUSES
from oi_core.tools import TOOL_SPECS, ToolSpec
from harness.tools.local_chat_trace import session_trajectory

from .anthropic_adapter import AnthropicMessagesAdapter
from .model import OpenAIChatAdapter
from .page import PAGE
from . import process_view, router_worker_view
from .providers import ProviderStore, fetch_catalog, model_summary, resolve_svip_config
from .goal_bridge import (
    PROVIDER_CAPACITY, WebGoalTaskAdapter, _SAFE_ERROR_ROUTES,
    _stable_run_error_classification,
    _bound_multi_bundle_set, _bundle_belongs_to_set,
    _evaluate_multi_bundle_completion, _goal_required_verifier_refs,
    _validated_engineer_batch_evidence, _invoke_engineer_batch_verifier,
)
from .prompt_profiles import (
    PromptProfileResolver,
    get_builtin_prompt_profile_registry,
)
from .verifier_registry import (
    VerifierDescriptor,
    VerifierFactoryRegistry,
    VerifierRegistry,
)
from ..subagent_tools import child_tool_specs
from .sessions import SingleSessionManager
from .skill_loader import SkillSelectionError, resolve_skills
from .worker_slots import read_worker_slots
from .subagents import (
    SUBAGENT_CANCEL_TOOL_SPEC,
    SUBAGENT_RESULT_TOOL_SPEC,
    SUBAGENT_START_TOOL_SPEC,
    SUBAGENT_TOOL_SPEC,
    WebSubagentBridge,
)
from .tools import FileConflictError, WebToolExecutor
from .jobs import JOB_TOOL_SPEC
from .worktree import inspect_worktree

WEB_TOOL_SPECS = {
    "bash": TOOL_SPECS["bash"],
    "job": JOB_TOOL_SPEC,
    "read_file": TOOL_SPECS["read_file"],
    # The kernel default requires expected_sha256 on every write.  The console
    # keeps it optional so a model can create a new file without a hash dance.
    "write_file": ToolSpec("write_file", ("path", "content"), ("expected_sha256",),
                           effect=TOOL_SPECS["write_file"].effect,
                           capabilities=("filesystem.write",),
                           max_output_chars=4000),
    "list_dir": ToolSpec("list_dir", ("path",), read_only=True, parallel_safe=True,
                         effect=TOOL_SPECS["read_file"].effect,
                         capabilities=("filesystem.read",), micro_compactable=True),
    "subagent": SUBAGENT_TOOL_SPEC,
    "subagent_start": SUBAGENT_START_TOOL_SPEC,
    "subagent_result": SUBAGENT_RESULT_TOOL_SPEC,
    "subagent_cancel": SUBAGENT_CANCEL_TOOL_SPEC,
}

GOAL_CLOSE_JOIN_TIMEOUT_SECONDS = 10.0
GOAL_BUDGET_HISTORY_LIMIT = 16

_ENGINEER_PATH_BYPASS_TOOLS = frozenset({
    "bash", "job", "subagent", "subagent_start", "subagent_result",
    "subagent_cancel",
})


class _EngineerRuntimeExecutor:
    """Apply one trusted EngineerTaskEnvelope before touching the real executor."""

    _PATH_TOOLS = frozenset({"read_file", "write_file", "list_dir"})

    def __init__(self, delegate: Any, envelope: EngineerTaskEnvelope,
                 workspace: str) -> None:
        self._delegate = delegate
        self._envelope = envelope
        self._workspace = workspace

    def _rejection(self, call: ToolCall, reason: str) -> ToolResult:
        return ToolResult(
            call_id=call.id, name=call.name, output="", status="rejected",
            error=reason,
        )

    def _check(self, call: ToolCall) -> ToolResult | None:
        if call.name not in self._envelope.tool_allowlist:
            return self._rejection(call, "tool is outside the engineer allowlist")
        if call.name in self._PATH_TOOLS:
            path = call.arguments.get("path")
            if (not isinstance(path, str)
                    or not envelope_path_allowed(
                        self._envelope, self._workspace, path)):
                return self._rejection(
                    call, "tool path is outside the engineer allowlist")
        return None

    def execute(self, call: ToolCall) -> ToolResult:
        rejected = self._check(call)
        if rejected is not None:
            return rejected
        return self._delegate.execute(call)

    def execute_with_cancel(self, call: ToolCall, cancel: Any) -> ToolResult:
        rejected = self._check(call)
        if rejected is not None:
            return rejected
        method = getattr(self._delegate, "execute_with_cancel", None)
        if callable(method):
            return method(call, cancel)
        return self._delegate.execute(call)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)

def build_system_prompt(*, windows: bool | None = None) -> str:
    """Assemble the default prompt from the host facts instead of hardcoding an OS."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        shell = "bash runs in Git Bash (a POSIX shell); do not assume cmd.exe syntax. "
    else:
        shell = "bash runs in the host system bash. "
    return (
        "You are a debugging assistant running on the oi_core execution kernel. "
        "Use tools when they help. Keep answers short. "
        + shell
        + "Pass timeout as seconds (integer, 1-300). "
        "Non-zero exits, timeouts and cancellations end the output with "
        "[exit N], [TIMEOUT Ns] or [CANCELLED]; read that marker before deciding "
        "whether the command succeeded. "
        "When a tool output starts with [full output: PATH], use bash head/tail/sed "
        "on PATH for later sections instead of re-reading it with read_file. "
        "The workspace is the current directory; read_file, write_file and list_dir "
        "reject paths outside it, while bash may still use absolute paths. "
        "For long shell commands (builds, pulls, image exports), use job "
        "action=start with the command, keep working, then job action=status "
        "job_id=... wait_seconds=120 to wait for the result in one call; "
        "job action=stop kills a job. Running jobs are killed at run end. "
        "For background child work, use subagent_start, keep working, then poll "
        "subagent_result with its child_id; use subagent_cancel to stop a child. "
        "Poll every started child to a terminal result or cancel it before your final answer. "
        "Handles expire at run end; unfinished children are cancelled then."
    )


SYSTEM_PROMPT = build_system_prompt()

# Write and shell calls need a human decision; reads are always allowed.
# A capability listed only in approval_required is "missing but approvable":
# CapabilityPolicy returns REQUIRE_APPROVAL instead of DENY for it.
APPROVAL_CAPABILITIES = frozenset({"filesystem.write", "shell.exec"})
GRANTED_CAPABILITIES = frozenset({"filesystem.read", "subagent.dispatch"})
LIVE_WINDOW_SECONDS = 2.0
# State preview caps: the page keeps the full history in the journal and only
# needs a small tail to paint the panel; unbounded payloads make the UI crawl.
STATE_MESSAGE_LIMIT = 100
STATE_EVENT_LIMIT = 200
# Tool outputs dominate a preview; the journal keeps the full text.
STATE_TOOL_PREVIEW_CHARS = 400
GOAL_EVENT_KINDS = frozenset({
    "goal_state", "goal_checkpoint", "goal_start_blocked", "model_takeover", "model_resume",
    "goal_recovery", "model_refusal", "provider_content_filter",
    "incomplete_reasoning", "model_error", "event_gap", "goal_lease_busy",
    "budget_exceeded", "needs_reconciliation", "goal_recovery_result",
    "goal_runner_result",
    "goal_plan_proposed", "goal_plan_approved",
    "engineer_batch_started",
    "engineer_batch_reconciled",
})
GOAL_FIELDS = (
    "goal_id", "objective", "acceptance", "status", "phase", "next_action",
    "beat_count", "generation", "checkpoint_ref", "evidence_refs", "owner",
    "run_id", "reason", "failure_classification", "can_resume",
    "execution", "task_id", "task_status",
    "task_generation", "contract_bound", "intent_hash", "envelope_hash",
    "handoff_id", "handoff_confirmed", "last_grade",
    "verifier_descriptor", "goal_verifier_descriptor",
)
_REPLAN_PARENT_FIELDS = frozenset({
    "parent_bundle",
    "parent_task_id",
    "parent_task_generation",
    "parent_snapshot_revision",
    "parent_snapshot_sha256",
})
GOAL_ACTIVE_STATUSES = frozenset({
    "starting", "running", "resuming", "cancelling", "waiting_approval",
    "taken_over", "recovering", "recovery_required", "paused",
})
_GOAL_TERMINAL_STATUSES = frozenset({"completed", "cancelled", "failed"})
_TASK_TERMINAL_STATUSES = frozenset({"completed", "cancelled", "failed"})
_GOAL_SEALED_PROJECTION_STATUSES = frozenset({
    "completed", "cancelled", "failed", "deadline", "budget_exhausted",
    "budget_exceeded",
})
_GOAL_RUNNING_PROJECTION_STATUSES = frozenset({
    "starting", "running", "resuming", "taken_over", "cancelling",
    "recovering",
})
_GOAL_TASK_STATUS_BY_STATUS = {
    "completed": "completed",
    "cancelled": "cancelled",
    "failed": "failed",
    "waiting_approval": "waiting_approval",
    "needs_reconciliation": "needs_reconciliation",
    "paused": "running",
    "running": "running",
    "starting": "running",
    "resuming": "running",
    "recovering": "running",
    "recovery_required": "running",
    "budget_exhausted": "failed",
    "deadline": "failed",
}
_GOAL_RECOVERY_STATUSES = frozenset({
    "running", "starting", "resuming", "recovering", "recovery_required",
})
_GOAL_RECOVERY_RUNNER_STATUSES = frozenset({
    "paused", "needs_reconciliation", "recovery_required", "budget_exceeded",
})
_GOAL_BUDGET_GATE_REASONS = frozenset({
    "budget_snapshot_missing",
    "budget_snapshot_incomplete",
    "budget_snapshot_read_failed",
    "budget_snapshot_commit_failed",
})
ENGINEER_BATCH_PARENT_GOAL_STATUSES = frozenset({
    "starting", "running", "resuming", "taken_over",
})
_SAFE_GOAL_PAUSE_PHASES = frozenset({
    "safety", "incomplete", "capability", "authorization", "clarification",
    "provider_capacity",
})
_SAFE_GOAL_CLASSIFICATIONS = frozenset({
    "MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER", "INCOMPLETE_REASONING",
    "CAPABILITY_GAP", "MISSING_AUTHORIZATION", "AMBIGUOUS_REQUEST",
    PROVIDER_CAPACITY,
})
ENGINEER_BATCH_RECOVERY_REQUIRED = "ENGINEER_BATCH_RECOVERY_REQUIRED"
_SAFE_GOAL_FAILURE_CLASSIFICATIONS = _SAFE_GOAL_CLASSIFICATIONS | frozenset({
    "TRANSPORT_ERROR", "FORMAT_ERROR", "BUDGET_EXCEEDED", "UNKNOWN_ERROR",
    "TOOL_FAILURE", ENGINEER_BATCH_RECOVERY_REQUIRED,
})
_REPLAN_RESUMABLE_FAILURES = frozenset({
    "TRANSPORT_ERROR", "FORMAT_ERROR", "UNKNOWN_ERROR", "TOOL_FAILURE",
    ENGINEER_BATCH_RECOVERY_REQUIRED,
})
_SAFE_GOAL_ROUTE_ACTIONS = frozenset({
    "report_refusal", "report_provider_filter", "review_or_retry",
    "resolve_capability_gap", "request_authorization", "request_clarification",
    "wait_for_provider_capacity",
})
_SAFE_ENGINEER_RECONCILE_CLASSIFICATIONS = frozenset({
    *_SAFE_ERROR_ROUTES,
    "TRANSPORT_ERROR", "FORMAT_ERROR", "UNKNOWN_ERROR", "BUDGET_EXCEEDED",
})
SESSION_LOG_CONTEXT: ContextVar[str] = ContextVar(
    "web_chat_session_log_context", default="")


def _safe_engineer_failure_projection(
        record: Mapping[str, Any]) -> tuple[str, str]:
    """Project one failed engineer snapshot record to fixed safe fields."""
    unknown_code = ModelErrorKind.UNKNOWN.value
    try:
        error_code = ModelErrorKind(record.get("error_code")).value
    except (TypeError, ValueError):
        return "UNKNOWN_ERROR", unknown_code

    raw_classification = record.get("classification")
    classification = (raw_classification.strip()
                      if isinstance(raw_classification, str) else "")
    if not classification:
        classification = _stable_run_error_classification(error_code)
        if classification not in {
                "TRANSPORT_ERROR", "FORMAT_ERROR", PROVIDER_CAPACITY}:
            return "UNKNOWN_ERROR", unknown_code
        return classification, error_code
    if classification not in _SAFE_ENGINEER_RECONCILE_CLASSIFICATIONS:
        return "UNKNOWN_ERROR", unknown_code
    if classification == "UNKNOWN_ERROR":
        return (classification, error_code
                if error_code == unknown_code else unknown_code)
    if classification in _SAFE_ERROR_ROUTES:
        return (classification, error_code
                if (error_code == unknown_code
                    or _stable_run_error_classification(error_code)
                    == classification)
                else unknown_code)
    if _stable_run_error_classification(error_code) != classification:
        return "UNKNOWN_ERROR", unknown_code
    return classification, error_code


def _safe_engineer_batch_start_failure(
        error: BaseException) -> tuple[str, str]:
    """Project a batch-start exception to fixed, non-sensitive fields."""
    unknown_code = ModelErrorKind.UNKNOWN.value
    if isinstance(error, ModelRequestError):
        try:
            error_code = ModelErrorKind(error.kind).value
        except (TypeError, ValueError):
            return "UNKNOWN_ERROR", unknown_code
        classification = _stable_run_error_classification(error_code)
        if classification not in {
                "TRANSPORT_ERROR", "FORMAT_ERROR", PROVIDER_CAPACITY}:
            classification = "UNKNOWN_ERROR"
        return classification, error_code
    if isinstance(error, TimeoutError):
        return "TRANSPORT_ERROR", ModelErrorKind.TIMEOUT.value
    if isinstance(error, ConnectionError):
        return "TRANSPORT_ERROR", ModelErrorKind.CONNECTION.value
    if isinstance(error, ValueError):
        return "FORMAT_ERROR", ModelErrorKind.INVALID_REQUEST.value
    return "UNKNOWN_ERROR", unknown_code


def _safe_goal_failure_classification(value: Any) -> str:
    """Accept only server-controlled classification identifiers."""
    if not isinstance(value, str):
        return ""
    classification = value.strip()
    return (classification
            if classification in _SAFE_GOAL_FAILURE_CLASSIFICATIONS else "")


def _goal_failure_route(
        classification: Any) -> tuple[str, str, str, bool]:
    """Map one safe failure classification to its durable parent route."""
    safe = _safe_goal_failure_classification(classification)
    if safe in _SAFE_ERROR_ROUTES:
        phase, route_action = _SAFE_ERROR_ROUTES[safe]
        return "paused", phase, route_action, True
    if safe == "BUDGET_EXCEEDED":
        return "budget_exhausted", "budget", "revise_budget", True
    return "failed", "error", "recover", True


_GOAL_FAILURE_PRIORITY = {
    "PROVIDER_CONTENT_FILTER": 110,
    "MODEL_REFUSAL": 100,
    "MISSING_AUTHORIZATION": 90,
    "AMBIGUOUS_REQUEST": 80,
    "CAPABILITY_GAP": 70,
    "BUDGET_EXCEEDED": 60,
    "INCOMPLETE_REASONING": 50,
    ENGINEER_BATCH_RECOVERY_REQUIRED: 35,
    "TOOL_FAILURE": 40,
    "UNKNOWN_ERROR": 30,
    "FORMAT_ERROR": 20,
    PROVIDER_CAPACITY: 15,
    "TRANSPORT_ERROR": 10,
}


def _goal_failure_priority(classification: Any) -> int:
    safe = _safe_goal_failure_classification(classification)
    return _GOAL_FAILURE_PRIORITY.get(safe, 0)


def _goal_failure_state_matches(
        state: GoalState, classification: str) -> bool:
    safe = _safe_goal_failure_classification(classification)
    if not safe:
        return False
    status, phase, next_action, _ = _goal_failure_route(safe)
    return (
        state.failure_classification == safe
        and state.status == status
        and state.phase == phase
        and state.next_action == next_action
    )


class _GoalAdvisorBudgetError(ValueError):
    """A well-formed advisor budget that the host cannot enforce."""


class EventHub:
    """A bounded in-memory event log with a cursor-based blocking read."""

    _EXTERNAL_POLL_INTERVAL = 0.1

    @staticmethod
    def _stable_generation(store: Any, session_id: str) -> str | None:
        """Derive a non-sensitive cursor generation from one durable session."""
        getter = getattr(store, "get_session", None)
        if not callable(getter):
            return None
        try:
            record = getter(session_id)
            created_at = (
                record.get("created_at")
                if isinstance(record, Mapping) else None)
            if not isinstance(created_at, (int, float)) or not math.isfinite(created_at):
                return None
            material = f"{session_id}\0{created_at:.17g}".encode("utf-8")
            return hashlib.sha256(material).hexdigest()[:32]
        except Exception:
            return None

    def __init__(self, limit: int = 6000, *, store: Any | None = None,
                 session_id: str = "") -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=limit)
        self._sequence = 0
        self.generation = uuid4().hex
        self._store = store
        self._session_id = str(session_id or "")
        stable = (self._stable_generation(store, self._session_id)
                  if store is not None and self._session_id else None)
        if stable is not None:
            self.generation = stable
        self._condition = threading.Condition()

    def bind_store(self, store: Any, session_id: str) -> None:
        """Attach the existing UI-event ledger and hydrate its bounded tail."""
        session = str(session_id or "").strip()
        if not session:
            raise ValueError("EventHub session_id must be non-empty")
        with self._condition:
            self._store = store
            self._session_id = session
            stable = self._stable_generation(store, session)
            if stable is not None:
                self.generation = stable
            try:
                latest = int(store.latest_ui_event_sequence(session))
                hydrate_limit = min(self._items.maxlen or 2000, 2000)
                start = max(0, latest - hydrate_limit)
                page = store.ui_events_after(session, after=start,
                                             limit=hydrate_limit)
                hydrated: list[dict[str, Any]] = []
                for event in page.get("events", []):
                    sequence = int(event["sequence"])
                    item = {key: value for key, value in event.items()
                            if key not in {"session_id", "sequence"}}
                    item["seq"] = sequence
                    hydrated.append(item)
                self._items.clear()
                self._items.extend(hydrated)
                hydrated_tail = max(
                    (int(item["seq"]) for item in hydrated),
                    default=latest,
                )
                self._sequence = max(latest, hydrated_tail)
            except Exception:
                # Memory delivery remains available if the optional ledger is
                # corrupt or unavailable. Future publishes still try the store.
                self._items.clear()
                self._sequence = 0

    def publish(self, kind: str, **payload: Any) -> dict[str, Any]:
        with self._condition:
            body = {"ts": round(time.time(), 3), "kind": kind, **payload}
            sequence = None
            item = None
            if self._store is not None and self._session_id:
                previous = self._sequence
                try:
                    self._hydrate_external_locked()
                    previous = self._sequence
                    stored = self._store.append_ui_event(self._session_id, body)
                    candidate = int(stored["sequence"])
                    if candidate <= self._sequence:
                        raise ValueError("durable UI event sequence moved backwards")
                    if candidate > previous + 1:
                        while self._sequence < candidate:
                            before_hydrate = self._sequence
                            self._hydrate_external_locked()
                            if self._sequence <= before_hydrate:
                                break
                        if self._sequence < candidate:
                            raise ValueError(
                                "durable UI event sequence gap could not be hydrated")
                        item = next(
                            (entry for entry in self._items
                             if entry.get("seq") == candidate),
                            None,
                        )
                        if item is None:
                            raise ValueError(
                                "durable UI event candidate was not hydrated")
                        sequence = candidate
                    else:
                        sequence = candidate
                except Exception:
                    # The append may have committed before its caller raised.
                    # Rehydrate first and claim the exact durable body when it
                    # is present. Only detach the ledger when no such event is
                    # visible, preserving the existing raise-before-commit
                    # fallback without duplicating a committed event.
                    recovered = None
                    try:
                        self._hydrate_external_locked()
                        recovered = next(
                            (entry for entry in reversed(self._items)
                             if entry.get("seq", 0) > previous
                             and all(entry.get(key) == value
                                    for key, value in body.items())),
                            None,
                        )
                    except Exception:
                        recovered = None
                    if recovered is not None:
                        item = recovered
                        sequence = int(recovered["seq"])
                    else:
                        sequence = None
                        item = None
                        self._store = None
                        self._session_id = ""
            if sequence is None:
                sequence = self._sequence + 1
            self._sequence = max(self._sequence, sequence)
            if item is None:
                item = {"seq": sequence, **body}
                self._items.append(item)
            self._condition.notify_all()
            return item

    def wait(self, cursor: int, timeout: float = 15.0) -> list[dict[str, Any]]:
        with self._condition:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while True:
                self._hydrate_external_locked()
                events = [item for item in self._items if item["seq"] > cursor]
                if events:
                    return events
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._condition.wait(min(remaining, self._EXTERNAL_POLL_INTERVAL))

    def _hydrate_external_locked(self) -> bool:
        """Import durable UI events committed by another process.

        The caller holds ``_condition``.  SQLite is the shared sequence source,
        while this bounded deque remains the live delivery cache.  Read errors
        are transient for this path, so the store stays attached for a later
        poll instead of switching the hub to an in-memory sequence.
        """
        if self._store is None or not self._session_id:
            return False
        try:
            latest = int(self._store.latest_ui_event_sequence(self._session_id))
            if latest <= self._sequence:
                return False
            page = self._store.ui_events_after(
                self._session_id, after=self._sequence,
                limit=min(self._items.maxlen or 2000, 2000),
            )
            imported = False
            for event in page.get("events", []):
                sequence = int(event["sequence"])
                if sequence <= self._sequence:
                    continue
                item = {key: value for key, value in event.items()
                        if key not in {"session_id", "sequence"}}
                item["seq"] = sequence
                self._items.append(item)
                self._sequence = sequence
                imported = True
            return imported
        except Exception:
            return False

    def snapshot(self, limit: int = 300) -> list[dict[str, Any]]:
        with self._condition:
            return list(self._items)[-limit:]

    def _cursor_locked(self) -> str:
        return f"{self.generation}:{self._sequence}"

    def cursor(self) -> str:
        """Return an opaque generation-qualified cursor for the current tail."""
        with self._condition:
            return self._cursor_locked()

    def snapshot_with_cursor(
            self, limit: int = 300) -> tuple[list[dict[str, Any]], str]:
        with self._condition:
            return list(self._items)[-limit:], self._cursor_locked()

    def resolve_cursor(self, value: str, *, allow_latest: bool = False) -> int:
        """Resolve a saved cursor, recovering from restarts and sequence wrap.

        New streams use ``<generation>:<sequence>`` event IDs. A cursor from a
        different generation is replayed from sequence zero because its numeric
        suffix belongs to another process lifetime. Legacy bare sequence IDs are
        accepted only while they fit inside the current lifetime.
        """
        text = str(value or "").strip()
        with self._condition:
            if not text:
                return 0
            if allow_latest and text == "latest":
                return self._sequence
            sequence_text = text
            if ":" in text:
                generation, _, sequence_text = text.rpartition(":")
                if generation != self.generation:
                    return 0
            try:
                sequence = int(sequence_text)
            except ValueError:
                return 0
            if sequence < 0 or sequence > self._sequence:
                return 0
            return sequence

    def event_id(self, sequence: int) -> str:
        return f"{self.generation}:{int(sequence)}"

    def current_sequence(self) -> int:
        """Latest sequence; SSE starts here when history is painted separately."""
        with self._condition:
            return self._sequence

    def gap_info(self, cursor: int) -> dict[str, int] | None:
        """Describe a cursor that falls before the bounded replay window."""
        with self._condition:
            if not self._items:
                return None
            oldest = int(self._items[0]["seq"])
            requested = int(cursor)
            if requested >= oldest - 1:
                return None
            return {
                "requested_cursor": requested,
                "oldest_sequence": oldest,
                "current_sequence": self._sequence,
            }


class HubLogHandler(logging.Handler):
    """Forward Python log records to the SSE hub as ``log`` events."""

    def __init__(self, hub: EventHub, level: int = logging.INFO,
                 run_id_getter: Any | None = None,
                 session_id: str = "",
                 session_context_getter: Any | None = None) -> None:
        super().__init__(level)
        self.hub = hub
        self.run_id_getter = run_id_getter
        self.session_id = session_id
        self.session_context_getter = session_context_getter
        self.marker = "web_chat_hub"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.session_id and self.session_context_getter is not None:
                try:
                    if self.session_context_getter() != self.session_id:
                        return
                except Exception:
                    return
            payload = {
                "level": record.levelname.lower(),
                "message": self.format(record),
                "logger_name": record.name,
            }
            if self.run_id_getter is not None:
                try:
                    run_id = self.run_id_getter()
                except Exception:
                    run_id = ""
                if run_id:
                    payload["run_id"] = run_id
            self.hub.publish("log", **payload)
        except Exception:
            pass


def _with_model_lock(method):
    """Serialize provider selection and runtime binding without holding the run lock."""
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._model_lock:
            return method(self, *args, **kwargs)
    return locked


class ChatSession:
    """One conversation, serialized through a single worker thread per run."""

    _runtime_tool_specs = WEB_TOOL_SPECS

    def __init__(self, workspace: Path, *, model: str | None = None,
                 base_url: str | None = None, context_window: int | None = None,
                 compact_budget: int | None = None, adapter: Any | None = None,
                 executor: Any | None = None, use_journal: bool = True,
                 session_id: str = "web-chat",
                 providers: Any | None = None,
                 defer_catalog: bool = False,
                 approval: bool = True,
                 reasoning_effort: str | None = None,
                 intent_arbitrator: Any | None = None,
                 max_arbitrations: int = 1,
                 system_prompt: str | None = None,
                 run_deadline_epoch: float | None = None,
                 domain: str | None = None,
                 prompt_profile: PromptProfile | None = None,
                 engineer_prompt_profile: PromptProfile | None = None,
                 prompt_profile_resolver: PromptProfileResolver | Any | None = None,
                 goal_verifier: Any | None = None,
                 goal_verifier_descriptor: VerifierDescriptor | Mapping[str, Any] | None = None,
                 goal_verifier_registry: VerifierRegistry | Any | None = None,
                 goal_verifier_factories: VerifierFactoryRegistry | Any | None = None,
                 engineer_batch_verifier: Any | None = None,
                 engineer_batch_verifier_descriptor: VerifierDescriptor | Mapping[str, Any] | None = None,
                 engineer_batch_verifier_registry: VerifierRegistry | Any | None = None,
                 goal_contract_bundle: GoalContractBundle | None = None,
                 on_model_change: Any | None = None) -> None:
        self.workspace = Path(workspace).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        # 可选的系统提示词覆盖（CLI 一次性运行等场景）；未提供时沿用控制台默认提示词。
        override = str(system_prompt).strip() if system_prompt is not None else ""
        self.system_prompt = override or SYSTEM_PROMPT
        # 会话域决定装配哪套领域能力钩子；未配置/未知域回落全 None 的 Null 能力。
        self._domain = self._resolve_domain(domain)
        self.hub = EventHub()
        self.session_id = session_id
        self._on_model_change = on_model_change
        if prompt_profile is not None and not isinstance(prompt_profile, PromptProfile):
            raise TypeError("prompt_profile must be a PromptProfile or None")
        if (engineer_prompt_profile is not None
                and not isinstance(engineer_prompt_profile, PromptProfile)):
            raise TypeError(
                "engineer_prompt_profile must be a PromptProfile or None")
        if goal_verifier is not None and not callable(goal_verifier):
            raise TypeError("goal_verifier must be callable or None")
        if goal_verifier_descriptor is not None:
            if isinstance(goal_verifier_descriptor, VerifierDescriptor):
                goal_descriptor = goal_verifier_descriptor
            elif isinstance(goal_verifier_descriptor, Mapping):
                if set(goal_verifier_descriptor) != {
                        "verifier_id", "version", "rubric_hash"}:
                    raise ValueError(
                        "goal_verifier_descriptor has unsupported fields")
                goal_descriptor = VerifierDescriptor.from_dict(
                    goal_verifier_descriptor)
            else:
                raise TypeError(
                    "goal_verifier_descriptor must be a VerifierDescriptor or mapping")
        else:
            goal_descriptor = None
        goal_registry = (goal_verifier_registry
                         if goal_verifier_registry is not None
                         else VerifierRegistry())
        if not callable(getattr(goal_registry, "resolve", None)):
            raise TypeError("goal_verifier_registry must expose resolve(descriptor)")
        if (goal_verifier_factories is not None
                and not callable(getattr(goal_verifier_factories, "build", None))):
            raise TypeError(
                "goal_verifier_factories must expose build(...)")
        if (goal_verifier_factories is not None
                and not callable(getattr(goal_registry, "register", None))):
            raise TypeError(
                "goal_verifier_registry must expose register(descriptor, verifier) "
                "when goal_verifier_factories is used")
        if goal_descriptor is not None:
            # A descriptor is a strict registry key.  Never pair it with an
            # unregistered callable supplied alongside it.
            try:
                resolved = goal_registry.resolve(goal_descriptor)
            except Exception:
                resolved = None
            goal_verifier = resolved if callable(resolved) else None
        if (engineer_batch_verifier is not None
                and not callable(engineer_batch_verifier)):
            raise TypeError("engineer_batch_verifier must be callable or None")
        if engineer_batch_verifier_descriptor is not None:
            if isinstance(engineer_batch_verifier_descriptor, VerifierDescriptor):
                descriptor = engineer_batch_verifier_descriptor
            elif isinstance(engineer_batch_verifier_descriptor, Mapping):
                if set(engineer_batch_verifier_descriptor) != {
                        "verifier_id", "version", "rubric_hash"}:
                    raise ValueError(
                        "engineer_batch_verifier_descriptor has unsupported fields")
                descriptor = VerifierDescriptor.from_dict(
                    engineer_batch_verifier_descriptor)
            else:
                raise TypeError(
                    "engineer_batch_verifier_descriptor must be a VerifierDescriptor or mapping")
        else:
            descriptor = None
        verifier_registry = (engineer_batch_verifier_registry
                             if engineer_batch_verifier_registry is not None
                             else VerifierRegistry())
        if not callable(getattr(verifier_registry, "resolve", None)):
            raise TypeError("engineer_batch_verifier_registry must expose resolve(descriptor)")
        if descriptor is not None:
            # A descriptor is a strict registry key.  Never let a bare callable
            # supplied alongside it override registry resolution.
            try:
                resolved = verifier_registry.resolve(descriptor)
            except Exception:
                resolved = None
            engineer_batch_verifier = resolved if callable(resolved) else None
        if goal_contract_bundle is not None and not isinstance(
                goal_contract_bundle, GoalContractBundle):
            raise TypeError("goal_contract_bundle must be a GoalContractBundle or None")
        self.prompt_profile = prompt_profile
        self.engineer_prompt_profile = engineer_prompt_profile
        default_resolver = get_builtin_prompt_profile_registry().resolve
        candidate_resolver = (
            prompt_profile_resolver
            if prompt_profile_resolver is not None else default_resolver
        )
        if hasattr(candidate_resolver, "resolve"):
            candidate_resolver = candidate_resolver.resolve
        if not callable(candidate_resolver):
            raise TypeError(
                "prompt_profile_resolver must be callable or expose resolve(profile)")
        self.prompt_profile_resolver = candidate_resolver
        self.goal_verifier = goal_verifier
        self.goal_verifier_descriptor = goal_descriptor
        self.goal_verifier_registry = goal_registry
        self.goal_verifier_factories = goal_verifier_factories
        self._goal_verifier_factory_descriptors: dict[
            tuple[str, str, str, str], VerifierDescriptor
        ] = {}
        self._goal_verifier_explicit_descriptor = goal_descriptor
        self.engineer_batch_verifier = engineer_batch_verifier
        self.engineer_batch_verifier_descriptor = descriptor
        self.engineer_batch_verifier_registry = verifier_registry
        self._engineer_batch_verifier_explicit_descriptor = descriptor
        self.goal_contract_bundle = goal_contract_bundle
        self.goal_contract_bundle_set = (
            GoalContractBundleSet((goal_contract_bundle,))
            if goal_contract_bundle is not None else None
        )
        self._explicit_adapter = adapter is not None
        self._explicit_model_or_base_url = bool(
            str(base_url or "").strip() or str(model or "").strip())
        svip = resolve_svip_config() if adapter is None else {
            "base_url": "", "model": "", "api_key": "", "source": "none",
        }
        adapter_base_url = str(base_url or "").strip() or svip["base_url"] or None
        adapter_model = str(model or "").strip() or svip["model"] or None
        self._svip_api_key = svip["api_key"]
        self._provider_source = str(svip.get("source") or "none")
        self.journal_dir = self.workspace / "journal"
        self.store = (SQLiteRuntimeStore(self.journal_dir / "runtime.db")
                      if use_journal else None)
        self._proposal_persistence_broken = False
        self._goal_replan_active = False
        self._goal_proposal: dict[str, Any] | None = self._load_goal_proposal()
        if self.goal_contract_bundle is None and self._goal_proposal is not None:
            if self._goal_proposal.get("status") == "approved":
                try:
                    self.goal_contract_bundle_set = self._proposal_bundle_set(
                        self._goal_proposal)
                    self.goal_contract_bundle = self._proposal_bundle(
                        self._goal_proposal,
                        str(self._goal_proposal["task_id"]))
                except (KeyError, TypeError, ValueError):
                    self._goal_proposal = None
                    self.goal_contract_bundle_set = None
        if adapter is not None:
            self.adapter = adapter
            if reasoning_effort is not None and hasattr(
                    self.adapter, "reasoning_effort"):
                self.adapter.reasoning_effort = str(reasoning_effort)
            self.reasoning_effort = str(
                reasoning_effort if reasoning_effort is not None
                else getattr(self.adapter, "reasoning_effort", "") or "")
        else:
            self.adapter = OpenAIChatAdapter(
                base_url=adapter_base_url, model=adapter_model, tool_specs=WEB_TOOL_SPECS,
                reasoning_effort=reasoning_effort)
            self.reasoning_effort = str(
                getattr(self.adapter, "reasoning_effort", "") or "")
        self.executor = executor if executor is not None else WebToolExecutor(self.workspace)
        self.subagent_bridge = WebSubagentBridge(
            self, tool_specs=WEB_TOOL_SPECS, executor=self.executor,
            max_children=8)
        self.executor.subagent_bridge = self.subagent_bridge
        self._bind_job_terminal_listener()
        self.subagent_max_turns = 6
        self.active_run_id = ""
        self.providers = providers if providers is not None else ProviderStore(
            self.workspace, default_base_url=getattr(self.adapter, "base_url", ""),
            default_model=getattr(self.adapter, "model", ""))
        active = self.providers.active
        self._defer_catalog = defer_catalog
        default = self.providers.get("default")
        self._explicit_provider = (
            self._explicit_adapter
            or self._explicit_model_or_base_url
            or str(getattr(active, "id", "default") or "default") != "default")
        svip_complete = svip.get("source") == "svip"
        if svip_complete and active.id == "default" and not self._explicit_provider:
            # A complete SVIP environment is the explicit default backbone for
            # this process when no provider or constructor values were supplied.
            # Do not let an old providers.json layout redirect that default.
            replacement = {
                "base_url": svip["base_url"],
                "model": svip["model"],
                "api_format": "openai",
                "api_key": svip["api_key"],
            }
            if any(getattr(active, key) != value
                   for key, value in replacement.items()):
                for key, value in replacement.items():
                    setattr(active, key, value)
                active._rotate_cache_identity()
        if (default and not default.api_key
                and default.base_url.rstrip("/") == str(getattr(self.adapter, "base_url", "")).rstrip("/")):
            adapter_key = str(getattr(self.adapter, "api_key", "") or "")
            if adapter_key:
                default.api_key = adapter_key
                default._rotate_cache_identity()
        if isinstance(self.adapter, OpenAIChatAdapter):
            self.adapter.api_key = active.api_key
        if active.api_format == "anthropic":
            self._rebuild_adapter(active)
        else:
            if active.base_url:
                self.adapter.base_url = active.base_url
            if active.model:
                self.adapter.model = active.model
        if (self._svip_api_key
                and active.id == "default"
                and str(getattr(self.adapter, "base_url", "")).rstrip("/")
                == str(active.base_url or "").rstrip("/")
                and hasattr(self.adapter, "api_key")):
            self.adapter.api_key = self._svip_api_key
        self._bound_provider = active
        self._window_override = context_window
        self._budget_override = compact_budget
        self._model_lock = self.providers.lock if defer_catalog else threading.RLock()
        self._refresh_model_limits()
        self.status = "idle"
        self._ensure_session()
        if self.store is not None:
            self.hub.bind_store(self.store, self.session_id)
        self.messages: list[dict[str, Any]] = self._load_messages()
        if approval:
            self.policy = WebApprovalPolicy(
                GRANTED_CAPABILITIES, approval_required=APPROVAL_CAPABILITIES,
                workspace=str(self.workspace), version="web-chat-1")
        else:
            self.policy = AllowAllPolicy()
        # 领域注入的意图判断：重复失败时由领域决定要不要向模型追问方向。
        # 缺省 None 表示不仲裁，保持"重复失败即终止"的旧行为。
        self.intent_arbitrator = intent_arbitrator
        self.max_arbitrations = max_arbitrations
        # 外部墙钟预算（如单题 1800 秒评测）以 epoch 秒传入；每次 run 在构建
        # Runtime 时换算成 monotonic deadline，交给内核在超时前主动取消并收尾，
        # 避免外层 timeout 直接截断进程导致状态与摘要丢失。
        self.run_deadline_epoch = (float(run_deadline_epoch)
                                   if run_deadline_epoch is not None else None)
        self.lock = threading.RLock()
        self._engineer_batch_monitor_lock = threading.RLock()
        self._engineer_batch_monitor_events: dict[str, threading.Event] = {}
        self._engineer_batch_monitor_threads: dict[str, threading.Thread] = {}
        self._engineer_batch_monitor_parent_runs: dict[str, str] = {}
        self.busy = False
        self.thread: threading.Thread | None = None
        self._closing = False
        # Keep the session non-idle while an automatic context handoff swaps
        # the worker thread.  This closes the old-thread/new-thread gap where
        # an observer could call close() after seeing busy=False.
        self._handoff_transitioning = False
        # The kernel checks this at every turn/tool boundary. A fresh event is
        # created per run so a previous stop cannot cancel the next message.
        self.cancel_event = threading.Event()
        self.last_run: dict[str, Any] = self._load_last_run()
        self.pending_approvals: list[dict[str, Any]] = []
        # Queue entries wait for the next run; steers are spliced into the
        # next model request of the active run. Both are mirrored into the
        # journal's session_inputs table and restored on construction.
        self.queue: list[dict[str, str]] = []
        self.steers: list[dict[str, str]] = []
        # Keep the selected queue item visible until ``start_run`` has
        # reserved the next run.  Otherwise observers can see ``busy=False``
        # and an empty queue in the small gap between pop and start_run.
        self._queue_starting_id = ""
        self._restore_pending_inputs()
        self._run_count = 0
        self._model_attempt = 0
        self._delta_chars = 0
        self._delta_events: deque[tuple[float, int]] = deque()
        self._run_input_tokens = 0
        self._run_output_tokens = 0
        self._run_started = 0.0
        self._log_handler: HubLogHandler | None = None
        self._goal_projection_grade_invalid = False
        self._goal_projection_conflict = ""
        self._goal: dict[str, Any] | None = self._load_goal_snapshot()
        self._restore_engineer_batch_verifier_from_goal()
        self._restore_goal_verifier_from_goal()
        self._mark_restarted_engineer_batches()
        self._goal_controller: GoalController | None = None
        self._goal_adapter: WebGoalTaskAdapter | None = None
        # A batch submitted immediately after Goal start waits for the parent
        # adapter to bind its dispatcher. The payload is already contract-
        # validated and is cleared on dispatch or parent failure.
        self._pending_engineer_batch: dict[str, Any] | None = None
        # One Goal engineer beat may bind a different adapter. Hooks and
        # cancellation must observe that adapter while the run is live.
        self._active_runtime_adapter: Any | None = None
        self._active_runtime_tool_restore: tuple[Any, dict[str, Any]] | None = None
        self._reconcile_goal_projection()
        self._attach_log_handler()
        if self.store is not None:
            self.pending_approvals = self._pending_approval_records()

    # -- journal ------------------------------------------------------
    def _ensure_session(self) -> None:
        if self.store is None:
            return
        session = self.store.get_session(self.session_id)
        if session is None:
            self.store.create_session(
                self.session_id,
                {"kind": "web-chat", "model": getattr(self.adapter, "model", "")},
                initial_messages=[{"role": "system", "content": self.system_prompt}])
            return
        status = session.get("status") or "idle"
        self.status = status
        if status not in {"idle", "waiting_approval"}:
            self.hub.publish("log", level="warning",
                             message=f"journal session is {status}; "
                                     "run may need recovery")

    def _load_messages(self) -> list[dict[str, Any]]:
        if self.store is not None:
            try:
                loaded = self.store.load_messages(self.session_id)
                if loaded:
                    return loaded
            except Exception:
                pass
        return [{"role": "system", "content": self.system_prompt}]

    def history_snapshot(self) -> dict[str, Any]:
        """Return the complete raw transcript, not the bounded state preview."""
        with self.lock:
            session_id = self.session_id
            memory = list(self.messages)
            event_cursor = self.hub.cursor()
            store = self.store
            if store is None:
                return {
                    "session_id": session_id,
                    "messages": memory,
                    "message_count": len(memory),
                    "persistent": False,
                    "source": "memory",
                    "event_cursor": event_cursor,
                }
            persisted = store.load_messages(session_id)
            messages = persisted
            source = "journal"
            if (len(memory) > len(persisted)
                    and persisted == memory[:len(persisted)]):
                messages = persisted + memory[len(persisted):]
                source = "journal+memory" if persisted else "memory"
            return {
                "session_id": session_id,
                "messages": messages,
                "message_count": len(messages),
                "persistent": True,
                "source": source,
                "event_cursor": event_cursor,
            }

    def _refresh_from_journal(self) -> None:
        if self.store is None:
            return
        try:
            self.messages = self.store.load_messages(self.session_id)
        except Exception:
            pass

    def _load_last_run(self) -> dict[str, Any]:
        """Restore the finished-run summary so the header survives a restart."""
        if self.store is None:
            return {}
        try:
            runs = [run for run in self.store.list_runs(self.session_id)
                    if run.get("status") != "running"]
        except Exception:
            return {}
        if not runs:
            return {}
        last = runs[-1]
        outcome = last.get("outcome") or {}
        return {
            "status": str(last.get("status") or ""),
            "run_id": last.get("run_id"),
            "seconds": outcome.get("duration_seconds"),
            "input_tokens": outcome.get("input_tokens"),
            "output_tokens": outcome.get("output_tokens"),
            "accounted_model_tokens": outcome.get("accounted_model_tokens"),
            "max_model_tokens": outcome.get("max_model_tokens"),
            "usage_complete": outcome.get("usage_complete"),
            "finished_at": last.get("ended_at"),
        }

    def _write_event_jsonl(self, event) -> None:
        if self.store is None:
            return
        record = {
            "ts": round(time.time(), 6),
            "session_id": str(getattr(event, "session_id", "") or ""),
            "run_id": str(getattr(event, "run_id", "") or ""),
            "turn_id": str(getattr(event, "turn_id", "") or ""),
            "sequence": int(getattr(event, "sequence", 0) or 0),
            "kind": str(getattr(event, "kind", "") or ""),
            "payload": dict(getattr(event, "payload", {}) or {}),
        }
        try:
            self.journal_dir.mkdir(parents=True, exist_ok=True)
            with (self.journal_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    # -- hooks --------------------------------------------------------
    def _on_event(self, event) -> None:
        payload = dict(getattr(event, "payload", {}) or {})
        kind = str(getattr(event, "kind", ""))
        self._write_event_jsonl(event)
        view = present(event)
        if view is None and kind in {"message_committed", "message_tombstoned", "tool_batch_summary"}:
            return
        if isinstance(view, MessageDelta):
            self._on_delta(view.channel, view.text, view.message_id)
            return
        if isinstance(view, ToolStarted):
            # The event panel only relays ``kernel_event``; a dedicated event
            # lets the page create the tool card with its name and arguments.
            self.hub.publish(
                "tool_call",
                call_id=payload.get("call_id", ""),
                name=payload.get("name", ""),
                arguments=payload.get("arguments", "{}"))
        self.hub.publish(
            "kernel_event",
            event_kind=kind,
            sequence=int(getattr(event, "sequence", 0) or 0),
            run_id=str(getattr(event, "run_id", "") or ""),
            turn_id=str(getattr(event, "turn_id", "") or ""),
            payload=payload)

    def _locked_run_id(self) -> str:
        lock = getattr(self, "lock", None)
        if lock is None:
            return ""
        with lock:
            return getattr(self, "active_run_id", "")

    def _goal_path(self) -> Path:
        return self.journal_dir / "goal.json"

    def _load_goal_proposal(self) -> dict[str, Any] | None:
        """Load a complete server-owned proposal, failing closed on corruption."""
        if self.store is None:
            return None
        try:
            payload = json.loads(self._goal_path().read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return None
        if not isinstance(payload, dict) or payload.get("schema") != 1:
            return None
        proposal = payload.get("proposal")
        if not isinstance(proposal, dict):
            return None
        required = {
            "proposal_id", "session_id", "goal_id", "generation", "task_id",
            "intent_hash", "envelope_hash", "handoff_id", "response_sha256",
            "status", "bundles",
        }
        allowed = (
            required
            | {"bundle_set_hash", "advisor_budget", "goal_verifier_descriptor"}
            | _REPLAN_PARENT_FIELDS
        )
        proposal_keys = set(proposal)
        if (not required.issubset(proposal_keys)
                or not proposal_keys.issubset(allowed)
                or proposal.get("session_id") != self.session_id):
            return None
        if proposal.get("status") not in {"pending", "approved"}:
            return None
        if (not isinstance(proposal.get("bundles"), list)
                or not proposal["bundles"]
                or any(not isinstance(item, Mapping) for item in proposal["bundles"])):
            return None
        if (type(proposal.get("generation")) is not int
                or proposal["generation"] < 0):
            return None
        parent_fields = proposal_keys & _REPLAN_PARENT_FIELDS
        if parent_fields and parent_fields != _REPLAN_PARENT_FIELDS:
            return None
        if parent_fields:
            parent_task_id = proposal.get("parent_task_id")
            parent_task_generation = proposal.get("parent_task_generation")
            parent_revision = proposal.get("parent_snapshot_revision")
            parent_sha256 = proposal.get("parent_snapshot_sha256")
            if (not isinstance(parent_task_id, str)
                    or not parent_task_id.strip()
                    or len(parent_task_id) > 256
                    or any(char.isspace() for char in parent_task_id)
                    or type(parent_task_generation) is not int
                    or parent_task_generation < 1
                    or type(parent_revision) is not int
                    or parent_revision < 0
                    or not isinstance(parent_sha256, str)
                    or len(parent_sha256) != 64
                    or any(char not in "0123456789abcdef"
                           for char in parent_sha256)
                    or not isinstance(proposal.get("parent_bundle"), Mapping)):
                return None
            try:
                parent_bundle = GoalContractBundle.from_dict(
                    proposal["parent_bundle"])
            except (KeyError, TypeError, ValueError):
                return None
            if (parent_bundle.engineer_envelope.task_id != parent_task_id
                    or parent_bundle.intent_slice.parent_goal_id !=
                    proposal.get("goal_id")
                    or parent_bundle.intent_slice.generation + 1 !=
                    proposal.get("generation")):
                return None
        if "advisor_budget" in proposal:
            budget = proposal["advisor_budget"]
            if not isinstance(budget, Mapping):
                return None
            required_budget = {"attempts_used", "tokens_used", "enforced"}
            limit_budget = {"max_tokens", "max_attempts"}
            if (not required_budget.issubset(budget)
                    or not set(budget).issubset(required_budget | limit_budget)
                    or not (set(budget) & limit_budget)):
                return None
            if (any(type(budget.get(key)) is not int or budget[key] < 0
                    for key in ("attempts_used", "tokens_used")
                    + tuple(set(budget) & limit_budget))
                    or type(budget.get("enforced")) is not bool):
                return None
        try:
            bundle_set = self._proposal_bundle_set(proposal)
        except (TypeError, ValueError, KeyError):
            return None
        normalized = dict(proposal)
        normalized["bundle_set_hash"] = bundle_set.bundle_set_hash
        if "goal_verifier_descriptor" in proposal:
            try:
                raw_descriptor = proposal["goal_verifier_descriptor"]
                if (not isinstance(raw_descriptor, Mapping)
                        or set(raw_descriptor) != {
                            "verifier_id", "version", "rubric_hash"}):
                    raise ValueError("invalid Goal verifier descriptor fields")
                normalized["goal_verifier_descriptor"] = (
                    VerifierDescriptor.from_dict(
                        raw_descriptor).to_dict())
            except (TypeError, ValueError):
                return None
        return normalized

    @staticmethod
    def _proposal_bundle(record: Mapping[str, Any], task_id: str) -> GoalContractBundle:
        bundles = record.get("bundles")
        if not isinstance(bundles, list):
            raise ValueError("proposal bundles are missing")
        for raw in bundles:
            try:
                bundle = GoalContractBundle.from_dict(raw)
            except (TypeError, ValueError, KeyError):
                continue
            if bundle.engineer_envelope.task_id == task_id:
                return bundle
        raise ValueError("proposal task_id is not present")

    @staticmethod
    def _proposal_bundle_set(record: Mapping[str, Any]) -> GoalContractBundleSet:
        bundles = record.get("bundles")
        if not isinstance(bundles, list):
            raise ValueError("proposal bundles are missing")
        parsed = tuple(GoalContractBundle.from_dict(item) for item in bundles)
        raw_hash = record.get("bundle_set_hash", "")
        if not isinstance(raw_hash, str):
            raise ValueError("proposal bundle_set_hash must be text")
        return GoalContractBundleSet(
            parsed, bundle_set_hash=raw_hash,
        )

    @staticmethod
    def _proposal_metadata(record: Mapping[str, Any]) -> dict[str, Any]:
        metadata = {
            key: record.get(key, "") for key in (
                "proposal_id", "session_id", "goal_id", "generation", "task_id",
                "intent_hash", "envelope_hash", "handoff_id", "response_sha256",
                "status", "bundle_set_hash",
            )
        }
        for key in (
                "parent_task_id", "parent_task_generation",
                "parent_snapshot_revision", "parent_snapshot_sha256"):
            if key in record:
                metadata[key] = record[key]
        if "advisor_budget" in record:
            metadata["advisor_budget"] = dict(record["advisor_budget"])
        return metadata

    def _safe_goal_grade(self, value: Any) -> dict[str, Any] | None:
        if value is None:
            return None
        try:
            grade = BinaryGrade.from_dict(value)
            bundle = self.goal_contract_bundle
            if bundle is not None:
                expected = BinaryGrade.from_envelope(
                    bundle.engineer_envelope, grade.item_scores, grade.authority,
                )
                if grade.to_dict() != expected.to_dict():
                    return None
            return grade.to_dict()
        except Exception:
            return None

    def _contract_bundle_missing_error(self) -> dict[str, Any] | None:
        with self.lock:
            blocked = bool(self._goal and self._goal.get("contract_bound")) and (
                self.goal_contract_bundle is None)
        if not blocked:
            return None
        return self._goal_result(
            False,
            error="contract bundle required for recovery",
            error_code="contract_bundle_required",
        )

    def _load_goal_snapshot(self) -> dict[str, Any] | None:
        """Load the bounded Goal projection and fail closed on stale data."""
        if self.store is None:
            return None
        try:
            payload = json.loads(self._goal_path().read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            payload = None
        if (not isinstance(payload, dict)
                or payload.get("schema") != 1
                or payload.get("session_id") != self.session_id):
            try:
                durable = json.loads(
                    (self.journal_dir / "goal-state.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError, TypeError):
                return None
            if not isinstance(durable, dict) or not durable.get("goal_id"):
                return None
            payload = {
                "schema": 1,
                "session_id": self.session_id,
                "goal": durable,
            }
        raw_goal = payload.get("goal")
        if not isinstance(raw_goal, dict) or not raw_goal.get("goal_id"):
            try:
                durable = json.loads(
                    (self.journal_dir / "goal-state.json").read_text(encoding="utf-8")
                )
            except (OSError, ValueError, TypeError):
                return None
            if not isinstance(durable, dict) or not durable.get("goal_id"):
                return None
            payload = {
                "schema": 1,
                "session_id": self.session_id,
                "goal": durable,
            }
            raw_goal = durable
        if (not isinstance(raw_goal.get("goal_id"), str)
                or not isinstance(raw_goal.get("status"), str)):
            return None
        goal = {key: raw_goal.get(key) for key in GOAL_FIELDS}
        goal["failure_classification"] = ""
        raw_verifier_descriptor = goal.get("verifier_descriptor")
        if raw_verifier_descriptor is not None:
            try:
                goal["verifier_descriptor"] = VerifierDescriptor.from_dict(
                    raw_verifier_descriptor).to_dict()
            except (TypeError, ValueError):
                # Keep a bounded marker so recovery fails closed with the
                # normal verifier-required response instead of guessing.
                goal["verifier_descriptor"] = {"invalid": True}
        raw_goal_verifier_descriptor = goal.get("goal_verifier_descriptor")
        if raw_goal_verifier_descriptor is not None:
            try:
                if (not isinstance(raw_goal_verifier_descriptor, Mapping)
                        or set(raw_goal_verifier_descriptor) != {
                            "verifier_id", "version", "rubric_hash"}):
                    raise ValueError("invalid Goal verifier descriptor fields")
                goal["goal_verifier_descriptor"] = VerifierDescriptor.from_dict(
                    raw_goal_verifier_descriptor).to_dict()
            except (TypeError, ValueError):
                # Host verifier metadata is required for restart recovery.
                # Retain only a bounded invalid sentinel and fail closed.
                goal["goal_verifier_descriptor"] = {"invalid": True}
        if not isinstance(goal.get("objective"), str) or not goal["objective"].strip():
            return None
        if not isinstance(goal.get("acceptance"), str) or not goal["acceptance"].strip():
            return None
        try:
            goal["beat_count"] = int(goal.get("beat_count") or 0)
            goal["generation"] = int(goal.get("generation") or 0)
        except (OverflowError, TypeError, ValueError):
            return None
        if goal["beat_count"] < 0 or goal["generation"] < 0:
            return None
        raw_evidence = goal.get("evidence_refs")
        if raw_evidence is None:
            goal["evidence_refs"] = []
        elif (not isinstance(raw_evidence, (list, tuple))
              or len(raw_evidence) > _MAX_EVIDENCE_REFS
              or any(not isinstance(item, str) or not item.strip()
                     or len(item) > _MAX_EVIDENCE_REF_LENGTH
                     for item in raw_evidence)):
            return None
        else:
            goal["evidence_refs"] = list(raw_evidence)
        goal["can_resume"] = bool(goal.get("can_resume"))
        goal["run_id"] = str(goal.get("run_id") or "")
        execution = goal.get("execution")
        goal["execution"] = execution if isinstance(execution, dict) else None
        if (isinstance(execution, dict)
                and goal["run_id"]
                and isinstance(getattr(self, "last_run", None), Mapping)
                and self.last_run.get("run_id") == goal["run_id"]):
            usage = self._goal_usage_projection(execution, self.last_run)
            if usage is not None:
                execution = dict(execution)
                execution["usage"] = usage
                goal["execution"] = execution
        goal["task_id"] = str(goal.get("task_id") or "")
        goal["task_status"] = str(goal.get("task_status") or "")
        raw_task_generation = goal.get("task_generation")
        goal["task_generation"] = (
            int(raw_task_generation) if type(raw_task_generation) is int
            and raw_task_generation >= 1 else None)
        goal["contract_bound"] = bool(goal.get("contract_bound"))
        for field in ("intent_hash", "envelope_hash", "handoff_id"):
            goal[field] = str(goal.get(field) or "")
        raw_grade = goal.get("last_grade")
        projection_grade = self._safe_goal_grade(raw_grade)
        goal["last_grade"] = projection_grade
        invalid_grade = raw_grade is not None and projection_grade is None
        durable: dict[str, Any] | None = None
        durable_refs: dict[str, str] = {}
        durable_failure_classification = ""
        try:
            candidate = json.loads((self.journal_dir / "goal-state.json").read_text(
                encoding="utf-8"))
            if (isinstance(candidate, dict)
                    and candidate.get("goal_id") == goal["goal_id"]):
                durable = candidate
                durable_failure_classification = _safe_goal_failure_classification(
                    candidate.get("failure_classification"))
                for field in ("intent_hash", "envelope_hash", "handoff_id"):
                    value = candidate.get(field)
                    if isinstance(value, str) and value:
                        durable_refs[field] = value
        except (OSError, ValueError, TypeError):
            durable_refs = {}
        goal["failure_classification"] = durable_failure_classification
        if durable_refs:
            goal["contract_bound"] = True
            for field, value in durable_refs.items():
                if not goal[field]:
                    goal[field] = value
        durable_grade = self._safe_goal_grade(
            durable.get("last_grade") if durable is not None else None)
        if (raw_grade is not None
                and (projection_grade is None
                     or durable_grade is None
                     or projection_grade != durable_grade)):
            goal["last_grade"] = None
            invalid_grade = True
            self._goal_projection_grade_invalid = True
        if goal["contract_bound"] and self.goal_contract_bundle is None:
            goal.update(
                status="needs_reconciliation", phase="reconciliation",
                next_action="reinject_contract_bundle",
                reason="contract bundle required for recovery", can_resume=False,
            )
        elif invalid_grade:
            goal.update(
                status="needs_reconciliation", phase="reconciliation",
                next_action="reconcile", reason="invalid binary grade", can_resume=False,
            )
        if (str(goal.get("status") or "") in GOAL_ACTIVE_STATUSES
                and str(goal.get("status") or "") != "paused"):
            goal.update(
                status="recovery_required", phase="recovery",
                next_action="recover", reason="web process restarted",
                can_resume=True,
            )
        return goal

    def _restore_engineer_batch_verifier_from_goal(self) -> None:
        """Resolve a persisted verifier descriptor through the local allowlist."""
        if isinstance(getattr(
                self, "_engineer_batch_verifier_explicit_descriptor", None),
                VerifierDescriptor):
            return
        goal = getattr(self, "_goal", None)
        if not isinstance(goal, Mapping):
            return
        stored, descriptor = self._stored_goal_verifier_metadata(
            goal.get("verifier_descriptor"))
        if not stored:
            return
        # Persisted metadata is authoritative during restart.  Clear any
        # injected bare callable before resolving so failures stay closed.
        self.engineer_batch_verifier = None
        self.engineer_batch_verifier_descriptor = descriptor
        if descriptor is None:
            return
        resolved, bound_descriptor = (
            self._engineer_batch_verifier_binding_for_bundle(
                getattr(self, "goal_contract_bundle", None)))
        if callable(resolved) and bound_descriptor is not None:
            self.engineer_batch_verifier = resolved
            self.engineer_batch_verifier_descriptor = bound_descriptor

    @staticmethod
    def _stored_verifier_descriptor(value: Any) -> VerifierDescriptor | None:
        if not isinstance(value, Mapping) or value.get("invalid"):
            return None
        if set(value) != {"verifier_id", "version", "rubric_hash"}:
            return None
        try:
            return VerifierDescriptor.from_dict(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _goal_snapshot_matches_contract(
            goal: Mapping[str, Any], bundle: GoalContractBundle) -> bool:
        return bool(
            goal.get("goal_id") == bundle.intent_slice.parent_goal_id
            and goal.get("intent_hash") == bundle.intent_hash
            and goal.get("envelope_hash") == bundle.envelope_hash
            and goal.get("handoff_id") == bundle.handoff_id
        )

    @staticmethod
    def _stored_goal_verifier_metadata(
            value: Any) -> tuple[bool, VerifierDescriptor | None]:
        """Distinguish absent metadata from a stored but invalid descriptor."""
        if value is None:
            return False, None
        return True, ChatSession._stored_verifier_descriptor(value)

    def _goal_verifier_persisted_metadata(
            self, bundle: GoalContractBundle,
    ) -> tuple[bool, list[VerifierDescriptor]]:
        found = False
        candidates: list[VerifierDescriptor] = []
        proposal = getattr(self, "_goal_proposal", None)
        if isinstance(proposal, Mapping):
            try:
                proposal_bundle = self._proposal_bundle(
                    proposal, str(proposal["task_id"]))
            except (KeyError, TypeError, ValueError):
                proposal_bundle = None
            if (isinstance(proposal_bundle, GoalContractBundle)
                    and self._same_contract_binding(proposal_bundle, bundle)):
                stored, parsed = self._stored_goal_verifier_metadata(
                    proposal.get("goal_verifier_descriptor"))
                found = found or stored
                if parsed is not None:
                    candidates.append(parsed)
        current_goal = getattr(self, "goal_contract_bundle", None)
        goal = getattr(self, "_goal", None)
        if (isinstance(current_goal, GoalContractBundle)
                and isinstance(goal, Mapping)
                and self._same_contract_binding(current_goal, bundle)
                and self._goal_snapshot_matches_contract(goal, current_goal)):
            stored, parsed = self._stored_goal_verifier_metadata(
                goal.get("goal_verifier_descriptor"))
            found = found or stored
            if parsed is not None and parsed not in candidates:
                candidates.append(parsed)
        return found, candidates

    @staticmethod
    def _goal_verifier_bundle_key(
            bundle: GoalContractBundle) -> tuple[str, str, str, str] | None:
        try:
            rubric_hash = _rubric_hash(bundle.engineer_envelope)
        except Exception:
            return None
        return (
            bundle.intent_hash,
            bundle.envelope_hash,
            bundle.handoff_id,
            rubric_hash,
        )

    def _materialize_goal_verifier_factory(
            self, bundle: GoalContractBundle,
            expected_descriptor: VerifierDescriptor | None = None,
    ) -> tuple[Any | None, VerifierDescriptor | None]:
        """Build and register a verifier for a model-produced Rubric.

        The factory only supplies executable code for an explicitly registered
        evidence reference.  Its descriptor remains bound to the exact Rubric
        hash and is persisted like any other Goal verifier descriptor.
        """
        factories = getattr(self, "goal_verifier_factories", None)
        registry = getattr(self, "goal_verifier_registry", None)
        if (not callable(getattr(factories, "build", None))
                or not callable(getattr(registry, "register", None))):
            return None, None
        key = self._goal_verifier_bundle_key(bundle)
        if key is None:
            return None, expected_descriptor
        required = self._goal_required_verifier_refs((bundle,))
        if not required:
            return None, None
        expected = expected_descriptor
        if expected is None:
            expected = self._goal_verifier_factory_descriptors.get(key)
        try:
            built = factories.build(
                required_refs=required,
                rubric_hash=key[3],
                expected_descriptor=expected,
            )
        except Exception:
            return None, expected
        if not isinstance(built, tuple) or len(built) != 2:
            return None, expected
        descriptor, verifier = built
        if (not isinstance(descriptor, VerifierDescriptor)
                or descriptor.rubric_hash != key[3]
                or not callable(verifier)):
            return None, expected
        if expected is not None and descriptor != expected:
            return None, expected
        if (expected_descriptor is None
                and key in self._goal_verifier_factory_descriptors
                and self._goal_verifier_factory_descriptors[key]
                != descriptor):
            return None, expected
        try:
            resolved = registry.resolve(descriptor)
        except Exception:
            return None, descriptor
        if not callable(resolved):
            try:
                registry.register(descriptor, verifier)
                resolved = registry.resolve(descriptor)
            except Exception:
                return None, descriptor
        if not callable(resolved):
            return None, descriptor
        self._goal_verifier_factory_descriptors[key] = descriptor
        return resolved, descriptor

    def _goal_verifier_binding_for_bundle(
            self, bundle: GoalContractBundle | None,
    ) -> tuple[Any | None, VerifierDescriptor | None]:
        """Resolve only the verifier bound to this exact contract and rubric."""
        if not isinstance(bundle, GoalContractBundle):
            verifier = getattr(self, "goal_verifier", None)
            descriptor = getattr(self, "goal_verifier_descriptor", None)
            if descriptor is None and callable(verifier):
                return verifier, None
            return None, None
        try:
            expected_rubric = _rubric_hash(bundle.engineer_envelope)
        except Exception:
            return None, None
        registry = getattr(self, "goal_verifier_registry", None)
        resolve = getattr(registry, "resolve", None)
        explicit_descriptor = getattr(
            self, "_goal_verifier_explicit_descriptor", None)
        if isinstance(explicit_descriptor, VerifierDescriptor):
            if explicit_descriptor.rubric_hash != expected_rubric:
                return None, None
            try:
                resolved = resolve(explicit_descriptor)
            except Exception:
                resolved = None
            if callable(resolved):
                return resolved, explicit_descriptor
            materialized, materialized_descriptor = (
                self._materialize_goal_verifier_factory(
                    bundle, expected_descriptor=explicit_descriptor)
                if isinstance(bundle, GoalContractBundle) else (None, None)
            )
            if callable(materialized):
                return materialized, materialized_descriptor
            return None, explicit_descriptor

        persisted, candidates = self._goal_verifier_persisted_metadata(bundle)
        if persisted:
            matching = next((candidate for candidate in candidates
                             if candidate.rubric_hash == expected_rubric), None)
            if not callable(resolve):
                return None, matching
            for candidate in candidates:
                if candidate.rubric_hash != expected_rubric:
                    continue
                try:
                    resolved = resolve(candidate)
                except Exception:
                    continue
                if callable(resolved):
                    return resolved, candidate
                materialized, materialized_descriptor = (
                    self._materialize_goal_verifier_factory(
                        bundle, expected_descriptor=candidate)
                    if isinstance(bundle, GoalContractBundle) else (None, None)
                )
                if callable(materialized):
                    return materialized, materialized_descriptor
            return None, matching

        if isinstance(bundle, GoalContractBundle):
            key = self._goal_verifier_bundle_key(bundle)
            cached = (
                self._goal_verifier_factory_descriptors.get(key)
                if key is not None else None
            )
            if cached is not None:
                try:
                    resolved = (
                        resolve(cached) if callable(resolve) else None
                    )
                except Exception:
                    resolved = None
                if callable(resolved):
                    return resolved, cached
            materialized, materialized_descriptor = (
                self._materialize_goal_verifier_factory(bundle)
            )
            if callable(materialized):
                return materialized, materialized_descriptor

        if not callable(resolve):
            return None, None
        verifier = getattr(self, "goal_verifier", None)
        descriptor = getattr(self, "goal_verifier_descriptor", None)
        if descriptor is None and callable(verifier):
            # Bare callables remain an in-process compatibility path only when
            # the current contract has no persisted descriptor metadata.
            return verifier, None
        return None, None

    def _engineer_batch_verifier_binding_for_bundle(
            self, bundle: GoalContractBundle | None,
    ) -> tuple[Any | None, VerifierDescriptor | None]:
        """Resolve only the batch verifier bound to this exact Goal contract."""
        explicit_descriptor = getattr(
            self, "_engineer_batch_verifier_explicit_descriptor", None)
        registry = getattr(self, "engineer_batch_verifier_registry", None)
        resolve = getattr(registry, "resolve", None)
        if not isinstance(bundle, GoalContractBundle):
            verifier = getattr(self, "engineer_batch_verifier", None)
            descriptor = getattr(
                self, "engineer_batch_verifier_descriptor", None)
            if (explicit_descriptor is None and descriptor is None
                    and callable(verifier)):
                return verifier, None
            return None, None
        try:
            expected_rubric = _rubric_hash(bundle.engineer_envelope)
        except Exception:
            return None, None
        if isinstance(explicit_descriptor, VerifierDescriptor):
            if explicit_descriptor.rubric_hash != expected_rubric:
                return None, None
            if not callable(resolve):
                return None, explicit_descriptor
            try:
                resolved = resolve(explicit_descriptor)
            except Exception:
                resolved = None
            if callable(resolved):
                return resolved, explicit_descriptor
            return None, explicit_descriptor

        current_goal = getattr(self, "goal_contract_bundle", None)
        goal = getattr(self, "_goal", None)
        persisted = False
        descriptor = None
        if (isinstance(current_goal, GoalContractBundle)
                and isinstance(goal, Mapping)
                and self._same_contract_binding(current_goal, bundle)
                and self._goal_snapshot_matches_contract(goal, current_goal)):
            persisted, descriptor = self._stored_goal_verifier_metadata(
                goal.get("verifier_descriptor"))
        if persisted:
            if descriptor is None or descriptor.rubric_hash != expected_rubric:
                return None, None
            if not callable(resolve):
                return None, descriptor
            try:
                resolved = resolve(descriptor)
            except Exception:
                resolved = None
            if callable(resolved):
                return resolved, descriptor
            return None, descriptor

        verifier = getattr(self, "engineer_batch_verifier", None)
        stored_descriptor = getattr(
            self, "engineer_batch_verifier_descriptor", None)
        if stored_descriptor is None and callable(verifier):
            # Bare callables remain an in-process compatibility path only when
            # the current contract has no applicable persisted metadata.
            return verifier, None
        return None, None

    @staticmethod
    def _same_contract_binding(
            left: GoalContractBundle, right: GoalContractBundle) -> bool:
        return bool(
            left.intent_hash == right.intent_hash
            and left.envelope_hash == right.envelope_hash
            and left.handoff_id == right.handoff_id
        )

    def _restore_goal_verifier_from_goal(self) -> None:
        """Resolve Goal verifier metadata without persisting executable code."""
        if isinstance(getattr(
                self, "_goal_verifier_explicit_descriptor", None),
                VerifierDescriptor):
            return
        bundles: list[GoalContractBundle] = []
        proposal = getattr(self, "_goal_proposal", None)
        if isinstance(proposal, Mapping):
            try:
                bundles.append(self._proposal_bundle(
                    proposal, str(proposal["task_id"])))
            except (KeyError, TypeError, ValueError):
                pass
        bundle = getattr(self, "goal_contract_bundle", None)
        if isinstance(bundle, GoalContractBundle):
            bundles.append(bundle)
        for bundle in bundles:
            resolved, descriptor = self._goal_verifier_binding_for_bundle(bundle)
            if callable(resolved) and descriptor is not None:
                self.goal_verifier = resolved
                self.goal_verifier_descriptor = descriptor
                return

    def _persist_goal_locked(self) -> bool:
        if self.store is None:
            return False
        try:
            atomic_json(self._goal_path(), {
                "schema": 1,
                "session_id": self.session_id,
                "goal": self._goal_copy_locked(),
                "proposal": self._goal_proposal,
            })
        except (OSError, TypeError, ValueError):
            # The journal remains authoritative for the conversation.  A
            # failed Goal projection must not crash the model worker thread.
            return False
        return True

    def _reconcile_goal_projection(self) -> None:
        """Rebuild the UI projection from the durable Goal and task records."""
        if self.store is None or self._goal is None:
            return
        projection_goal: dict[str, Any] | None = None
        try:
            projection_payload = json.loads(
                self._goal_path().read_text(encoding="utf-8")
            )
            if (isinstance(projection_payload, dict)
                    and projection_payload.get("schema") == 1
                    and projection_payload.get("session_id") == self.session_id
                    and isinstance(projection_payload.get("goal"), dict)
                    and projection_payload["goal"].get("goal_id") ==
                    self._goal.get("goal_id")):
                projection_goal = projection_payload["goal"]
        except (OSError, TypeError, ValueError):
            projection_goal = None
        try:
            payload = json.loads((self.journal_dir / "goal-state.json").read_text(
                encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("goal_id") != self._goal.get("goal_id"):
                return
            durable_status = str(payload.get("status") or "")
            durable_beat = int(payload.get("beat_count") or 0)
            durable_generation = payload.get("task_generation")
            task_id_hint = payload.get("task_id")
            if (not isinstance(task_id_hint, str)
                    or not task_id_hint.strip()):
                candidates = (
                    projection_goal.get("task_id")
                    if isinstance(projection_goal, Mapping) else None,
                    self._goal.get("task_id"),
                )
                task_id_hint = next(
                    (value for value in candidates
                     if isinstance(value, str) and value.strip()),
                    "",
                )
            task = (
                self.store.get_task(task_id_hint)
                if task_id_hint else None
            )
            if task is None and not task_id_hint:
                task = self.store.task_by_request(
                    self.session_id,
                    f"web-goal-request:{self.session_id}:{self._goal.get('goal_id')}",
                )
            durable_grade = self._safe_goal_grade(payload.get("last_grade"))
            invalid_grade = payload.get("last_grade") is not None and durable_grade is None
        except (OSError, RuntimeStoreError, TypeError, ValueError):
            with self.lock:
                if (self._goal is not None
                        and (self._goal.get("contract_bound")
                             or (self.journal_dir / "goal-state.json").exists())):
                    self._goal.update(
                        status="needs_reconciliation", phase="reconciliation",
                        next_action="reconcile",
                        reason="durable goal state unavailable", can_resume=False)
                    self._persist_goal_locked()
            return
        source = projection_goal if projection_goal is not None else self._goal
        projection_status = str(source.get("status") or "")
        projection_status_for_validation = {
            "budget_exceeded": "budget_exhausted",
        }.get(projection_status, projection_status)
        current_beat = int(self._goal.get("beat_count") or 0)
        current_generation = self._goal.get("task_generation")
        projection_task_id = source.get("task_id")
        durable_task_id = payload.get("task_id")
        projection_generation_raw = source.get("task_generation")
        durable_generation_raw = payload.get("task_generation")

        def normalize_generation(value: Any) -> int | None:
            return value if type(value) is int and value >= 1 else None

        projection_generation = normalize_generation(projection_generation_raw)
        durable_generation_value = normalize_generation(durable_generation_raw)
        task_generation_raw = task.get("generation") if task is not None else None
        task_generation = normalize_generation(task_generation_raw)
        projection_is_stale_generation = (
            projection_generation is not None
            and durable_generation_value is not None
            and task_generation is not None
            and projection_generation < durable_generation_value
            and durable_generation_value == task_generation
        )

        def normalize_checkpoint_ref(value: Any) -> tuple[str, bool]:
            if value is None:
                return "", True
            if not isinstance(value, str) or len(value) > _MAX_EVIDENCE_REF_LENGTH:
                return "", False
            return value, True

        projection_checkpoint_ref, projection_checkpoint_valid = (
            normalize_checkpoint_ref(source.get("checkpoint_ref"))
        )
        durable_checkpoint_ref, durable_checkpoint_valid = (
            normalize_checkpoint_ref(payload.get("checkpoint_ref"))
        )
        task_checkpoint_ref, task_checkpoint_valid = normalize_checkpoint_ref(
            task.get("checkpoint_ref") if task is not None else None
        )
        status_conflict = projection_status_for_validation != durable_status
        terminal_conflict = (
            (projection_status_for_validation in _GOAL_TERMINAL_STATUSES)
            != (durable_status in _GOAL_TERMINAL_STATUSES)
            or (
                projection_status_for_validation in _GOAL_TERMINAL_STATUSES
                and durable_status in _GOAL_TERMINAL_STATUSES
                and projection_status_for_validation != durable_status
            )
        )
        reconciliation_reason = ""
        self._goal_projection_conflict = (
            "goal_status_conflict" if (status_conflict or terminal_conflict) else "")
        if durable_status not in _GOAL_TASK_STATUS_BY_STATUS:
            reconciliation_reason = "durable_status_unknown"
        elif projection_status_for_validation not in _GOAL_TASK_STATUS_BY_STATUS:
            reconciliation_reason = "projection_status_unknown"
        elif ((projection_generation_raw is not None
               and projection_generation is None)
              or (durable_generation_raw is not None
                  and durable_generation_value is None)
              or (task_generation_raw is not None and task_generation is None)):
            reconciliation_reason = "task_generation_invalid"
        elif (projection_generation_raw is not None
              or durable_generation_raw is not None):
            if (projection_generation != durable_generation_value
                    and not projection_is_stale_generation):
                reconciliation_reason = "task_generation_mismatch"

        task_id_values = []
        for value in (projection_task_id, durable_task_id):
            if value is None or value == "":
                continue
            if not isinstance(value, str) or not value.strip():
                reconciliation_reason = reconciliation_reason or "task_binding_invalid"
            else:
                task_id_values.append(value)
        if len(set(task_id_values)) > 1:
            reconciliation_reason = reconciliation_reason or "task_binding_mismatch"

        expected_task_status = _GOAL_TASK_STATUS_BY_STATUS.get(durable_status)
        if task is not None:
            task_id = task.get("task_id")
            if (
                    not isinstance(task_id, str)
                    or not task_id.strip()
                    or not isinstance(projection_task_id, str)
                    or not projection_task_id.strip()
                    or not isinstance(durable_task_id, str)
                    or not durable_task_id.strip()
                    or projection_task_id != task_id
                    or durable_task_id != task_id
            ):
                reconciliation_reason = reconciliation_reason or "task_binding_mismatch"
            if (projection_generation_raw is None
                    or durable_generation_raw is None
                    or task_generation is None):
                reconciliation_reason = reconciliation_reason or "task_generation_unbound"
            elif ((projection_generation != task_generation
                   or durable_generation_value != task_generation)
                  and not projection_is_stale_generation):
                reconciliation_reason = reconciliation_reason or "task_generation_mismatch"
            if (expected_task_status is not None
                    and task.get("status") != expected_task_status):
                reconciliation_reason = reconciliation_reason or "task_status_mismatch"
        elif (status_conflict
              or task_id_values
              or projection_generation_raw is not None
              or durable_generation_raw is not None):
            reconciliation_reason = reconciliation_reason or "task_binding_unproven"
        if not (projection_checkpoint_valid
                and durable_checkpoint_valid
                and task_checkpoint_valid):
            reconciliation_reason = reconciliation_reason or "checkpoint_ref_invalid"
        elif task is not None:
            checkpoint_refs = {
                projection_checkpoint_ref,
                durable_checkpoint_ref,
                task_checkpoint_ref,
            }
            projection_checkpoint_is_implicit = (
                projection_checkpoint_ref == ""
                and durable_checkpoint_ref
                and durable_checkpoint_ref == task_checkpoint_ref
            )
            if len(checkpoint_refs) > 1 and not projection_checkpoint_is_implicit:
                reconciliation_reason = reconciliation_reason or "checkpoint_ref_mismatch"
        if reconciliation_reason:
            self._goal_projection_conflict = reconciliation_reason
        # A missing or invalid budget snapshot is a deterministic recovery
        # gate. Keep it visible even when it also exposes a secondary
        # projection mismatch, without relaxing the fail-closed decision.
        goal_reason = str(self._goal.get("reason") or "")
        if goal_reason in _GOAL_BUDGET_GATE_REASONS and reconciliation_reason:
            reconciliation_reason = goal_reason
        if (durable_beat < current_beat
                and projection_status_for_validation == durable_status
                and not (type(durable_generation) is int
                         and type(current_generation) is int
                         and durable_generation > current_generation)
                and not reconciliation_reason):
            return

        mapping = {
            "paused": ("paused", "verification", "verify", True),
            "waiting_approval": ("waiting_approval", "approval", "approve_or_reject", True),
            "needs_reconciliation": ("needs_reconciliation", "reconciliation", "reconcile", True),
            "budget_exhausted": ("budget_exceeded", "budget", "revise_budget", True),
            "completed": ("completed", "done", "", False),
            "cancelled": ("cancelled", "stopped", "resume", True),
            "failed": ("failed", "error", "recover", True),
        }
        contract_missing = bool(self._goal.get("contract_bound")) and (
            self.goal_contract_bundle is None)
        projection_grade_invalid = bool(
            getattr(self, "_goal_projection_grade_invalid", False))
        with self.lock:
            if not projection_grade_invalid and not contract_missing:
                if reconciliation_reason:
                    self._goal.update(
                        status="needs_reconciliation", phase="reconciliation",
                        next_action="reconcile", reason=reconciliation_reason,
                        can_resume=False,
                    )
                elif durable_status in _GOAL_RECOVERY_STATUSES:
                    self._goal.update(
                        status="recovery_required", phase="recovery",
                        next_action="recover",
                        reason=str(payload.get("reason") or "web process restarted")[:200],
                        can_resume=True,
                    )
                elif durable_status in mapping:
                    status, phase, next_action, can_resume = mapping[durable_status]
                    classification = _safe_goal_failure_classification(
                        payload.get("failure_classification"))
                    if classification:
                        status, phase, next_action, can_resume = (
                            _goal_failure_route(classification))
                        if status == "budget_exhausted":
                            status = "budget_exceeded"
                    if (status == "needs_reconciliation"
                            and str(payload.get("reason") or "")
                            in _GOAL_BUDGET_GATE_REASONS):
                        can_resume = False
                    self._goal.update(
                        status=status, phase=phase, next_action=next_action,
                        reason=str(payload.get("reason") or "")[:200],
                        can_resume=can_resume,
                        failure_classification=classification,
                    )
            self._goal["beat_count"] = durable_beat
            if durable_checkpoint_valid:
                self._goal["checkpoint_ref"] = durable_checkpoint_ref
            elif not projection_checkpoint_valid:
                self._goal["checkpoint_ref"] = ""
            task_id = payload.get("task_id") or (task or {}).get("task_id")
            if isinstance(task_id, str):
                self._goal["task_id"] = task_id
            task_generation = payload.get("task_generation")
            if type(task_generation) is not int and task is not None:
                task_generation = task.get("generation")
            if type(task_generation) is int and task_generation >= 1:
                self._goal["task_generation"] = task_generation
            if task is not None:
                self._goal["task_status"] = str(task.get("status") or "")
            if projection_grade_invalid:
                self._goal["last_grade"] = None
            elif durable_grade is not None:
                self._goal["last_grade"] = durable_grade
            elif invalid_grade:
                self._goal["last_grade"] = None
            if isinstance(payload.get("evidence_refs"), list):
                self._goal["evidence_refs"] = [
                    str(item) for item in payload["evidence_refs"]
                    if isinstance(item, str) and item.strip()
                ][:32]
            if (projection_grade_invalid or invalid_grade) and not contract_missing:
                self._goal.update(
                    status="needs_reconciliation", phase="reconciliation",
                    next_action="reconcile", reason="invalid binary grade",
                    can_resume=False)
            if contract_missing:
                self._goal.update(
                    status="needs_reconciliation", phase="reconciliation",
                    next_action="reinject_contract_bundle",
                    reason="contract bundle required for recovery", can_resume=False)
            self._persist_goal_locked()

    def _goal_copy_locked(self) -> dict[str, Any] | None:
        if self._goal is None:
            return None
        goal = {key: self._goal.get(key) for key in GOAL_FIELDS}
        goal["beat_count"] = int(goal.get("beat_count") or 0)
        goal["generation"] = int(goal.get("generation") or 0)
        goal["evidence_refs"] = [str(item) for item in goal.get("evidence_refs") or []]
        goal["can_resume"] = bool(goal.get("can_resume"))
        raw_handoff_confirmed = goal.get("handoff_confirmed")
        goal["handoff_confirmed"] = (
            raw_handoff_confirmed
            if type(raw_handoff_confirmed) is bool else False)
        if not isinstance(goal.get("execution"), dict):
            goal["execution"] = None
        goal["run_id"] = str(goal.get("run_id") or "")
        goal["task_id"] = str(goal.get("task_id") or "")
        goal["task_status"] = str(goal.get("task_status") or "")
        raw_task_generation = goal.get("task_generation")
        goal["task_generation"] = (
            int(raw_task_generation) if type(raw_task_generation) is int
            and raw_task_generation >= 1 else None)
        goal["contract_bound"] = bool(goal.get("contract_bound"))
        for field in ("intent_hash", "envelope_hash", "handoff_id"):
            goal[field] = str(goal.get(field) or "")
        goal["failure_classification"] = _safe_goal_failure_classification(
            goal.get("failure_classification"))
        goal["last_grade"] = self._safe_goal_grade(goal.get("last_grade"))
        return goal

    def _model_roles_payload(self) -> dict[str, Any]:
        """Return secret-free advisor/engineer model and prompt identities."""
        advisor = self.prompt_profile
        engineer = self.engineer_prompt_profile
        bundle = self.goal_contract_bundle
        if engineer is None and bundle is not None:
            engineer = bundle.engineer_envelope.prompt_profile
        handoff = None if bundle is None else bundle.context_handoff

        def profile_payload(profile: PromptProfile | None) -> dict[str, Any] | None:
            return profile.to_dict() if isinstance(profile, PromptProfile) else None

        return {
            "advisor_profile": profile_payload(advisor),
            "engineer_profile": profile_payload(engineer),
            "advisor_model": advisor.model_id if isinstance(advisor, PromptProfile) else "",
            "engineer_model": (
                engineer.model_id if isinstance(engineer, PromptProfile)
                else (handoff.target_model_id if handoff is not None else "")
            ),
        }

    def _mark_restarted_engineer_batches(self) -> None:
        """Recover unfinished batches and replay durable failure projections."""
        if self.store is None or not isinstance(self._goal, dict):
            return
        goal_id = self._goal.get("goal_id")
        if not isinstance(goal_id, str) or not goal_id:
            return
        try:
            self.store.mark_engineer_batches_recovery(self.session_id, goal_id)
        except Exception:
            # Goal recovery remains available even if the optional batch
            # discovery write cannot be completed on this startup.
            self.hub.publish(
                "log", level="warning",
                message="engineer batch recovery discovery was unavailable",
            )
        try:
            self._flush_engineer_batch_failure_projections(goal_id=goal_id)
        except Exception:
            self.hub.publish(
                "log", level="warning",
                message="engineer batch failure projection replay was unavailable",
            )

    def _engineer_batches_projection(
            self, *, fail_closed: bool = False) -> list[dict[str, Any]]:
        if self.store is None:
            if fail_closed:
                raise RuntimeError("engineer batch journal unavailable")
            return []
        try:
            return self.store.list_engineer_batches(self.session_id)
        except Exception as exc:
            try:
                self.hub.publish(
                    "log", level="warning",
                    message="engineer batch projection was unavailable",
                )
            except Exception:
                pass
            if fail_closed:
                raise RuntimeError(
                    "engineer batch projection unavailable") from exc
            return []

    @staticmethod
    def _engineer_batch_budget_mismatch(
            batch: Mapping[str, Any],
            bundles_by_task: Mapping[str, GoalContractBundle],
            ) -> str | None:
        """Return a safe reason when persisted child budgets drift from envelopes."""
        runtime = batch.get("runtime_config")
        if not isinstance(runtime, Mapping):
            return "engineer_batch_runtime_config_missing"
        limits = runtime.get("per_engineer_limits")
        task_ids = batch.get("task_ids")
        if not isinstance(task_ids, list) or not task_ids:
            return "engineer_batch_task_ids_missing"
        if not isinstance(limits, Mapping):
            for task_id in task_ids:
                bundle = bundles_by_task.get(task_id)
                if (bundle is not None
                        and isinstance(bundle.engineer_envelope.budget_contract,
                                        EngineerBudgetContract)):
                    return "engineer_batch_per_engineer_limits_missing"
            return None
        for task_id in task_ids:
            bundle = bundles_by_task.get(task_id)
            if bundle is None:
                return "engineer_batch_task_binding_missing"
            contract = bundle.engineer_envelope.budget_contract
            if contract is None:
                continue
            persisted = limits.get(task_id)
            if not isinstance(persisted, Mapping):
                return "engineer_batch_per_engineer_budget_missing"
            if (persisted.get("max_model_tokens") != contract.max_model_tokens
                    or persisted.get("max_request_attempts") != contract.max_attempts):
                return "engineer_batch_budget_contract_mismatch"
        return None

    def _goal_snapshot_locked(self) -> dict[str, Any]:
        goal = self._goal_copy_locked()
        active = bool(goal and (
            self.busy or str(goal.get("status") or "") in GOAL_ACTIVE_STATUSES))
        return {
            "session_id": self.session_id,
            "goal": goal,
            "status": self.status,
            "active": active,
            "event_cursor": self.hub.cursor(),
        }

    def goal_snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe Goal projection without transcript/tool payloads."""
        with self.lock:
            snapshot = self._goal_snapshot_locked()
        snapshot["engineer_batches"] = self._engineer_batches_projection()
        return snapshot

    def _publish_goal_state(self) -> dict[str, Any] | None:
        with self.lock:
            self._persist_goal_locked()
            snapshot = self._goal_snapshot_locked()
        if snapshot["goal"] is None:
            return None
        snapshot["engineer_batches"] = self._engineer_batches_projection()
        return self.hub.publish("goal_state", **snapshot)

    def _goal_result(self, ok: bool, **extra: Any) -> dict[str, Any]:
        payload = {"ok": bool(ok), **extra}
        payload.update(self.goal_snapshot())
        return payload

    def _publish_goal_recovery_result(self, result: Mapping[str, Any]) -> None:
        """Expose bounded recovery evidence on the Goal-only event stream."""
        recovery = result.get("recovery")
        try:
            safe_recovery = json.loads(json.dumps(recovery, ensure_ascii=False))
        except (TypeError, ValueError):
            safe_recovery = {"kind": "unserializable"}
        self.hub.publish(
            "goal_recovery_result",
            ok=bool(result.get("ok")),
            error=str(result.get("error") or "")[:200],
            recovery=safe_recovery,
            goal=self.goal_snapshot().get("goal"),
            engineer_batches=self._engineer_batches_projection(),
            session_id=self.session_id,
        )

    def _block_goal_recovery_for_engineer_batch(
            self, owner: str, engineer_batches: list[dict[str, Any]], *,
            error: str, error_code: str,
            recovery_blocked: str) -> dict[str, Any]:
        with self.lock:
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            updates = {
                "status": "needs_reconciliation",
                "phase": "reconciliation",
                "next_action": "reconcile_engineer_batch",
                "can_resume": False,
                "reason": error,
            }
            if recovery_blocked == "engineer_batch_recovery_required":
                updates["failure_classification"] = (
                    ENGINEER_BATCH_RECOVERY_REQUIRED)
            self._goal.update(**updates)
            self._persist_goal_locked()
            goal = self._goal_copy_locked()
        self._publish_goal_state()
        self.hub.publish(
            "goal_recovery",
            owner=owner,
            goal=goal,
            engineer_batches=engineer_batches,
            recovery_blocked=recovery_blocked,
            session_id=self.session_id,
        )
        result = self._goal_result(
            False,
            error=error,
            error_code=error_code,
            engineer_batches=engineer_batches,
        )
        result["engineer_batches"] = engineer_batches
        self._publish_goal_recovery_result(result)
        return result

    def _promote_engineer_terminal_markers(self) -> None:
        """Promote bound child markers into receipts and limited failure outcomes."""
        if self.store is None:
            return
        try:
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            return
        for batch in batches:
            batch_status = str(batch.get("status") or "")
            if batch_status == "completed":
                continue
            backfill_outcome_only = batch_status == "failed"
            if backfill_outcome_only and batch.get("outcome") is not None:
                continue
            markers = batch.get("terminal_markers")
            children = batch.get("children")
            if not isinstance(markers, list) or not markers:
                continue
            if not isinstance(children, list) or not children:
                continue
            approved_bundle_set = None
            current_set = getattr(self, "goal_contract_bundle_set", None)
            candidate = self._goal_proposal
            if (isinstance(current_set, GoalContractBundleSet)
                    and current_set.bundle_set_hash == batch.get("bundle_set_hash")
                    and isinstance(candidate, Mapping)
                    and candidate.get("status") == "approved"
                    and candidate.get("proposal_id") == batch.get("proposal_id")
                    and candidate.get("goal_id") == batch.get("goal_id")):
                approved_bundle_set = current_set
            if approved_bundle_set is None and isinstance(candidate, Mapping):
                try:
                    parsed = self._proposal_bundle_set(candidate)
                    if (candidate.get("status") == "approved"
                            and parsed.bundle_set_hash == batch.get("bundle_set_hash")
                            and candidate.get("proposal_id") == batch.get("proposal_id")
                            and candidate.get("goal_id") == batch.get("goal_id")):
                        approved_bundle_set = parsed
                except (KeyError, TypeError, ValueError):
                    approved_bundle_set = None
            if approved_bundle_set is None:
                persisted = self._load_goal_proposal()
                if isinstance(persisted, Mapping):
                    try:
                        parsed = self._proposal_bundle_set(persisted)
                        if (persisted.get("status") == "approved"
                                and parsed.bundle_set_hash == batch.get("bundle_set_hash")
                                and persisted.get("proposal_id") == batch.get("proposal_id")
                                and persisted.get("goal_id") == batch.get("goal_id")):
                            approved_bundle_set = parsed
                    except (KeyError, TypeError, ValueError):
                        approved_bundle_set = None
            if approved_bundle_set is None:
                continue
            bundles_by_task = {
                bundle.engineer_envelope.task_id: bundle
                for bundle in approved_bundle_set.bundles
            }
            budget_reason = self._engineer_batch_budget_mismatch(
                batch, bundles_by_task)
            if budget_reason is not None:
                try:
                    self.store.update_engineer_batch(
                        self.session_id, str(batch["batch_id"]),
                        "recovery_required",
                        outcome={"error_code": budget_reason},
                        expected_status=str(batch.get("status") or ""),
                        recovery_reason=budget_reason,
                    )
                except Exception:
                    pass
                continue
            evidence_allowlists: dict[str, tuple[str, ...]] = {}
            rubric_hashes: dict[str, str] = {}
            expected_generations: dict[str, int] = {}
            bundles_by_child: dict[str, Any] = {}
            try:
                for child in children:
                    child_id = child["child_id"]
                    bundle = bundles_by_task.get(child["task_id"])
                    if (bundle is None
                            or child.get("envelope_hash") != bundle.envelope_hash):
                        raise ValueError("engineer child envelope binding mismatch")
                    envelope = bundle.engineer_envelope
                    allowlist = set(envelope.required_evidence)
                    allowlist.update(
                        evidence
                        for rubric in envelope.acceptance_rubric
                        for evidence in rubric.required_evidence
                    )
                    zero_scores = tuple(
                        BinaryScore(rubric.rubric_id, 0, ())
                        for rubric in envelope.acceptance_rubric
                    )
                    bundles_by_child[child_id] = bundle
                    evidence_allowlists[child_id] = tuple(sorted(allowlist))
                    rubric_hashes[child_id] = BinaryGrade.from_envelope(
                        envelope, zero_scores, "automated_check").rubric_hash
                    expected_generations[child_id] = envelope.generation
            except Exception:
                continue
            marker_by_child = {
                marker.get("child_id"): marker
                for marker in markers
                if isinstance(marker, Mapping)
            }
            projected: list[dict[str, Any]] = []
            failure_entries: list[tuple[str, str]] = []
            for child in children:
                child_id = child.get("child_id")
                if not isinstance(child_id, str):
                    continue
                marker = marker_by_child.get(child_id)
                if not isinstance(marker, Mapping):
                    continue
                bundle = bundles_by_child.get(child_id)
                envelope = (bundle.engineer_envelope
                            if bundle is not None else None)
                refs = marker.get("evidence_refs")
                bound = (
                    envelope is not None
                    and marker.get("session_id") == self.session_id
                    and marker.get("batch_id") == batch.get("batch_id")
                    and marker.get("task_id") == child.get("task_id")
                    and marker.get("generation") == envelope.generation
                    and marker.get("generation") == child.get("generation")
                    and marker.get("envelope_hash") == envelope.envelope_hash
                    and marker.get("envelope_hash") == child.get("envelope_hash")
                    and marker.get("status") in {
                        "completed", "failed", "cancelled", "timed_out", "killed",
                    }
                    and isinstance(marker.get("run_id"), str)
                    and bool(marker.get("run_id"))
                    and isinstance(refs, list)
                    and len(set(refs)) == len(refs)
                    and all(isinstance(ref, str)
                            and ref in evidence_allowlists.get(child_id, ())
                            for ref in refs)
                    and marker.get("needs_reconciliation") is False
                )
                if bound and str(marker.get("status")) == "failed":
                    classification = _safe_goal_failure_classification(
                        marker.get("reason_code"))
                    failure_entries.append((
                        classification
                        if classification in _SAFE_ERROR_ROUTES
                        else "UNKNOWN_ERROR",
                        "unknown",
                    ))
                # A terminal failed batch may be enriched once with its
                # durable outcome, but its children are never reopened.
                if backfill_outcome_only:
                    continue
                if ("receipt_hash" in child and
                        "receipt_authority" in child):
                    continue
                update: dict[str, Any] = {
                    "child_id": child_id,
                    "status": "needs_reconciliation",
                }
                if not bound:
                    projected.append(update)
                    continue
                try:
                    status = str(marker["status"])
                    grade = None
                    if status == "completed":
                        grade = WebSubagentBridge._grade_from_evidence(
                            envelope, set(refs))
                        if grade.status == "needs_reconciliation":
                            projected.append(update)
                            continue
                    receipt = EngineerReceipt.issue(
                        batch_id=str(batch["batch_id"]), child_id=child_id,
                        envelope=envelope, status=status, grade=grade,
                    )
                    update["status"] = status
                    update["generation"] = envelope.generation
                    if grade is not None:
                        update["grade"] = grade.to_dict()
                    update["receipt_hash"] = receipt.receipt_hash
                    update["receipt_authority"] = receipt.authority
                except Exception:
                    pass
                projected.append(update)
            durable_outcome = None
            if any(
                    classification in _SAFE_ERROR_ROUTES
                    for classification, _ in failure_entries):
                selected = sorted(
                    failure_entries,
                    key=lambda item: (
                        -_goal_failure_priority(item[0]), item[0], item[1]),
                )[0]
                durable_outcome = {
                    "classification": selected[0],
                    "error_code": selected[1],
                    "classifications": sorted({
                        classification
                        for classification, _ in failure_entries
                    }),
                    "parent_projection": "pending",
                }
            if not projected and durable_outcome is None:
                continue
            try:
                self.store.reconcile_engineer_batch(
                    self.session_id,
                    str(batch["batch_id"]),
                    projected,
                    expected_status=str(batch.get("status") or ""),
                    evidence_allowlist=evidence_allowlists,
                    rubric_hashes=rubric_hashes,
                    expected_generations=expected_generations,
                    outcome=durable_outcome,
                )
            except Exception:
                continue

    @staticmethod
    def _goal_error(message: str, code: str = "invalid_goal") -> dict[str, Any]:
        return {"ok": False, "error": message, "error_code": code}

    def _goal_svip_guard(self) -> tuple[str, str] | None:
        """Return a safe Goal configuration error, without changing session state."""
        active = getattr(self.providers, "active", None)
        active_id = str(getattr(active, "id", "default") or "default")
        if (self._explicit_provider
                or self._explicit_adapter
                or self._explicit_model_or_base_url
                or active_id != "default"
                or self._provider_source == "svip"):
            return None
        if self._provider_source == "none":
            return (
                "Goal requires SVIP_BASE_URL, SVIP_MODEL_NAME, and SVIP_API_KEY.",
                "svip_configuration_required",
            )
        if self._provider_source == "partial":
            return (
                "Goal requires complete SVIP_BASE_URL, SVIP_MODEL_NAME, and SVIP_API_KEY configuration.",
                "svip_configuration_incomplete",
            )
        return None

    def _publish_goal_svip_blocked(self) -> tuple[str, str] | None:
        """Publish a safe capability-gap event for a blocked Goal start."""
        blocked = self._goal_svip_guard()
        if blocked is None:
            return None
        error, error_code = blocked
        self.hub.publish(
            "goal_start_blocked",
            classification="CAPABILITY_GAP",
            error_code=error_code,
            reason=error,
            phase="capability",
            next_action="resolve_capability_gap",
            route_action="resolve_capability_gap",
            session_id=self.session_id,
        )
        return blocked

    @staticmethod
    def _goal_usage_projection(execution: Any,
                               last_run: Any) -> dict[str, Any] | None:
        """Project bounded run usage without transcript or tool payloads."""
        if not isinstance(last_run, Mapping):
            return None
        if not any(last_run.get(key) is not None for key in (
                "seconds", "input_tokens", "output_tokens",
                "accounted_model_tokens", "max_model_tokens", "usage_complete")):
            return None

        def token(value: Any) -> int | None:
            return value if type(value) is int and value >= 0 else None

        def seconds(value: Any) -> float | None:
            if type(value) not in (int, float):
                return None
            try:
                number = float(value)
            except (OverflowError, TypeError, ValueError):
                return None
            if not math.isfinite(number) or number < 0:
                return None
            return number

        input_tokens = token(last_run.get("input_tokens"))
        output_tokens = token(last_run.get("output_tokens"))
        accounted = token(last_run.get("accounted_model_tokens"))
        total_tokens = accounted
        if total_tokens is None and input_tokens is not None and output_tokens is not None:
            total_tokens = input_tokens + output_tokens
        run_seconds = seconds(last_run.get("seconds"))

        budget = execution.get("budget") if isinstance(execution, Mapping) else None
        raw_budget_max = budget.get("max_tokens") if isinstance(budget, Mapping) else None
        if raw_budget_max is None:
            max_tokens = token(last_run.get("max_model_tokens"))
        else:
            max_tokens = token(raw_budget_max)
        remaining_tokens = (
            max(0, max_tokens - total_tokens)
            if max_tokens is not None and total_tokens is not None else None
        )
        raw_complete = last_run.get("usage_complete")
        if type(raw_complete) is bool:
            usage_complete = (
                raw_complete and input_tokens is not None and output_tokens is not None
            )
        elif "usage_complete" not in last_run:
            usage_complete = input_tokens is not None and output_tokens is not None
        else:
            usage_complete = False
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "seconds": run_seconds,
            "max_tokens": max_tokens,
            "remaining_tokens": remaining_tokens,
            "usage_complete": usage_complete,
        }

    def _goal_execution_snapshot(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Build a secret-free execution projection for a Goal snapshot."""
        raw_budget = payload.get("budget")
        if raw_budget is None:
            raw_budget = {}
        if not isinstance(raw_budget, Mapping):
            raise ValueError("budget must be an object")
        budget: dict[str, int | float] = {}
        for key in ("max_tokens", "max_attempts"):
            value = raw_budget.get(key)
            if value is None:
                continue
            if type(value) is not int or value < 0:
                raise ValueError(f"budget.{key} must be a non-negative integer")
            budget[key] = value
        deadline = raw_budget.get("deadline")
        if deadline is not None:
            if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
                raise ValueError("budget.deadline must be a finite number")
            if not math.isfinite(float(deadline)):
                raise ValueError("budget.deadline must be a finite number")
            budget["deadline"] = float(deadline)
        profile = self.prompt_profile
        raw_profile = payload.get("prompt_profile")
        if raw_profile is not None:
            try:
                profile = PromptProfile.from_dict(raw_profile)
            except Exception as exc:
                raise ValueError(f"invalid prompt_profile: {exc}") from exc
        engineer_profile = None
        if self.goal_contract_bundle is not None:
            engineer_profile = self.goal_contract_bundle.engineer_envelope.prompt_profile
        return {
            "provider_source": self._provider_source,
            "model": str(getattr(self.adapter, "model", "") or ""),
            "prompt_profile": (profile.to_dict() if profile is not None else None),
            "engineer_prompt_profile": (
                engineer_profile.to_dict() if engineer_profile is not None else None
            ),
            "engineer_model": (
                engineer_profile.model_id if engineer_profile is not None else None
            ),
            "profile_status": "configured" if profile is not None else "missing",
            "budget": budget,
            "budget_revision": 0,
            "budget_revision_hash": "",
            "budget_history": [],
            "budget_enforced": False,
            "usage": None,
        }

    def _goal_budget_revision_task_block(
            self, goal: Mapping[str, Any]) -> str | None:
        """Return a fail-closed reason when the task ledger cannot resume."""
        if self.store is None:
            return "task ledger unavailable"
        task_id = str(goal.get("task_id") or "").strip()
        try:
            task = self.store.get_task(task_id) if task_id else None
            if task is None and not task_id:
                task = self.store.task_by_request(
                    self.session_id,
                    f"web-goal-request:{self.session_id}:{goal.get('goal_id')}",
                )
        except Exception as exc:
            return f"task ledger lookup failed: {type(exc).__name__}"
        if not isinstance(task, Mapping):
            return "task ledger task is missing"
        task_status = str(task.get("status") or "").strip()
        if task_status != "failed":
            return "task ledger refuses another generation"
        if str(goal.get("status") or "") not in {"budget_exceeded", "budget_exhausted"}:
            return "Goal is not budget exhausted"
        return None

    def _goal_revise_budget(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Atomically revise a finished Goal budget and start one resume beat."""
        allowed = {"action", "budget", "message", "owner"}
        if set(payload) - allowed:
            return self._goal_error(
                "revise_budget accepts only action, budget, message, and owner",
                "invalid_budget_revision_request",
            )
        if "budget" not in payload or not isinstance(payload.get("budget"), Mapping):
            return self._goal_error(
                "budget must be an object", "invalid_budget_revision_request")
        raw_budget = payload["budget"]
        unknown = set(raw_budget) - {"max_tokens", "max_attempts"}
        if unknown:
            return self._goal_error(
                "budget contains unsupported fields",
                "invalid_budget_revision_request",
            )
        if not raw_budget:
            return self._goal_error(
                "budget must include max_tokens or max_attempts",
                "invalid_budget_revision_request",
            )
        requested: dict[str, int] = {}
        for key in ("max_tokens", "max_attempts"):
            if key not in raw_budget:
                continue
            value = raw_budget[key]
            if type(value) is not int or value < 0:
                return self._goal_error(
                    f"budget.{key} must be a non-negative integer",
                    "invalid_budget_revision_request",
                )
            requested[key] = value
        if not requested:
            return self._goal_error(
                "budget must include max_tokens or max_attempts",
                "invalid_budget_revision_request",
            )
        if payload.get("message") is not None and not isinstance(
                payload.get("message"), str):
            return self._goal_error(
                "message must be text", "invalid_budget_revision_request")
        if payload.get("owner") is not None and not isinstance(
                payload.get("owner"), str):
            return self._goal_error(
                "owner must be text", "invalid_budget_revision_request")
        message = str(payload.get("message") or "").strip()
        owner = str(payload.get("owner") or "model").strip() or "model"

        with self.lock:
            if self.busy:
                return self._goal_error("a run is active", "busy")
            if not isinstance(self._goal, dict):
                return self._goal_error("no active Goal", "no_goal")
            status = str(self._goal.get("status") or "")
            if status not in {"budget_exceeded", "budget_exhausted"}:
                return self._goal_error(
                    "revise_budget requires a budget-exceeded Goal",
                    "budget_revision_not_allowed",
                )
            execution = self._goal.get("execution")
            if not isinstance(execution, Mapping):
                return self._goal_error(
                    "Goal execution budget is unavailable",
                    "invalid_budget_revision_request",
                )
            old_budget = execution.get("budget")
            if not isinstance(old_budget, Mapping):
                return self._goal_error(
                    "Goal execution budget is unavailable",
                    "invalid_budget_revision_request",
                )
            for key, value in requested.items():
                current = old_budget.get(key)
                if (type(current) is not int or current < 0
                        or value <= current):
                    return self._goal_error(
                        f"budget.{key} must be greater than the current budget",
                        "budget_revision_growth_required",
                    )
            task_block = self._goal_budget_revision_task_block(self._goal)
            if task_block is not None:
                return self._goal_result(
                    False,
                    error=task_block,
                    error_code="budget_revision_start_refused",
                )
            old_goal = deepcopy(self._goal)
            old_revision = execution.get("budget_revision", 0)
            if type(old_revision) is not int or old_revision < 0:
                return self._goal_error(
                    "budget_revision must be a non-negative integer",
                    "invalid_budget_revision_request",
                )
            old_hash = execution.get("budget_revision_hash", "")
            if not isinstance(old_hash, str):
                return self._goal_error(
                    "budget_revision_hash must be text",
                    "invalid_budget_revision_request",
                )
            raw_history = execution.get("budget_history", [])
            if not isinstance(raw_history, list):
                return self._goal_error(
                    "budget_history must be an array",
                    "invalid_budget_revision_request",
                )
            new_revision = old_revision + 1
            new_budget = deepcopy(dict(old_budget))
            new_budget.update(requested)
            try:
                canonical = json.dumps(
                    {"budget": new_budget, "revision": new_revision},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                )
            except (TypeError, ValueError):
                return self._goal_error(
                    "budget cannot be serialized",
                    "invalid_budget_revision_request",
                )
            revision_hash = hashlib.sha256(
                canonical.encode("utf-8")).hexdigest()
            history_entry = {
                "budget": deepcopy(dict(old_budget)),
                "run_id": str(self._goal.get("run_id") or ""),
                "status": status,
                "budget_revision_hash": old_hash,
            }
            history = (deepcopy(raw_history) + [history_entry])[
                -GOAL_BUDGET_HISTORY_LIMIT:]
            revised_execution = deepcopy(dict(execution))
            revised_execution.update(
                budget=new_budget,
                budget_revision=new_revision,
                budget_revision_hash=revision_hash,
                budget_history=history,
            )
            prompt = message or str(self._goal.get("objective") or "").strip()
            if not prompt:
                return self._goal_error(
                    "message or objective is required", "missing_fields")
            self._goal["execution"] = revised_execution
            self._goal["generation"] = int(self._goal.get("generation") or 0) + 1
            self._goal["owner"] = owner
            self._goal.update(
                status="resuming", phase="budget", next_action="continue",
                can_resume=False, reason="",
            )
            try:
                persisted = self._persist_goal_locked()
            except Exception:
                persisted = False
            if not persisted:
                self._goal = old_goal
                return self._goal_result(
                    False,
                    error="budget revision could not be persisted",
                    error_code="budget_revision_persistence_failed",
                )
            revision = new_revision

        try:
            accepted, error = self._start_durable_goal(
                prompt, resume=True, allow_finished=True)
        except SkillSelectionError as exc:
            accepted = False
            error = str(exc)
        except Exception as exc:
            accepted = False
            error = f"{type(exc).__name__}: {exc}"
        if not accepted:
            with self.lock:
                self._goal = old_goal
                # Restore the projection as well; a rejected resume must not
                # leave the revised budget visible to a later caller.
                try:
                    self._persist_goal_locked()
                except Exception:
                    pass
            return self._goal_result(
                False,
                error=str(error or "run could not start")[:200],
                error_code="budget_revision_start_refused",
            )
        with self.lock:
            if isinstance(self._goal, dict):
                self._goal.update(
                    status="running", phase="budget", next_action="model_run",
                    can_resume=False, reason="",
                )
                try:
                    self._persist_goal_locked()
                except Exception:
                    pass
        return self._goal_result(
            True, resumed=True, revised=True, prompt=prompt,
            budget_revision=revision,
        )

    @staticmethod
    def _goal_plan_list(payload: Mapping[str, Any], field: str) -> tuple[str, ...]:
        value = payload.get(field)
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{field} must be an array")
        items = tuple(item.strip() for item in value
                      if isinstance(item, str) and item.strip())
        if len(items) != len(value) or tuple(sorted(set(items))) != items:
            raise ValueError(f"{field} must contain unique sorted strings")
        return items

    @staticmethod
    def _goal_plan_budget(
            payload: Mapping[str, Any],
            prior_projection: Mapping[str, Any] | None = None,
    ) -> tuple[
            dict[str, int] | None, RequestAttemptBudget | None, int | None]:
        """Parse a bounded advisor budget and carry Goal usage forward.

        A replan is another advisor request in the same Goal.  When a prior
        proposal has a budget projection, its limits and consumed counters are
        the starting point for the next generation.  A caller cannot replace
        those limits during replan, which prevents resetting the Goal quota by
        submitting the same request with a fresh budget object.
        """
        raw_advisor_budget = payload.get("advisor_budget")
        advisor_budget: dict[str, int] | None = None
        prior_limits: dict[str, int] = {}
        prior_attempts = 0
        prior_tokens = 0
        if prior_projection is not None:
            if not isinstance(prior_projection, Mapping):
                raise _GoalAdvisorBudgetError(
                    "persisted advisor_budget is invalid")
            for key in ("max_tokens", "max_attempts"):
                value = prior_projection.get(key)
                if value is not None:
                    if type(value) is not int or value < 0:
                        raise _GoalAdvisorBudgetError(
                            f"persisted advisor_budget.{key} is invalid")
                    prior_limits[key] = value
            if not prior_limits:
                raise _GoalAdvisorBudgetError(
                    "persisted advisor_budget has no limit")
            for key in ("attempts_used", "tokens_used"):
                value = prior_projection.get(key)
                if type(value) is not int or value < 0:
                    raise _GoalAdvisorBudgetError(
                        f"persisted advisor_budget.{key} is invalid")
                if key == "attempts_used":
                    prior_attempts = value
                else:
                    prior_tokens = value
            for key, value in prior_limits.items():
                if ((key == "max_attempts" and prior_attempts > value)
                        or (key == "max_tokens" and prior_tokens > value)):
                    raise _GoalAdvisorBudgetError(
                        "persisted advisor_budget is already exhausted")
        if raw_advisor_budget is not None:
            if not isinstance(raw_advisor_budget, Mapping):
                raise ValueError("advisor_budget must be an object")
            unknown_budget_fields = set(raw_advisor_budget) - {
                "max_tokens", "max_attempts"}
            if unknown_budget_fields:
                raise ValueError("advisor_budget contains unsupported fields")
            advisor_budget = {}
            for key in ("max_tokens", "max_attempts"):
                value = raw_advisor_budget.get(key)
                if value is None:
                    continue
                if type(value) is not int or value < 0:
                    raise ValueError(
                        f"advisor_budget.{key} must be a non-negative integer")
                advisor_budget[key] = value
            if not advisor_budget:
                raise ValueError(
                    "advisor_budget must include max_tokens or max_attempts")
            if prior_limits:
                if set(advisor_budget) != set(prior_limits):
                    raise _GoalAdvisorBudgetError(
                        "advisor_budget limits cannot change during a Goal")
                if advisor_budget != prior_limits:
                    raise _GoalAdvisorBudgetError(
                        "advisor_budget limits cannot change during a Goal")
        elif prior_limits:
            advisor_budget = dict(prior_limits)
        request_budget = (
            RequestAttemptBudget(
                **advisor_budget,
                initial_attempts=prior_attempts,
                initial_tokens_used=prior_tokens,
            )
            if advisor_budget is not None else None)
        requested_max_output_tokens = (
            payload.get("max_output_tokens")
            if type(payload.get("max_output_tokens")) is int
            else None
        )
        if (advisor_budget is not None
                and "max_tokens" in advisor_budget
                and requested_max_output_tokens is None):
            raise _GoalAdvisorBudgetError(
                "advisor_budget.max_tokens requires max_output_tokens")
        return advisor_budget, request_budget, requested_max_output_tokens

    @staticmethod
    def _goal_advisor_budget_projection(
            advisor_budget: Mapping[str, Any] | None,
            request_budget: RequestAttemptBudget | None,
    ) -> dict[str, Any] | None:
        """Return the safe budget projection without adapter-side counters."""
        if advisor_budget is None or request_budget is None:
            return None
        return {
            **advisor_budget,
            "attempts_used": request_budget.attempts_used,
            "tokens_used": request_budget.tokens_used,
            "enforced": True,
        }

    @staticmethod
    def _goal_required_verifier_refs(
            bundles: tuple[GoalContractBundle, ...]) -> tuple[str, ...]:
        return _goal_required_verifier_refs(bundles)

    def _goal_capability_bundles(
            self, bundle: GoalContractBundle | None = None,
    ) -> tuple[GoalContractBundle, ...]:
        bundle_set = _bound_multi_bundle_set(self)
        if bundle_set is not None:
            return bundle_set.bundles
        current = (bundle if isinstance(bundle, GoalContractBundle)
                   else getattr(self, "goal_contract_bundle", None))
        return ((current,) if isinstance(current, GoalContractBundle)
                else ())

    def _goal_verifier_capability_error(
            self, bundles: tuple[GoalContractBundle, ...], *,
            mode: str,
            selected_bundle: GoalContractBundle | None = None) -> dict[str, Any] | None:
        """Reject verifier-backed evidence when the host cannot produce it."""
        if mode not in {"goal", "batch", "either"}:
            raise ValueError("unsupported verifier capability mode")
        required = self._goal_required_verifier_refs(bundles)
        if not required:
            return None
        selected = selected_bundle
        if selected is None and len(bundles) == 1:
            selected = bundles[0]
        goal_ready = False
        if mode in {"goal", "either"}:
            resolved, _descriptor = self._goal_verifier_binding_for_bundle(
                selected)
            goal_ready = callable(resolved)
        batch_ready = False
        if mode in {"batch", "either"}:
            batch_bundle = selected
            if batch_bundle is None:
                current_goal = getattr(self, "goal_contract_bundle", None)
                if isinstance(current_goal, GoalContractBundle):
                    batch_bundle = current_goal
            batch_verifier, _batch_descriptor = (
                self._engineer_batch_verifier_binding_for_bundle(
                    batch_bundle))
            batch_ready = callable(batch_verifier)
        if ((mode == "goal" and goal_ready)
                or (mode == "batch" and batch_ready)
                or (mode == "either" and (goal_ready or batch_ready))):
            return None
        capability, code = {
            "goal": ("goal_verifier", "goal_verifier_required"),
            "batch": (
                "engineer_batch_verifier", "engineer_batch_verifier_required"),
            "either": (
                "goal_verifier or engineer_batch_verifier", "verifier_required"),
        }[mode]
        return self._goal_error(
            f"{capability} is required for "
            f"{len(required)} verifier evidence reference(s)",
            code,
        )

    def _goal_allows_verifier_evidence(self) -> bool:
        """Report whether the current Goal has a callable verifier provider."""
        bundles = self._goal_capability_bundles()
        candidates = bundles if bundles else (None,)
        for bundle in candidates:
            goal_verifier, _ = self._goal_verifier_binding_for_bundle(bundle)
            batch_verifier, _ = self._engineer_batch_verifier_binding_for_bundle(
                bundle)
            if callable(goal_verifier) or callable(batch_verifier):
                return True
        # A registered descriptor or factory is the host's deferred callable
        # path for a bundle that has not been materialized yet.
        for descriptor_name, registry_name, factory_name in (
                ("_goal_verifier_explicit_descriptor",
                 "goal_verifier_registry", "goal_verifier_factories"),
                ("_engineer_batch_verifier_explicit_descriptor",
                 "engineer_batch_verifier_registry", None)):
            descriptor = getattr(self, descriptor_name, None)
            registry = getattr(self, registry_name, None)
            resolve = getattr(registry, "resolve", None)
            if (descriptor is not None and callable(resolve)):
                try:
                    if callable(resolve(descriptor)):
                        return True
                except Exception:
                    pass
            if (factory_name is not None
                    and callable(getattr(
                        getattr(self, factory_name, None), "build", None))):
                return True
        return False

    def _goal_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Propose an advisor plan without starting an engineer runtime."""
        if self._proposal_persistence_broken:
            return self._goal_error("proposal persistence is unavailable",
                                    "proposal_unavailable")
        if self._goal_proposal is not None:
            return self._goal_error(
                "an existing proposal must be approved or resolved first",
                "proposal_state_invalid")
        objective = str(payload.get("objective") or "").strip()
        acceptance = str(payload.get("acceptance") or "").strip()
        parent_hash = str(payload.get("parent_intent_hash") or "").strip()
        report_schema = str(payload.get("report_schema") or "").strip()
        if not objective or not acceptance or not report_schema:
            return self._goal_error(
                "objective, acceptance and report_schema are required",
                "missing_fields")
        profile = self.prompt_profile
        raw_profile = payload.get("prompt_profile")
        if raw_profile is not None:
            try:
                profile = PromptProfile.from_dict(raw_profile)
            except Exception as exc:
                return self._goal_error(f"invalid prompt_profile: {exc}",
                                        "invalid_prompt_profile")
        if profile is None:
            return self._goal_error("advisor prompt_profile is required",
                                    "prompt_profile_required")
        engineer_profile = self.engineer_prompt_profile
        raw_engineer_profile = payload.get("engineer_prompt_profile")
        if raw_engineer_profile is not None:
            try:
                engineer_profile = PromptProfile.from_dict(raw_engineer_profile)
            except Exception as exc:
                return self._goal_error(
                    f"invalid engineer_prompt_profile: {exc}",
                    "invalid_engineer_prompt_profile")
        if engineer_profile is None:
            return self._goal_error(
                "engineer prompt_profile is required",
                "engineer_prompt_profile_required")
        if "goal_engineer" not in engineer_profile.task_types:
            return self._goal_error(
                "engineer prompt_profile task_types must include goal_engineer",
                "invalid_engineer_prompt_profile")
        try:
            tools = self._goal_plan_list(payload, "authorized_tools")
            paths = self._goal_plan_list(payload, "authorized_paths")
            prohibitions = self._goal_plan_list(payload, "prohibitions")
            generation = payload.get("generation", 1)
            if type(generation) is not int or generation < 1:
                raise ValueError("generation must be a positive integer")
            goal_id = str(payload.get("goal_id") or uuid4().hex).strip()
            if not goal_id or len(parent_hash) != 64:
                raise ValueError("goal_id and parent_intent_hash are invalid")
            service = AdvisorPlanService(
                self.adapter, profile,
                engineer_prompt_profile=engineer_profile,
                prompt_profile_resolver=self.prompt_profile_resolver,
            )
            allow_verifier_evidence = self._goal_allows_verifier_evidence()
            advisor_budget, request_budget, requested_max_output_tokens = (
                self._goal_plan_budget(payload))
            result = service.plan(
                goal_id=goal_id, parent_intent_hash=parent_hash,
                generation=generation, authorized_tools=tools,
                authorized_paths=paths, report_schema=report_schema,
                objective=objective, acceptance=acceptance,
                prohibitions=prohibitions,
                engineer_prompt_profile=engineer_profile,
                max_output_tokens=requested_max_output_tokens,
                allow_verifier_evidence=allow_verifier_evidence,
                request_budget=request_budget,
            )
        except _GoalAdvisorBudgetError as exc:
            return self._goal_error(str(exc), "invalid_advisor_budget")
        except (TypeError, ValueError) as exc:
            return self._goal_error(str(exc), "invalid_plan_request")
        plan_retry: dict[str, Any] | None = None
        planned_bundles: tuple[GoalContractBundle, ...] = ()
        low_output_retry = (
            requested_max_output_tokens is not None
            and requested_max_output_tokens > 0
            and requested_max_output_tokens < 2048
            and not result.accepted
            and (
                result.classification == "INCOMPLETE_REASONING"
                or (
                    result.classification == "FORMAT_ERROR"
                    and result.reason in {
                        "advisor_response_invalid_json",
                        "advisor_plan_schema_invalid",
                    }
                )
            )
        )
        budget_incomplete_retry = (
            requested_max_output_tokens is not None
            and requested_max_output_tokens > 0
            and not result.accepted
            and result.classification == "INCOMPLETE_REASONING"
            and request_budget is not None
            and request_budget.max_attempts is not None
            and request_budget.attempts_used < request_budget.max_attempts
        )
        if low_output_retry or budget_incomplete_retry:
            initial_input_tokens = result.input_tokens
            initial_output_tokens = result.output_tokens
            initial_duration_seconds = result.duration_seconds
            if budget_incomplete_retry and not low_output_retry:
                retry_max_output_tokens = requested_max_output_tokens
            else:
                retry_budget = 2048 - requested_max_output_tokens
                retry_max_output_tokens = min(
                    max(requested_max_output_tokens * 2,
                        requested_max_output_tokens + 1),
                    retry_budget,
                )
            plan_retry = {
                "attempted": True,
                "reason": result.classification,
                "initial_reason": result.reason,
                "initial_max_output_tokens": requested_max_output_tokens,
                "retry_max_output_tokens": retry_max_output_tokens,
            }
            result = service.plan(
                goal_id=goal_id, parent_intent_hash=parent_hash,
                generation=generation, authorized_tools=tools,
                authorized_paths=paths, report_schema=report_schema,
                objective=objective, acceptance=acceptance,
                prohibitions=prohibitions,
                engineer_prompt_profile=engineer_profile,
                max_output_tokens=retry_max_output_tokens,
                allow_verifier_evidence=allow_verifier_evidence,
                request_budget=request_budget,
            )
            retry_input_tokens = result.input_tokens
            retry_output_tokens = result.output_tokens
            # ``AdvisorPlanResult.duration_seconds`` is measured inside the
            # adapter call boundary.  Keep the two phases separate so the
            # retry cost is observable without changing retry semantics.
            retry_duration_seconds = result.duration_seconds
            duration_values = (
                initial_duration_seconds, retry_duration_seconds)
            duration_complete = all(
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and value >= 0
                for value in duration_values
            )
            usage_values = (
                initial_input_tokens, initial_output_tokens,
                retry_input_tokens, retry_output_tokens,
            )
            usage_complete = all(
                type(value) is int and value >= 0 for value in usage_values)
            plan_retry.update({
                "initial_input_tokens": initial_input_tokens,
                "initial_output_tokens": initial_output_tokens,
                "retry_input_tokens": retry_input_tokens,
                "retry_output_tokens": retry_output_tokens,
                "duration_complete": duration_complete,
                "initial_duration_seconds": (
                    initial_duration_seconds if duration_complete else None),
                "retry_duration_seconds": (
                    retry_duration_seconds if duration_complete else None),
                "cumulative_duration_seconds": (
                    round(sum(duration_values), 3)
                    if duration_complete else None),
                "usage_complete": usage_complete,
                "cumulative_input_tokens": (
                    initial_input_tokens + retry_input_tokens
                    if usage_complete else None),
                "cumulative_output_tokens": (
                    initial_output_tokens + retry_output_tokens
                    if usage_complete else None),
                "cumulative_total_tokens": (
                    sum(usage_values) if usage_complete else None),
            })
        if result.accepted:
            if self.store is None:
                return self._goal_error(
                    "durable journal is required for a plan proposal",
                    "proposal_unavailable")
            planned_bundles, error = self._goal_enrich_bundles(
                result, goal_id=goal_id, objective=objective,
                engineer_profile=engineer_profile,
            )
            if error is not None:
                return error
            selected = planned_bundles[0]
            capability_error = self._goal_verifier_capability_error(
                planned_bundles, mode="either",
                selected_bundle=selected)
            if capability_error is not None:
                return capability_error
            bundle_set = GoalContractBundleSet(planned_bundles)
            proposal = {
                "proposal_id": uuid4().hex,
                "session_id": self.session_id,
                "goal_id": goal_id,
                "generation": generation,
                "task_id": selected.engineer_envelope.task_id,
                "intent_hash": selected.intent_hash,
                "envelope_hash": selected.envelope_hash,
                "handoff_id": selected.handoff_id,
                "response_sha256": result.response_sha256,
                "status": "pending",
                "bundles": [bundle.to_dict() for bundle in planned_bundles],
                "bundle_set_hash": bundle_set.bundle_set_hash,
            }
            _bound_verifier, goal_descriptor = (
                self._goal_verifier_binding_for_bundle(selected))
            if goal_descriptor is not None:
                proposal["goal_verifier_descriptor"] = (
                    goal_descriptor.to_dict())
            budget_projection = self._goal_advisor_budget_projection(
                advisor_budget, request_budget)
            if budget_projection is not None:
                proposal["advisor_budget"] = budget_projection
            stored, error = self._goal_commit_pending_proposal(
                proposal, restore=None)
            if error is not None:
                return error
            self._goal_proposal = stored
        safe = result.to_dict()
        budget_projection = self._goal_advisor_budget_projection(
            advisor_budget, request_budget)
        if budget_projection is not None:
            safe["advisor_budget"] = budget_projection
        if plan_retry is not None:
            safe["retry"] = plan_retry
        if result.accepted and self._goal_proposal is not None:
            safe["bundles"] = [
                bundle.engineer_projection()
                for bundle in planned_bundles
            ]
        response = {
            "ok": bool(result.accepted),
            "status": "needs_review" if result.accepted else "blocked",
            "review_required": True,
            "execution_started": False,
            "plan": safe,
        }
        if result.accepted:
            response["proposal"] = self._proposal_metadata(self._goal_proposal)
        safe_route = (_SAFE_ERROR_ROUTES.get(result.classification)
                      if not result.accepted else None)
        if safe_route is not None:
            phase, route_action = safe_route
            response.update(
                phase=phase,
                next_action=route_action,
                route_action=route_action,
                reason=result.reason,
            )
        event_fields = {
            "status": response["status"],
            "review_required": True,
            "execution_started": False,
            "classification": result.classification,
            "model": result.model,
            "response_sha256": result.response_sha256,
            "handoff_modes": sorted({
                bundle.context_handoff.handoff_mode
                for bundle in planned_bundles
                if isinstance(bundle.context_handoff, ContextHandoff)
            }),
        }
        if budget_projection is not None:
            event_fields["advisor_budget"] = budget_projection
        if plan_retry is not None:
            event_fields["plan_retry"] = plan_retry
        if safe_route is not None:
            phase, route_action = safe_route
            event_fields.update(
                phase=phase,
                next_action=route_action,
                route_action=route_action,
                reason=result.reason,
            )
        event_publish_error = ""
        try:
            self.hub.publish(
                "goal_plan_proposed", **event_fields,
            )
        except Exception as exc:
            # 计划和proposal已经完成验证并落盘。事件只负责观测，不能撤销提案。
            event_publish_error = str(exc)[:200]
            response["event_publish_failed"] = True
            response["event_publish_error"] = event_publish_error
        return response

    def _goal_enrich_bundles(
            self, result: Any, *, goal_id: str, objective: str,
            engineer_profile: PromptProfile | None,
    ) -> tuple[tuple[GoalContractBundle, ...] | None,
               dict[str, Any] | None]:
        """Attach sparse advisor handoffs to accepted advisor bundles."""
        if not result.bundles:
            return None, self._goal_error(
                "advisor returned no engineer bundle", "invalid_plan_result")
        require_advisor_handoff = (
            isinstance(self.adapter, OpenAIChatAdapter)
            and isinstance(engineer_profile, PromptProfile)
        )
        planned_bundles: list[GoalContractBundle] = []
        for bundle in result.bundles:
            enriched = bundle
            bridge = WebGoalTaskAdapter(
                self, goal_id=goal_id, prompt=objective,
                contract_bundle=bundle,
            )
            try:
                handoff = bridge.build_advisor_handoff(
                    response_sha256=result.response_sha256,
                    input_tokens=result.input_tokens,
                    context_window_tokens=self.context_window,
                )
            except Exception:
                handoff = None
            if require_advisor_handoff and not isinstance(
                    handoff, ContextHandoff):
                return None, self._goal_error(
                    "advisor engineer handoff unavailable",
                    "handoff_unavailable")
            if isinstance(handoff, ContextHandoff):
                try:
                    enriched = GoalContractBundle(
                        bundle.intent_slice, bundle.engineer_envelope, handoff)
                except Exception:
                    if require_advisor_handoff:
                        return None, self._goal_error(
                            "advisor engineer handoff unavailable",
                            "handoff_unavailable")
                    enriched = bundle
                if (require_advisor_handoff
                        and not isinstance(enriched.context_handoff,
                                           ContextHandoff)):
                    return None, self._goal_error(
                        "advisor engineer handoff unavailable",
                        "handoff_unavailable")
            planned_bundles.append(enriched)
        for bundle in planned_bundles:
            self._materialize_goal_verifier_factory(bundle)
        return tuple(planned_bundles), None

    def _goal_commit_pending_proposal(
            self, proposal: dict[str, Any],
            restore: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Persist one pending proposal and verify its bundle round-trip."""
        with self.lock:
            self._goal_proposal = proposal
            persisted = self._persist_goal_locked()
        stored = self._load_goal_proposal() if persisted else None
        error: dict[str, Any] | None = None
        if (stored is None
                or stored.get("proposal_id") != proposal.get("proposal_id")
                or stored.get("status") != "pending"):
            error = self._goal_error(
                "proposal persistence could not be verified",
                "proposal_unavailable")
        else:
            try:
                self._proposal_bundle(stored, str(stored["task_id"]))
                self._proposal_bundle_set(stored)
            except (KeyError, TypeError, ValueError):
                error = self._goal_error(
                    "proposal bundle persistence could not be verified",
                    "proposal_unavailable")
        if error is None:
            return stored, None
        restored_ok = False
        if restore is not None:
            with self.lock:
                self._goal_proposal = restore
                restored_ok = self._persist_goal_locked()
        if restore is None or not restored_ok:
            with self.lock:
                self._goal_proposal = None
                self._proposal_persistence_broken = True
        return None, error

    @staticmethod
    def _proposal_is_replan(record: Any) -> bool:
        if not isinstance(record, Mapping):
            return False
        if record.get("status") != "approved":
            return False
        generation = record.get("generation")
        return (
            type(generation) is int and generation > 1
        ) or bool(set(record) & _REPLAN_PARENT_FIELDS)

    def _approved_replan_record(
            self,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self.lock:
            record = self._goal_proposal
        if isinstance(record, Mapping) and self._proposal_is_replan(record):
            return dict(record), None
        if record is not None:
            return None, None
        try:
            payload = json.loads(self._goal_path().read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return None, None
        raw = payload.get("proposal") if isinstance(payload, Mapping) else None
        if not isinstance(raw, Mapping) or not self._proposal_is_replan(raw):
            return None, None
        return None, self._goal_error(
            "approved replan proposal is unavailable", "proposal_unavailable")

    def _goal_replan_parent_binding(
            self, goal: Mapping[str, Any], previous: GoalContractBundle,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Capture the authoritative parent task/snapshot before replanning."""
        if self.store is None:
            return None, self._goal_error(
                "durable journal is required for a replan proposal",
                "proposal_unavailable")
        parent_task_id = previous.engineer_envelope.task_id
        bound_task_id = str(goal.get("task_id") or "").strip()
        if bound_task_id and bound_task_id != parent_task_id:
            return None, self._goal_error(
                "Goal task binding does not match the bound contract",
                "goal_binding_mismatch")
        goal_id = previous.intent_slice.parent_goal_id
        try:
            task = self.store.get_task(parent_task_id)
        except (RuntimeStoreError, TypeError, ValueError):
            task = None
        if task is None:
            return None, self._goal_error(
                "parent Goal task is unavailable", "replan_parent_task_unavailable")
        if (task.get("session_id") != self.session_id
                or task.get("task_id") != parent_task_id):
            return None, self._goal_error(
                "parent Goal task identity mismatch",
                "replan_parent_task_mismatch")
        expected_request = WebGoalTaskAdapter.request_id_for(
            self.session_id, goal_id,
            previous.intent_slice.generation, parent_task_id)
        if task.get("request_id") != expected_request:
            return None, self._goal_error(
                "parent Goal task request identity mismatch",
                "replan_parent_task_mismatch")
        task_generation = task.get("generation")
        if type(task_generation) is not int or task_generation < 1:
            return None, self._goal_error(
                "parent Goal task generation is invalid",
                "replan_parent_task_mismatch")
        projected_generation = goal.get("task_generation")
        if (type(projected_generation) is int
                and projected_generation != task_generation):
            return None, self._goal_error(
                "parent Goal task generation does not match the projection",
                "replan_parent_task_mismatch")
        try:
            snapshot = self.store.get_goal_snapshot(parent_task_id)
        except (RuntimeStoreError, TypeError, ValueError):
            snapshot = None
        if snapshot is None:
            return None, self._goal_error(
                "parent Goal snapshot is unavailable",
                "replan_parent_snapshot_unavailable")
        if (snapshot.get("task_id") != parent_task_id
                or snapshot.get("generation") != task_generation):
            return None, self._goal_error(
                "parent Goal snapshot is not bound to the active task",
                "replan_parent_snapshot_mismatch")
        try:
            parent_state = GoalState.from_dict(snapshot["state"])
        except (KeyError, TypeError, ValueError):
            return None, self._goal_error(
                "parent Goal snapshot is invalid",
                "replan_parent_snapshot_mismatch")
        if (parent_state.goal_id != goal_id
                or parent_state.intent_hash != previous.intent_hash
                or parent_state.envelope_hash != previous.envelope_hash
                or parent_state.handoff_id != previous.handoff_id
                or parent_state.task_id != parent_task_id
                or parent_state.task_generation != task_generation):
            return None, self._goal_error(
                "parent Goal snapshot contract binding mismatch",
                "replan_parent_snapshot_mismatch")
        if (parent_state.pending_task_start is not None
                or parent_state.pending_task_commit is not None):
            return None, self._goal_error(
                "parent Goal snapshot has an unfinished commit",
                "replan_parent_state_pending")
        return {
            "parent_bundle": previous,
            "parent_state": parent_state,
            "parent_task": task,
            "fields": {
                "parent_bundle": previous.to_dict(),
                "parent_task_id": parent_task_id,
                "parent_task_generation": task_generation,
                "parent_snapshot_revision": int(snapshot["revision"]),
                "parent_snapshot_sha256": str(snapshot["state_sha256"]),
            },
        }, None

    def _validate_replan_adoption(
            self, record: Mapping[str, Any], goal: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if self.store is None:
            return None, self._goal_error(
                "durable journal is required for replan adoption",
                "proposal_unavailable")
        if record.get("status") != "approved":
            return None, self._goal_error(
                "approved replan proposal is required", "proposal_required")
        if not _REPLAN_PARENT_FIELDS.issubset(record):
            return None, self._goal_error(
                "approved replan proposal lacks a parent binding",
                "replan_parent_binding_missing")
        goal_id = str(goal.get("goal_id") or "")
        if not goal_id or record.get("goal_id") != goal_id:
            return None, self._goal_error(
                "replan proposal Goal identity mismatch",
                "replan_goal_mismatch")
        try:
            parent_bundle = GoalContractBundle.from_dict(record["parent_bundle"])
            bundle_set = self._proposal_bundle_set(record)
            selected = self._proposal_bundle(record, str(record["task_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            return None, self._goal_error(
                f"replan proposal bundle is invalid: {exc}",
                "proposal_bundle_invalid")
        capability_error = self._goal_verifier_capability_error(
            tuple(bundle_set.bundles), mode="goal",
            selected_bundle=selected)
        if capability_error is not None:
            return None, capability_error
        if (selected.engineer_envelope.task_id != record.get("task_id")
                or selected.intent_hash != record.get("intent_hash")
                or selected.envelope_hash != record.get("envelope_hash")
                or selected.handoff_id != record.get("handoff_id")):
            return None, self._goal_error(
                "replan proposal bundle binding mismatch",
                "proposal_binding_mismatch")
        parent_generation = parent_bundle.intent_slice.generation
        if (parent_bundle.intent_slice.parent_goal_id != goal_id
                or record.get("generation") != parent_generation + 1):
            return None, self._goal_error(
                "replan proposal generation or Goal lineage mismatch",
                "replan_lineage_mismatch")
        parent_task_id = str(record["parent_task_id"])
        parent_task_generation = record["parent_task_generation"]
        if parent_bundle.engineer_envelope.task_id != parent_task_id:
            return None, self._goal_error(
                "replan parent task does not match the parent bundle",
                "replan_parent_task_mismatch")
        try:
            parent_task = self.store.get_task(parent_task_id)
        except (RuntimeStoreError, TypeError, ValueError):
            parent_task = None
        if parent_task is None:
            return None, self._goal_error(
                "replan parent task is unavailable",
                "replan_parent_task_unavailable")
        expected_parent_request = WebGoalTaskAdapter.request_id_for(
            self.session_id, goal_id, parent_generation, parent_task_id)
        if (parent_task.get("session_id") != self.session_id
                or parent_task.get("task_id") != parent_task_id
                or parent_task.get("request_id") != expected_parent_request
                or parent_task.get("generation") != parent_task_generation):
            return None, self._goal_error(
                "replan parent task identity or generation changed",
                "replan_parent_task_mismatch")
        try:
            parent_snapshot = self.store.get_goal_snapshot(parent_task_id)
        except (RuntimeStoreError, TypeError, ValueError):
            parent_snapshot = None
        if parent_snapshot is None:
            return None, self._goal_error(
                "replan parent snapshot is unavailable",
                "replan_parent_snapshot_unavailable")
        if (parent_snapshot.get("task_id") != parent_task_id
                or parent_snapshot.get("generation") != parent_task_generation
                or parent_snapshot.get("revision")
                != record.get("parent_snapshot_revision")
                or parent_snapshot.get("state_sha256")
                != record.get("parent_snapshot_sha256")):
            return None, self._goal_error(
                "replan parent snapshot hash or revision changed",
                "replan_parent_snapshot_mismatch")
        try:
            parent_state = GoalState.from_dict(parent_snapshot["state"])
        except (KeyError, TypeError, ValueError):
            return None, self._goal_error(
                "replan parent snapshot is invalid",
                "replan_parent_snapshot_mismatch")
        if (parent_state.goal_id != goal_id
                or parent_state.intent_hash != parent_bundle.intent_hash
                or parent_state.envelope_hash != parent_bundle.envelope_hash
                or parent_state.handoff_id != parent_bundle.handoff_id
                or parent_state.task_id != parent_task_id
                or parent_state.task_generation != parent_task_generation):
            return None, self._goal_error(
                "replan parent snapshot does not bind the parent contract",
                "replan_parent_snapshot_mismatch")
        if (parent_state.pending_task_start is not None
                or parent_state.pending_task_commit is not None):
            return None, self._goal_error(
                "replan parent snapshot has an unfinished commit",
                "replan_parent_state_pending")
        parent_tools = set(parent_bundle.engineer_envelope.tool_allowlist)
        parent_paths = set(parent_bundle.engineer_envelope.path_allowlist)
        parent_prohibitions = set(parent_bundle.intent_slice.prohibitions)
        active_bridge = WebGoalTaskAdapter(
            self, goal_id=goal_id, prompt="",
            contract_bundle=selected)
        active_provider = active_bridge._active_provider_id()
        for bundle in bundle_set.bundles:
            intent = bundle.intent_slice
            envelope = bundle.engineer_envelope
            if (intent.parent_goal_id != goal_id
                    or intent.generation != parent_generation + 1
                    or intent.parent_intent_hash != parent_bundle.intent_hash):
                return None, self._goal_error(
                    "replan bundle does not extend the parent intent",
                    "replan_lineage_mismatch")
            if envelope.task_id == parent_task_id:
                return None, self._goal_error(
                    "replan must allocate a new task identity",
                    "replan_task_identity_reused")
            if not set(envelope.tool_allowlist).issubset(parent_tools):
                return None, self._goal_error(
                    "replan tool permissions exceed the parent scope",
                    "replan_tool_scope_expanded")
            if not set(envelope.path_allowlist).issubset(parent_paths):
                return None, self._goal_error(
                    "replan path permissions exceed the parent scope",
                    "replan_path_scope_expanded")
            if not parent_prohibitions.issubset(
                    set(intent.prohibitions)):
                return None, self._goal_error(
                    "replan removes parent prohibitions",
                    "replan_prohibitions_reduced")
            profile = envelope.prompt_profile
            if not isinstance(profile, PromptProfile):
                return None, self._goal_error(
                    "replan engineer prompt profile is missing",
                    "replan_engineer_profile_missing")
            handoff = bundle.context_handoff
            if handoff is not None:
                if handoff.target_model_id != profile.model_id:
                    return None, self._goal_error(
                        "replan engineer profile does not match handoff target model",
                        "replan_engineer_profile_mismatch")
                if (handoff.target_provider and active_provider
                        and handoff.target_provider != active_provider):
                    return None, self._goal_error(
                        "replan handoff provider does not match active provider",
                        "replan_provider_mismatch")
        execution = goal.get("execution")
        if isinstance(execution, Mapping):
            persisted_provider = str(execution.get("provider_source") or "").strip()
            current_provider = str(getattr(self, "_provider_source", "") or "").strip()
            if (persisted_provider and current_provider
                    and persisted_provider != current_provider):
                return None, self._goal_error(
                    "replan provider does not match persisted Goal execution",
                    "replan_provider_mismatch")
        return {
            "record": dict(record),
            "parent_bundle": parent_bundle,
            "parent_state": parent_state,
            "parent_task": parent_task,
            "bundle_set": bundle_set,
            "selected": selected,
        }, None

    @staticmethod
    def _replan_migration_marker(record: Mapping[str, Any]) -> str:
        return (
            f"replan_adopted:{record['proposal_id']}:"
            f"from:{str(record['parent_snapshot_sha256'])[:16]}:"
            f"{record['parent_task_generation']}:"
            f"{record['parent_snapshot_revision']}"
        )

    def _replan_adopted_state(
            self, context: Mapping[str, Any],
    ) -> tuple[GoalState | None, dict[str, Any] | None]:
        record = context["record"]
        parent_state = context["parent_state"]
        selected = context["selected"]
        marker = self._replan_migration_marker(record)
        evidence = list(parent_state.evidence_refs)
        if marker not in evidence:
            if len(evidence) >= _MAX_EVIDENCE_REFS:
                return None, self._goal_error(
                    "replan adoption would exceed the evidence reference limit",
                    "replan_evidence_limit")
            evidence.append(marker)
        handoff = selected.context_handoff
        try:
            state = GoalState(
                status="running",
                goal_id=selected.intent_slice.parent_goal_id,
                objective=selected.intent_slice.objective,
                acceptance=selected.intent_slice.acceptance,
                phase="context_handoff" if handoff is not None else "",
                next_action="takeover" if handoff is not None else "continue",
                beat_count=parent_state.beat_count,
                progress_revision=parent_state.progress_revision,
                stagnation_count=0,
                failure_count=0,
                evidence_refs=tuple(evidence),
                checkpoint_ref=parent_state.checkpoint_ref,
                last_verified_at=None,
                reason="",
                failure_classification="",
                revision=parent_state.revision + 1,
                intent_hash=selected.intent_hash,
                envelope_hash=selected.envelope_hash,
                handoff_id=selected.handoff_id,
                context_handoff=handoff,
                handoff_confirmed=False,
                task_id=str(record["task_id"]),
                task_generation=1,
                last_grade=None,
                pending_task_start=None,
                pending_task_commit=None,
            )
        except (TypeError, ValueError) as exc:
            return None, self._goal_error(
                f"next generation Goal snapshot is invalid: {exc}",
                "replan_snapshot_invalid")
        return state, None

    def _write_goal_state_projection(self, state: GoalState) -> bool:
        path = self.journal_dir / "goal-state.json"
        expected = state.to_dict()
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            current = None
        if current == expected:
            return True
        try:
            atomic_json(path, expected)
        except (OSError, TypeError, ValueError):
            return False
        return True

    def _replan_snapshot_matches(
            self, state: GoalState, task: Mapping[str, Any],
            selected: GoalContractBundle, marker: str,
    ) -> bool:
        generation = state.task_generation
        task_generation = task.get("generation")
        return bool(
            state.goal_id == selected.intent_slice.parent_goal_id
            and state.intent_hash == selected.intent_hash
            and state.envelope_hash == selected.envelope_hash
            and state.handoff_id == selected.handoff_id
            and state.task_id == task.get("task_id")
            and type(generation) is int and generation >= 1
            and type(task_generation) is int and task_generation >= generation
            and marker in state.evidence_refs
        )

    def _prepare_approved_replan_resume(
            self, record: Mapping[str, Any], goal: Mapping[str, Any],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        persisted = self._load_goal_proposal()
        if persisted is None:
            return None, self._goal_error(
                "approved replan proposal is unavailable",
                "proposal_unavailable")
        for field in (
                "proposal_id", "status", "goal_id", "generation",
                "task_id", "intent_hash", "envelope_hash", "handoff_id"):
            if persisted.get(field) != record.get(field):
                return None, self._goal_error(
                    "replan proposal changed before adoption",
                    "replan_state_changed")
        context, error = self._validate_replan_adoption(persisted, goal)
        if error is not None:
            return None, error
        assert context is not None
        initial_state, error = self._replan_adopted_state(context)
        if error is not None or initial_state is None:
            return None, error or self._goal_error(
                "next generation Goal snapshot is unavailable",
                "replan_snapshot_invalid")
        selected = context["selected"]
        parent_task = context["parent_task"]
        new_task_id = str(persisted["task_id"])
        try:
            request_id = WebGoalTaskAdapter.request_id_for(
                self.session_id, persisted["goal_id"],
                persisted["generation"], new_task_id)
        except ValueError as exc:
            return None, self._goal_error(
                f"replan task request identity is invalid: {exc}",
                "replan_task_mismatch")
        budget = dict(parent_task.get("budget") or {})
        deadline = parent_task.get("deadline")
        task = None
        try:
            task = self.store.get_task(new_task_id)
        except (RuntimeStoreError, TypeError, ValueError):
            task = None
        task_created_here = False
        if task is None:
            try:
                task = self.store.create_task_with_goal_snapshot(
                    self.session_id, new_task_id, request_id, budget,
                    initial_state.to_dict(),
                    deadline=deadline, status="queued",
                    checkpoint_ref=initial_state.checkpoint_ref,
                )
                task_created_here = True
            except (RuntimeStoreError, TypeError, ValueError) as exc:
                try:
                    task = self.store.get_task(new_task_id)
                except (RuntimeStoreError, TypeError, ValueError):
                    task = None
                if task is None:
                    return None, self._goal_error(
                        f"next generation task could not be created: {exc}",
                        "replan_task_create_failed")
        if not task_created_here:
            if (task.get("session_id") != self.session_id
                    or task.get("request_id") != request_id
                    or task.get("task_id") != new_task_id):
                return None, self._goal_error(
                    "replan task identity is already bound to another request",
                    "replan_task_mismatch")
            if (dict(task.get("budget") or {}) != budget
                    or task.get("deadline") != deadline):
                return None, self._goal_error(
                    "replan task budget or deadline differs from the parent",
                    "replan_task_mismatch")
        try:
            snapshot = self.store.get_goal_snapshot(new_task_id)
        except (RuntimeStoreError, TypeError, ValueError):
            snapshot = None
        if snapshot is None:
            if task.get("generation") != 1:
                return None, self._goal_error(
                    "replan task has no recoverable initial snapshot",
                    "replan_snapshot_unavailable")
            try:
                self.store.create_task_with_goal_snapshot(
                    self.session_id, new_task_id, request_id, budget,
                    initial_state.to_dict(),
                    deadline=deadline, status=str(task.get("status") or "queued"),
                    checkpoint_ref=initial_state.checkpoint_ref,
                )
                snapshot = self.store.get_goal_snapshot(new_task_id)
            except (RuntimeStoreError, TypeError, ValueError):
                snapshot = None
        if snapshot is None:
            return None, self._goal_error(
                "replan task snapshot is unavailable",
                "replan_snapshot_unavailable")
        try:
            snapshot_state = GoalState.from_dict(snapshot["state"])
        except (KeyError, TypeError, ValueError):
            return None, self._goal_error(
                "replan task snapshot is invalid",
                "replan_snapshot_invalid")
        marker = self._replan_migration_marker(persisted)
        if not self._replan_snapshot_matches(
                snapshot_state, task, selected, marker):
            return None, self._goal_error(
                "replan task snapshot is not bound to the approved contract",
                "replan_snapshot_mismatch")
        if not self._write_goal_state_projection(snapshot_state):
            return None, self._goal_error(
                "replan projection could not be persisted",
                "replan_projection_unavailable")
        list_runs = getattr(self.store, "list_task_runs", None)
        try:
            task_runs = list_runs(new_task_id) if callable(list_runs) else []
        except Exception:
            task_runs = []
        fresh = bool(
            task.get("generation") == 1
            and task.get("status") in {"queued", "running"}
            and not task_runs
        )
        with self.lock:
            if (self.busy or self._goal is None
                    or self._goal.get("goal_id") != goal.get("goal_id")
                    or not isinstance(self._goal_proposal, Mapping)
                    or self._goal_proposal.get("proposal_id")
                    != persisted.get("proposal_id")):
                return None, self._goal_error(
                    "Goal state changed during replan adoption",
                    "replan_state_changed")
            self.goal_contract_bundle = selected
            self.goal_contract_bundle_set = context["bundle_set"]
            self._goal_proposal = persisted
            execution = self._goal.get("execution")
            execution = dict(execution) if isinstance(execution, Mapping) else {}
            profile = selected.engineer_envelope.prompt_profile
            assert isinstance(profile, PromptProfile)
            execution["engineer_prompt_profile"] = profile.to_dict()
            execution["engineer_model"] = profile.model_id
            current_provider = str(
                getattr(self, "_provider_source", "") or "").strip()
            if current_provider:
                execution["provider_source"] = current_provider
            last_run_id = str(task_runs[-1].get("run_id") or "") if task_runs else ""
            _bound_verifier, adopted_goal_descriptor = (
                self._goal_verifier_binding_for_bundle(selected))
            if (callable(_bound_verifier)
                    and adopted_goal_descriptor is not None):
                self.goal_verifier = _bound_verifier
                self.goal_verifier_descriptor = adopted_goal_descriptor
            self._goal.update({
                "goal_id": snapshot_state.goal_id,
                "objective": snapshot_state.objective,
                "acceptance": snapshot_state.acceptance,
                "status": snapshot_state.status,
                "phase": snapshot_state.phase,
                "next_action": snapshot_state.next_action,
                "beat_count": snapshot_state.beat_count,
                "checkpoint_ref": snapshot_state.checkpoint_ref,
                "evidence_refs": list(snapshot_state.evidence_refs),
                "reason": snapshot_state.reason,
                "failure_classification": snapshot_state.failure_classification,
                "can_resume": snapshot_state.status not in _GOAL_TERMINAL_STATUSES,
                "execution": execution,
                "task_id": task["task_id"],
                "task_status": str(task.get("status") or ""),
                "task_generation": task["generation"],
                "contract_bound": True,
                "intent_hash": snapshot_state.intent_hash,
                "envelope_hash": snapshot_state.envelope_hash,
                "handoff_id": snapshot_state.handoff_id,
                "last_grade": self._safe_goal_grade(
                    None if snapshot_state.last_grade is None
                    else snapshot_state.last_grade.to_dict()),
                "goal_verifier_descriptor": (
                    adopted_goal_descriptor.to_dict()
                    if adopted_goal_descriptor is not None else None),
                "run_id": last_run_id,
            })
        return {
            "fresh": fresh,
            "record": persisted,
            "selected": selected,
            "parent_task": parent_task,
            "task": task,
            "state": snapshot_state,
        }, None

    def _goal_replan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Propose a next-generation plan from server-owned failure state."""
        with self.lock:
            if self._goal_replan_active:
                return self._goal_error(
                    "a Goal replan is already in progress",
                    "replan_in_progress")
            self._goal_replan_active = True
        try:
            return self._goal_replan_impl(payload)
        finally:
            with self.lock:
                self._goal_replan_active = False

    def _goal_handoff_replan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Propose the next IntentSlice after a confirmed context handoff."""
        with self.lock:
            goal = self._goal if isinstance(self._goal, dict) else None
            bundle = self.goal_contract_bundle
            proposal = self._goal_proposal
            busy = bool(self.busy)
        if busy:
            return self._goal_error("a run is active", "busy")
        if goal is None or not isinstance(bundle, GoalContractBundle):
            return self._goal_error("a bound Goal contract is required",
                                    "goal_contract_required")
        if (str(goal.get("status") or "") != "paused"
                or str(goal.get("phase") or "") != "context_handoff"
                or not bool(goal.get("handoff_confirmed"))):
            return self._goal_error(
                "handoff replan requires a confirmed paused context handoff",
                "handoff_replan_not_available")
        if isinstance(proposal, Mapping) and proposal.get("status") == "pending":
            return self._goal_error(
                "an existing proposal must be approved or resolved first",
                "proposal_state_invalid")
        # Reuse the normal proposal pipeline. The internal marker is not a
        # model failure and is never written to Goal.failure_classification.
        internal = dict(payload)
        internal["action"] = "handoff_replan"
        return self._goal_replan_impl(internal, handoff_advance=True)

    def _goal_replan_impl(self, payload: dict[str, Any], *,
                          handoff_advance: bool = False) -> dict[str, Any]:
        """Implement one reserved failure or handoff-advance proposal."""
        if self._proposal_persistence_broken:
            return self._goal_error("proposal persistence is unavailable",
                                    "proposal_unavailable")
        if self.store is None:
            return self._goal_error(
                "durable journal is required for a replan proposal",
                "proposal_unavailable")
        allowed = {
            "action", "prompt_profile", "engineer_prompt_profile",
            "advisor_budget", "max_output_tokens",
        }
        if set(payload) - allowed:
            return self._goal_error(
                "replan request contains unsupported fields",
                "invalid_replan_request")
        with self.lock:
            busy = bool(self.busy)
            goal_ref = self._goal if isinstance(self._goal, dict) else None
            proposal_ref = self._goal_proposal
            previous = self.goal_contract_bundle
            goal = dict(goal_ref) if goal_ref is not None else None
        if busy:
            return self._goal_error("a run is active", "busy")
        if goal is None:
            return self._goal_error("an active Goal is required", "no_goal")
        if (isinstance(proposal_ref, Mapping)
                and proposal_ref.get("status") == "pending"):
            return self._goal_error(
                "an existing proposal must be approved or resolved first",
                "proposal_state_invalid")
        if (not isinstance(previous, GoalContractBundle)
                or not goal.get("contract_bound")):
            return self._goal_error("a bound Goal contract is required",
                                    "goal_contract_required")
        previous_intent = previous.intent_slice
        if str(goal.get("goal_id") or "") != previous_intent.parent_goal_id:
            return self._goal_error("Goal and contract do not match",
                                    "goal_binding_mismatch")
        if isinstance(proposal_ref, Mapping):
            if (proposal_ref.get("status") != "approved"
                    or proposal_ref.get("goal_id") != goal.get("goal_id")
                    or proposal_ref.get("intent_hash") != previous.intent_hash
                    or proposal_ref.get("envelope_hash") != previous.envelope_hash
                    or proposal_ref.get("handoff_id") != previous.handoff_id):
                return self._goal_error(
                    "proposal state is inconsistent with the bound contract",
                    "proposal_state_invalid")
        failure_classification = _safe_goal_failure_classification(
            goal.get("failure_classification"))
        if handoff_advance:
            failure_classification = "CONTEXT_HANDOFF"
        elif not failure_classification:
            return self._goal_error(
                "Goal failure_classification is required for replanning",
                "replan_not_available")
        if failure_classification == PROVIDER_CAPACITY:
            phase, route_action = _SAFE_ERROR_ROUTES[PROVIDER_CAPACITY]
            response = self.goal_snapshot()
            response.update({
                "ok": False,
                "status": "blocked",
                "review_required": True,
                "execution_started": False,
                "plan": {
                    "accepted": False,
                    "classification": PROVIDER_CAPACITY,
                    "reason": "provider capacity must be awaited",
                    "bundles": [],
                },
                "replan": {
                    "failure_classification": PROVIDER_CAPACITY,
                    "blocked": True,
                },
                "phase": phase,
                "next_action": route_action,
                "route_action": route_action,
                "reason": "provider capacity must be awaited",
            })
            return response
        profile = self.prompt_profile
        raw_profile = payload.get("prompt_profile")
        if raw_profile is not None:
            try:
                profile = PromptProfile.from_dict(raw_profile)
            except Exception as exc:
                return self._goal_error(f"invalid prompt_profile: {exc}",
                                        "invalid_prompt_profile")
        if profile is None:
            return self._goal_error("advisor prompt_profile is required",
                                    "prompt_profile_required")
        engineer_profile = self.engineer_prompt_profile
        raw_engineer_profile = payload.get("engineer_prompt_profile")
        if raw_engineer_profile is not None:
            try:
                engineer_profile = PromptProfile.from_dict(raw_engineer_profile)
            except Exception as exc:
                return self._goal_error(
                    f"invalid engineer_prompt_profile: {exc}",
                    "invalid_engineer_prompt_profile")
        if engineer_profile is None:
            engineer_profile = previous.engineer_envelope.prompt_profile
        if (engineer_profile is not None
                and "goal_engineer" not in engineer_profile.task_types):
            return self._goal_error(
                "engineer prompt_profile task_types must include goal_engineer",
                "invalid_engineer_prompt_profile")
        prior_advisor_budget = None
        if isinstance(proposal_ref, Mapping):
            prior_advisor_budget = proposal_ref.get("advisor_budget")
        try:
            advisor_budget, request_budget, requested_max_output_tokens = (
                self._goal_plan_budget(payload, prior_advisor_budget))
        except _GoalAdvisorBudgetError as exc:
            return self._goal_error(str(exc), "invalid_advisor_budget")
        except (TypeError, ValueError) as exc:
            return self._goal_error(str(exc), "invalid_replan_request")
        failure_evidence_set = {
            item.strip()
            for item in (goal.get("evidence_refs") or ())
            if isinstance(item, str) and item.strip() and len(item.strip()) <= 512
        }
        if handoff_advance and previous.context_handoff is not None:
            failure_evidence_set.add(
                f"handoff_advance:{previous.context_handoff.context_digest_sha256}")
        else:
            failure_evidence_set.add(
                f"failure_classification:{failure_classification}")
            if failure_classification == ENGINEER_BATCH_RECOVERY_REQUIRED:
                failure_evidence_set.add("engineer_batch_recovery_required")
        failure_evidence = tuple(sorted(failure_evidence_set))
        parent_binding, error = self._goal_replan_parent_binding(
            goal, previous)
        if error is not None:
            return error
        assert parent_binding is not None
        service = AdvisorPlanService(
            self.adapter, profile,
            engineer_prompt_profile=engineer_profile,
            prompt_profile_resolver=self.prompt_profile_resolver,
        )
        allow_verifier_evidence = self._goal_allows_verifier_evidence()
        with self.lock:
            if (self.busy or self._goal is not goal_ref
                    or self._goal != goal
                    or self._goal_proposal is not proposal_ref):
                return self._goal_error(
                    "Goal state changed during replanning",
                    "replan_state_changed")
        result = service.replan(
            previous, failure_evidence,
            failure_classification=failure_classification,
            objective=previous_intent.objective,
            acceptance=previous_intent.acceptance,
            prohibitions=previous_intent.prohibitions,
            engineer_prompt_profile=engineer_profile,
            max_output_tokens=requested_max_output_tokens,
            allow_verifier_evidence=allow_verifier_evidence,
            request_budget=request_budget,
        )
        planned_bundles: tuple[GoalContractBundle, ...] = ()
        replan_meta = {
            "failure_classification": failure_classification,
            "parent_intent_hash": previous.intent_hash,
            "parent_generation": previous_intent.generation,
            "generation": previous_intent.generation + 1,
        }
        if result.accepted:
            planned_bundles, error = self._goal_enrich_bundles(
                result, goal_id=previous_intent.parent_goal_id,
                objective=previous_intent.objective,
                engineer_profile=engineer_profile,
            )
            if error is not None:
                return error
            if handoff_advance:
                prior_handoff = previous.context_handoff
                if prior_handoff is None:
                    return self._goal_error(
                        "confirmed context handoff is unavailable",
                        "handoff_replan_not_available")
                for candidate in planned_bundles:
                    intent = candidate.intent_slice
                    handoff = candidate.context_handoff
                    if (intent.generation != previous_intent.generation + 1
                            or intent.parent_goal_id != previous_intent.parent_goal_id
                            or intent.objective != previous_intent.objective
                            or intent.acceptance != previous_intent.acceptance
                            or (not intent.authorization_scope
                                or not set(intent.authorization_scope).issubset(
                                    previous_intent.authorization_scope))
                            or intent.prohibitions != previous_intent.prohibitions
                            or intent.intent_hash == previous.intent_hash
                            or candidate.envelope_hash == previous.envelope_hash
                            or handoff is None
                            or handoff.context_digest_sha256
                            == prior_handoff.context_digest_sha256):
                        return self._goal_error(
                            "handoff replan must produce a new bounded context",
                            "handoff_replan_same_digest")
            selected = planned_bundles[0]
            capability_error = self._goal_verifier_capability_error(
                planned_bundles, mode="goal",
                selected_bundle=selected)
            if capability_error is not None:
                return capability_error
            bundle_set = GoalContractBundleSet(planned_bundles)
            proposal = {
                "proposal_id": uuid4().hex,
                "session_id": self.session_id,
                "goal_id": previous_intent.parent_goal_id,
                "generation": previous_intent.generation + 1,
                "task_id": selected.engineer_envelope.task_id,
                "intent_hash": selected.intent_hash,
                "envelope_hash": selected.envelope_hash,
                "handoff_id": selected.handoff_id,
                "response_sha256": result.response_sha256,
                "status": "pending",
                "bundles": [bundle.to_dict() for bundle in planned_bundles],
                "bundle_set_hash": bundle_set.bundle_set_hash,
            }
            _bound_verifier, goal_descriptor = (
                self._goal_verifier_binding_for_bundle(selected))
            if goal_descriptor is not None:
                proposal["goal_verifier_descriptor"] = (
                    goal_descriptor.to_dict())
            proposal.update(parent_binding["fields"])
            budget_projection = self._goal_advisor_budget_projection(
                advisor_budget, request_budget)
            if budget_projection is not None:
                proposal["advisor_budget"] = budget_projection
            with self.lock:
                if (self.busy or self._goal is not goal_ref
                        or self._goal != goal
                        or self._goal_proposal is not proposal_ref):
                    return self._goal_error(
                        "Goal state changed during replanning",
                        "replan_state_changed")
                self._goal_proposal = proposal
                persisted = self._persist_goal_locked()
            stored = self._load_goal_proposal() if persisted else None
            if (stored is None
                    or stored.get("proposal_id") != proposal["proposal_id"]
                    or stored.get("status") != "pending"):
                with self.lock:
                    self._goal_proposal = proposal_ref
                    restored_ok = self._persist_goal_locked()
                if not restored_ok:
                    with self.lock:
                        self._goal_proposal = None
                        self._proposal_persistence_broken = True
                return self._goal_error(
                    "replan proposal persistence could not be verified",
                    "proposal_unavailable")
            try:
                self._proposal_bundle(stored, str(stored["task_id"]))
                self._proposal_bundle_set(stored)
            except (KeyError, TypeError, ValueError):
                with self.lock:
                    self._goal_proposal = proposal_ref
                    restored_ok = self._persist_goal_locked()
                if not restored_ok:
                    with self.lock:
                        self._goal_proposal = None
                        self._proposal_persistence_broken = True
                return self._goal_error(
                    "replan proposal bundle persistence could not be verified",
                    "proposal_unavailable")
            with self.lock:
                self._goal_proposal = stored
        safe = result.to_dict()
        budget_projection = self._goal_advisor_budget_projection(
            advisor_budget, request_budget)
        if budget_projection is not None:
            safe["advisor_budget"] = budget_projection
        if result.accepted and self._goal_proposal is not None:
            safe["bundles"] = [
                bundle.engineer_projection() for bundle in planned_bundles
            ]
        response = {
            "ok": bool(result.accepted),
            "status": "needs_review" if result.accepted else "blocked",
            "review_required": True,
            "execution_started": False,
            "plan": safe,
            "replan": replan_meta,
        }
        if result.accepted:
            response["proposal"] = self._proposal_metadata(self._goal_proposal)
        safe_route = (_SAFE_ERROR_ROUTES.get(result.classification)
                      if not result.accepted else None)
        if safe_route is not None:
            phase, route_action = safe_route
            response.update(
                phase=phase,
                next_action=route_action,
                route_action=route_action,
                reason=result.reason,
            )
        event_fields = {
            "status": response["status"],
            "review_required": True,
            "execution_started": False,
            "classification": result.classification,
            "model": result.model,
            "response_sha256": result.response_sha256,
            "handoff_modes": sorted({
                bundle.context_handoff.handoff_mode
                for bundle in planned_bundles
                if isinstance(bundle.context_handoff, ContextHandoff)
            }),
            "replan": replan_meta,
        }
        if budget_projection is not None:
            event_fields["advisor_budget"] = budget_projection
        if safe_route is not None:
            phase, route_action = safe_route
            event_fields.update(
                phase=phase,
                next_action=route_action,
                route_action=route_action,
                reason=result.reason,
            )
        event_publish_error = ""
        try:
            self.hub.publish("goal_plan_proposed", **event_fields)
        except Exception as exc:
            event_publish_error = str(exc)[:200]
            response["event_publish_failed"] = True
            response["event_publish_error"] = event_publish_error
        return response

    def _goal_approve_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Bind one server-persisted proposal without starting execution."""
        if self._proposal_persistence_broken:
            return self._goal_error("proposal persistence is unavailable",
                                    "proposal_unavailable")
        record = self._goal_proposal
        if record is None:
            return self._goal_error("proposal is missing or corrupt",
                                    "proposal_unavailable")
        fields = ("proposal_id", "goal_id", "task_id", "intent_hash",
                  "envelope_hash", "handoff_id", "response_sha256",
                  "bundle_set_hash")
        for field in fields:
            if str(payload.get(field) or "") != str(record.get(field) or ""):
                return self._goal_error("proposal binding mismatch",
                                        "proposal_binding_mismatch")
        generation = payload.get("generation")
        if type(generation) is not int or generation != record.get("generation"):
            return self._goal_error("proposal generation mismatch",
                                    "proposal_binding_mismatch")
        if record.get("status") != "pending":
            return self._goal_error("proposal is not pending",
                                    "proposal_state_invalid")
        try:
            bundle = self._proposal_bundle(record, str(payload["task_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            return self._goal_error(str(exc), "proposal_bundle_invalid")
        if (bundle.intent_hash != record["intent_hash"]
                or bundle.envelope_hash != record["envelope_hash"]
                or bundle.handoff_id != record["handoff_id"]):
            return self._goal_error("proposal bundle hash mismatch",
                                    "proposal_binding_mismatch")
        try:
            bundle_set = self._proposal_bundle_set(record)
        except (KeyError, TypeError, ValueError) as exc:
            return self._goal_error(str(exc), "proposal_bundle_invalid")
        capability_mode = (
            "goal"
            if bool(set(record) & _REPLAN_PARENT_FIELDS)
            else "either"
        )
        capability_error = self._goal_verifier_capability_error(
            tuple(bundle_set.bundles), mode=capability_mode,
            selected_bundle=bundle)
        if capability_error is not None:
            return capability_error
        previous_record = self._goal_proposal
        previous_bundle = self.goal_contract_bundle
        previous_bundle_set = self.goal_contract_bundle_set
        approved_record = dict(record)
        approved_record["status"] = "approved"
        with self.lock:
            self._goal_proposal = approved_record
            persisted = self._persist_goal_locked()
        stored = self._load_goal_proposal() if persisted else None
        if (stored is None
                or stored.get("proposal_id") != approved_record["proposal_id"]
                or stored.get("status") != "approved"):
            with self.lock:
                self._goal_proposal = previous_record
                self.goal_contract_bundle = previous_bundle
                self.goal_contract_bundle_set = previous_bundle_set
                restored_ok = self._persist_goal_locked()
            restored = self._load_goal_proposal() if restored_ok else None
            if (not restored_ok or restored is None
                    or restored.get("status") != "pending"):
                self._proposal_persistence_broken = True
                self._goal_proposal = None
                self.goal_contract_bundle = None
                self.goal_contract_bundle_set = None
            return self._goal_error(
                "approved proposal persistence could not be verified",
                "proposal_unavailable")
        try:
            restored_set = self._proposal_bundle_set(stored)
            restored = self._proposal_bundle(stored, str(stored["task_id"]))
        except (KeyError, TypeError, ValueError):
            with self.lock:
                self._goal_proposal = previous_record
                self.goal_contract_bundle = previous_bundle
                self.goal_contract_bundle_set = previous_bundle_set
                restored_ok = self._persist_goal_locked()
            restored = self._load_goal_proposal() if restored_ok else None
            if not restored_ok or restored is None or restored.get("status") != "pending":
                self._proposal_persistence_broken = True
                self._goal_proposal = None
                self.goal_contract_bundle = None
                self.goal_contract_bundle_set = None
            return self._goal_error(
                "approved proposal bundle could not be verified",
                "proposal_unavailable")
        with self.lock:
            self._goal_proposal = stored
            self.goal_contract_bundle = restored
            self.goal_contract_bundle_set = restored_set
        record = stored
        event_publish_error = ""
        try:
            self.hub.publish(
                "goal_plan_approved", proposal=self._proposal_metadata(record),
                execution_started=False,
            )
        except Exception as exc:
            # 审批已经持久化成功。事件只负责观测，不能把成功审批改报成失败。
            event_publish_error = str(exc)[:200]
        return self._goal_result(
            True, approval_status="approved", review_required=False,
            execution_started=False, proposal=self._proposal_metadata(record),
            plan={"bundles": [bundle.engineer_projection()]},
            event_publish_failed=bool(event_publish_error),
            event_publish_error=event_publish_error,
        )

    def _goal_start(self, payload: dict[str, Any]) -> dict[str, Any]:
        objective = str(payload.get("objective") or "").strip()
        acceptance = str(payload.get("acceptance") or "").strip()
        if (
                self._goal_proposal is not None
                and self._goal_proposal.get("status") == "approved"
                and isinstance(self.goal_contract_bundle, GoalContractBundle)
        ):
            intent = self.goal_contract_bundle.intent_slice
            if not objective:
                objective = intent.objective
            if not acceptance:
                acceptance = intent.acceptance
        if not objective or not acceptance:
            return self._goal_error("objective and acceptance are required", "missing_fields")
        if self._proposal_persistence_broken:
            return self._goal_error("proposal persistence is unavailable",
                                    "proposal_unavailable")
        if self._proposal_is_replan(self._goal_proposal):
            return self._goal_error(
                "approved replan must be adopted with an explicit resume",
                "replan_resume_required")
        if self._goal_proposal is not None:
            proposal_id = str(payload.get("proposal_id") or "")
            if (self._goal_proposal.get("status") != "approved"
                    or proposal_id != self._goal_proposal.get("proposal_id")
                    or self.goal_contract_bundle is None):
                return self._goal_error(
                    "an approved proposal_id and complete bundle are required",
                    "proposal_required")
        prompt = str(payload.get("prompt") or "").strip() or objective
        owner = str(payload.get("owner") or "user").strip() or "user"
        proposal_goal_id = ""
        if (self._goal_proposal is not None
                and self._goal_proposal.get("status") == "approved"):
            proposal_goal_id = str(self._goal_proposal.get("goal_id") or "").strip()
        goal_id = str(payload.get("goal_id") or "").strip() or proposal_goal_id
        try:
            execution = self._goal_execution_snapshot(payload)
        except ValueError as exc:
            return self._goal_error(str(exc), "invalid_execution")
        if isinstance(self.goal_contract_bundle, GoalContractBundle):
            capability_error = self._goal_verifier_capability_error(
                self._goal_capability_bundles(), mode="either",
                selected_bundle=self.goal_contract_bundle)
            if capability_error is not None:
                return capability_error
        _bound_verifier, goal_descriptor = (
            self._goal_verifier_binding_for_bundle(self.goal_contract_bundle)
            if isinstance(self.goal_contract_bundle, GoalContractBundle)
            else (None, None))
        with self.lock:
            if self.busy:
                return self._goal_error("a run is active", "busy")
            if self._goal and str(self._goal.get("status") or "") in GOAL_ACTIVE_STATUSES:
                return self._goal_error("a Goal is already active", "busy")
            svip_guard = self._publish_goal_svip_blocked()
            if svip_guard is not None:
                error, error_code = svip_guard
                return self._goal_error(error, error_code)
            if callable(_bound_verifier) and goal_descriptor is not None:
                self.goal_verifier = _bound_verifier
                self.goal_verifier_descriptor = goal_descriptor
            self._goal = {
                "goal_id": goal_id or uuid4().hex,
                "objective": objective,
                "acceptance": acceptance,
                "status": "starting",
                "phase": "start",
                "next_action": "model_run",
                "beat_count": 0,
                "generation": 1,
                "checkpoint_ref": "",
                "evidence_refs": [],
                "owner": owner,
                "run_id": "",
                "reason": "",
                "failure_classification": "",
                "can_resume": False,
                "execution": execution,
                "task_id": "",
                "task_status": "",
                "task_generation": None,
                "contract_bound": self.goal_contract_bundle is not None,
                "intent_hash": (
                    self.goal_contract_bundle.intent_hash
                    if self.goal_contract_bundle is not None else ""),
                "envelope_hash": (
                    self.goal_contract_bundle.envelope_hash
                    if self.goal_contract_bundle is not None else ""),
                "handoff_id": (
                    self.goal_contract_bundle.handoff_id
                    if self.goal_contract_bundle is not None else ""),
                "last_grade": None,
                "verifier_descriptor": (
                    self.engineer_batch_verifier_descriptor.to_dict()
                    if self.engineer_batch_verifier_descriptor is not None else None),
                "goal_verifier_descriptor": (
                    goal_descriptor.to_dict()
                    if goal_descriptor is not None else None),
            }
        self._publish_goal_state()
        accepted, error = self._start_durable_goal(prompt)
        if not accepted:
            with self.lock:
                if self._goal is not None:
                    self._goal.update(status="blocked", phase="start",
                                      next_action="resume", reason="start refused",
                                      can_resume=True)
            self._publish_goal_state()
            return self._goal_result(False, error=error, error_code="start_refused")
        return self._goal_result(True, accepted=True, prompt=prompt)

    def _engineer_path_conflict(
            self,
            bundles: tuple[GoalContractBundle, ...],
            ) -> str | None:
        """Return a write-path overlap before parallel engineers are launched.

        Read-only engineers may share a path. Any overlap involving a tool with
        a side effect is rejected, including exact and parent/child paths.
        """
        def normalized(path: str) -> Path | None:
            try:
                return resolve_workspace_path(self.workspace, path)
            except Exception:
                return None

        def has_side_effect(envelope: EngineerTaskEnvelope) -> bool:
            for name in envelope.tool_allowlist:
                spec = WEB_TOOL_SPECS.get(name) or TOOL_SPECS.get(name)
                if spec is None or not getattr(spec, "read_only", False):
                    return True
            return False

        for index, left in enumerate(bundles):
            left_paths = tuple(normalized(path)
                               for path in left.engineer_envelope.path_allowlist)
            if any(path is None for path in left_paths):
                return "<unresolvable-path>"
            for right in bundles[index + 1:]:
                if (not has_side_effect(left.engineer_envelope)
                        and not has_side_effect(right.engineer_envelope)):
                    continue
                right_paths = tuple(normalized(path)
                                    for path in right.engineer_envelope.path_allowlist)
                if any(path is None for path in right_paths):
                    return "<unresolvable-path>"
                for left_path in left_paths:
                    for right_path in right_paths:
                        if left_path is None or right_path is None:
                            return "<unresolvable-path>"
                        try:
                            left_path.relative_to(right_path)
                            return str(left_path)
                        except ValueError:
                            pass
                        try:
                            right_path.relative_to(left_path)
                            return str(right_path)
                        except ValueError:
                            pass
        return None

    def _goal_start_engineer_batch(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Start the approved engineer Bundle set under the active parent run."""
        allowed = {
            "action", "proposal_id", "bundle_set_hash", "task_ids",
            "max_model_tokens", "max_turns", "max_request_attempts",
            "child_budgets",
        }
        if set(payload) - allowed:
            return self._goal_error("invalid batch request", "invalid_batch_request")
        proposal_id = payload.get("proposal_id")
        bundle_set_hash = payload.get("bundle_set_hash")
        task_ids = payload.get("task_ids")
        if (not isinstance(proposal_id, str) or not proposal_id.strip()
                or not isinstance(bundle_set_hash, str)
                or not bundle_set_hash.strip()):
            return self._goal_error("proposal binding is required",
                                    "proposal_required")
        if (not isinstance(task_ids, list) or not task_ids
                or any(not isinstance(task_id, str) or not task_id.strip()
                       for task_id in task_ids)):
            return self._goal_error("task_ids must be a non-empty list",
                                    "invalid_task_ids")
        normalized_task_ids = [task_id.strip() for task_id in task_ids]
        if len(set(normalized_task_ids)) != len(normalized_task_ids):
            return self._goal_error("task_ids must not repeat", "invalid_task_ids")
        limits: dict[str, int | None] = {}
        for field in ("max_model_tokens", "max_turns", "max_request_attempts"):
            value = payload.get(field)
            if value is not None:
                if type(value) is not int or value < 0:
                    return self._goal_error("batch limits must be non-negative integers",
                                            "invalid_batch_request")
                limits[field] = value
        effective_limits = {
            "max_turns": limits.get("max_turns") or 0,
            "max_request_attempts": limits.get("max_request_attempts"),
            "max_model_tokens": limits.get("max_model_tokens"),
        }
        child_budgets = payload.get("child_budgets")
        per_engineer_limits = None
        if child_budgets is not None:
            if not isinstance(child_budgets, Mapping):
                return self._goal_error("child_budgets must be an object",
                                        "invalid_batch_request")
            if set(child_budgets) != set(normalized_task_ids):
                return self._goal_error(
                    "child_budgets must match task_ids exactly",
                    "invalid_child_budgets")
            per_engineer_limits = {}
            for task_id in normalized_task_ids:
                raw_limits = child_budgets.get(task_id)
                if not isinstance(raw_limits, Mapping):
                    return self._goal_error(
                        "each child budget must be an object",
                        "invalid_child_budgets")
                unknown = set(raw_limits) - {
                    "max_model_tokens", "max_turns", "max_request_attempts"}
                if unknown:
                    return self._goal_error(
                        "child budget contains unsupported fields",
                        "invalid_child_budgets")
                normalized = dict(effective_limits)
                for field, value in raw_limits.items():
                    if type(value) is not int or value < 0:
                        return self._goal_error(
                            "child budget values must be non-negative integers",
                            "invalid_child_budgets")
                    normalized[field] = value
                per_engineer_limits[task_id] = normalized

        stored = self._load_goal_proposal()
        if stored is None:
            return self._goal_error("approved proposal is unavailable",
                                    "proposal_unavailable")
        if stored.get("status") != "approved":
            return self._goal_error("an approved proposal is required",
                                    "proposal_required")
        if (stored.get("proposal_id") != proposal_id.strip()
                or stored.get("bundle_set_hash") != bundle_set_hash.strip()):
            return self._goal_error("proposal binding mismatch",
                                    "proposal_binding_mismatch")
        try:
            bundle_set = self._proposal_bundle_set(stored)
        except (KeyError, TypeError, ValueError):
            return self._goal_error("proposal bundle is invalid",
                                    "proposal_bundle_invalid")
        if bundle_set.bundle_set_hash != bundle_set_hash.strip():
            return self._goal_error("proposal bundle is stale",
                                    "proposal_bundle_stale")
        current = self._goal_proposal
        current_set = self.goal_contract_bundle_set
        if (not isinstance(current, Mapping)
                or current.get("status") != "approved"
                or current.get("proposal_id") != stored.get("proposal_id")
                or current.get("bundle_set_hash") != stored.get("bundle_set_hash")
                or not isinstance(current_set, GoalContractBundleSet)
                or current_set.bundle_set_hash != bundle_set.bundle_set_hash):
            return self._goal_error("approved proposal is stale",
                                    "proposal_bundle_stale")
        with self.lock:
            goal = dict(self._goal) if isinstance(self._goal, dict) else None
            busy = bool(self.busy)
            active_run_id = str(self.active_run_id or "").strip()
        if goal is None:
            return self._goal_error("an active Goal is required", "no_goal")
        if not goal.get("contract_bound"):
            return self._goal_error("Goal contract binding is required",
                                    "goal_contract_required")
        if goal.get("goal_id") != stored.get("goal_id"):
            return self._goal_error("Goal and proposal do not match",
                                    "goal_binding_mismatch")
        if goal.get("generation") != stored.get("generation"):
            return self._goal_error("Goal generation does not match proposal",
                                    "goal_generation_mismatch")
        if goal.get("status") not in ENGINEER_BATCH_PARENT_GOAL_STATUSES:
            return self._goal_error("Goal is not active", "goal_not_active")
        by_task = {
            bundle.engineer_envelope.task_id: bundle
            for bundle in bundle_set.bundles
        }
        requested = set(normalized_task_ids)
        known = set(by_task)
        if not requested.issubset(known):
            return self._goal_error("task_ids do not match approved bundles",
                                    "invalid_task_ids")
        bundles = tuple(by_task[task_id] for task_id in normalized_task_ids)
        capability_error = self._goal_verifier_capability_error(
            bundles, mode="batch")
        if capability_error is not None:
            return capability_error
        envelopes = tuple(bundle.engineer_envelope for bundle in bundles)
        path_conflict = self._engineer_path_conflict(bundles)
        if path_conflict is not None:
            return self._goal_error(
                f"engineer path conflict: {path_conflict}",
                "invalid_engineer_path_conflict",
            )
        if (per_engineer_limits is None
                and any(envelope.budget_contract is not None
                        for envelope in envelopes)):
            return self._goal_error(
                "child_budgets are required by engineer envelope contracts",
                "invalid_child_budgets")
        if per_engineer_limits is not None:
            for envelope in envelopes:
                contract = envelope.budget_contract
                if contract is None:
                    continue
                limits_for_task = per_engineer_limits.get(envelope.task_id)
                expected_limits = {
                    "max_model_tokens": contract.max_model_tokens,
                    "max_request_attempts": contract.max_attempts,
                }
                if any(limits_for_task.get(name) != value
                       for name, value in expected_limits.items()):
                    return self._goal_error(
                        "child budget does not match engineer envelope",
                        "invalid_child_budgets")
        with self.lock:
            dispatcher = getattr(self.subagent_bridge, "dispatcher", None)
            if dispatcher is None:
                dispatcher = getattr(self.subagent_bridge, "_dispatcher", None)
            current_goal = (dict(self._goal)
                            if isinstance(self._goal, dict) else None)
            busy = bool(self.busy)
            active_run_id = str(self.active_run_id or "").strip()
            if current_goal is None:
                return self._goal_error("an active Goal is required", "no_goal")
            if current_goal.get("status") not in ENGINEER_BATCH_PARENT_GOAL_STATUSES:
                return self._goal_error("Goal is not active", "goal_not_active")
            if (busy and current_goal.get("status") == "starting"
                    and dispatcher is None):
                # _start_durable_goal marks the Goal busy before its worker has
                # entered WebGoalTaskAdapter.build_runtime. Queue only this
                # narrow startup window. Running Goals with a missing
                # dispatcher remain fail-closed as parent_run_required.
                queued = dict(payload)
                with self.lock:
                    if (self._pending_engineer_batch is not None
                            and self._pending_engineer_batch != queued):
                        return self._goal_error(
                            "another engineer batch is already queued",
                            "batch_already_queued")
                    self._pending_engineer_batch = queued
                try:
                    self.hub.publish(
                        "engineer_batch_queued",
                        proposal_id=proposal_id.strip(),
                        bundle_set_hash=bundle_set.bundle_set_hash,
                        task_ids=normalized_task_ids,
                        reason="parent_dispatcher_starting",
                        session_id=self.session_id,
                    )
                except Exception:
                    pass
                result = self._goal_result(
                    True, queued=True, status="queued",
                    proposal_id=proposal_id.strip(),
                    bundle_set_hash=bundle_set.bundle_set_hash,
                    task_ids=normalized_task_ids,
                    reason="parent_dispatcher_starting",
                )
                return result
            if not busy or not active_run_id or dispatcher is None:
                return self._goal_error("an active parent run is required",
                                        "parent_run_required")
            dispatcher_parent_run_id = str(
                getattr(dispatcher, "_parent_run_id", "") or "").strip()
            if dispatcher_parent_run_id and dispatcher_parent_run_id != active_run_id:
                return self._goal_error(
                    "dispatcher parent run does not match active run",
                    "parent_run_mismatch")
            profile_metadata = []
            for bundle in bundles:
                profile = bundle.engineer_envelope.prompt_profile
                values = (
                    getattr(profile, "prompt_id", None),
                    getattr(profile, "prompt_version", None),
                    getattr(profile, "model_id", None),
                    getattr(profile, "template_sha256", None),
                )
                if any(
                        not isinstance(value, str) or not value
                        or value != value.strip() or len(value) > 256
                        or any(char.isspace() for char in value)
                        for value in values):
                    return self._goal_error(
                        "engineer batch could not start", "batch_start_failed")
                profile_metadata.append(values)
            batch_id = uuid4().hex
            if self.store is not None:
                try:
                    self.store.create_engineer_batch(
                        self.session_id,
                        batch_id,
                        str(current_goal.get("goal_id") or ""),
                        active_run_id,
                        proposal_id.strip(),
                        bundle_set.bundle_set_hash,
                        normalized_task_ids,
                        status="starting",
                        runtime_config=(
                            {**effective_limits,
                             "per_engineer_limits": per_engineer_limits}
                            if per_engineer_limits is not None else effective_limits
                        ),
                    )
                except Exception:
                    result = self._goal_error(
                        "engineer batch could not start", "batch_start_failed")
                    result["batch_id"] = batch_id
                    return result
            try:
                futures = tuple(self.subagent_bridge.start_engineers(
                    envelopes,
                    max_turns=effective_limits["max_turns"],
                    max_request_attempts=effective_limits["max_request_attempts"],
                    max_model_tokens=effective_limits["max_model_tokens"],
                    per_engineer_limits=per_engineer_limits,
                    batch_id=batch_id,
                ))
            except Exception as exc:
                classification, failure_error_code = (
                    _safe_engineer_batch_start_failure(exc))
                if self.store is not None:
                    try:
                        self.store.update_engineer_batch(
                            self.session_id, batch_id, "failed",
                            outcome={"error_code": "batch_start_failed"},
                            expected_status="starting",
                        )
                    except Exception:
                        pass
                result = self._goal_error(
                    "engineer batch could not start", "batch_start_failed")
                result.update({
                    "classification": classification,
                    "failure_error_code": failure_error_code,
                })
                return result
            try:
                if len(futures) != len(bundles):
                    raise ValueError("unexpected engineer batch size")
                children = []
                for bundle, future, profile_values in zip(
                        bundles, futures, profile_metadata):
                    child_id = str(getattr(future, "child_id", "") or "").strip()
                    (profile_id, profile_version, profile_model_id,
                     profile_template_sha256) = profile_values
                    if not child_id:
                        raise ValueError("engineer child metadata is incomplete")
                    done = bool(getattr(future, "done", lambda: False)())
                    child = {
                        "child_id": child_id,
                        "task_id": bundle.engineer_envelope.task_id,
                        "generation": bundle.engineer_envelope.generation,
                        "envelope_hash": bundle.envelope_hash,
                        "prompt_profile_id": profile_id,
                        "prompt_profile_version": profile_version,
                        "prompt_profile_model_id": profile_model_id,
                        "prompt_profile_template_sha256": profile_template_sha256,
                        "status": "completed" if done else "running",
                    }
                    if per_engineer_limits is not None:
                        child["budget"] = per_engineer_limits[
                            bundle.engineer_envelope.task_id]
                    children.append(child)
            except Exception:
                if self.store is not None:
                    try:
                        self.store.update_engineer_batch(
                            self.session_id, batch_id, "failed",
                            outcome={"error_code": "batch_start_failed"},
                            expected_status="starting",
                        )
                    except Exception:
                        pass
                return self._goal_error("engineer batch could not start",
                                        "batch_start_failed")
            if self.store is not None:
                try:
                    self.store.update_engineer_batch(
                        self.session_id, batch_id, "running", children=children,
                        expected_status="starting",
                    )
                except Exception:
                    rollback_ok, rollback_children = (
                        self._cancel_started_engineer_children(children))
                    rollback_status = "failed" if rollback_ok else "recovery_required"
                    rollback_recorded = False
                    try:
                        self.store.update_engineer_batch(
                            self.session_id, batch_id, rollback_status,
                            children=rollback_children,
                            outcome={
                                "error_code": "batch_ledger_update_failed",
                                "rollback": (
                                    "children_settled"
                                    if rollback_ok else "reconciliation_required"
                                ),
                            },
                            expected_status="starting",
                        )
                        rollback_recorded = True
                    except Exception:
                        pass
                    if not (rollback_ok and rollback_recorded):
                        reason = (
                            "engineer batch ledger update failed after child launch; "
                            "reconciliation is required"
                        )
                        self.cancel_event.set()
                        with self.lock:
                            if self._goal is not None:
                                self._goal.update(
                                    status="needs_reconciliation",
                                    phase="reconciliation",
                                    next_action="reconcile_engineer_batch",
                                    can_resume=False,
                                    reason=reason,
                                )
                                self._persist_goal_locked()
                                goal = self._goal_copy_locked()
                            else:
                                goal = None
                        if goal is not None:
                            self._publish_goal_state()
                            self.hub.publish(
                                "needs_reconciliation",
                                goal=goal,
                                batch_id=batch_id,
                                children=rollback_children,
                                reason=reason,
                                recovery_blocked="batch_start_ledger_failure",
                                session_id=self.session_id,
                            )
                        result = self._goal_result(
                            False,
                            error=reason,
                            error_code="batch_reconciliation_required",
                            batch_id=batch_id,
                        )
                        result["engineer_batches"] = self._engineer_batches_projection()
                        return result
                    result = self._goal_error(
                        "engineer batch could not start", "batch_start_failed")
                    result["batch_id"] = batch_id
                    return result
        durability = (
            "sqlite_batch_metadata" if self.store is not None else "parent_run_only"
        )
        result = {
            "ok": True,
            "batch_id": batch_id,
            "durability": durability,
            "proposal_id": proposal_id.strip(),
            "bundle_set_hash": bundle_set.bundle_set_hash,
            "children": children,
        }
        if self.store is not None:
            result["recovery_scope"] = "metadata_discovery_only"
        result["engineer_batches"] = self._engineer_batches_projection()
        event = {
            "batch_id": result["batch_id"],
            "durability": result["durability"],
            "proposal_id": result["proposal_id"],
            "bundle_set_hash": result["bundle_set_hash"],
            "children": children,
            "run_id": active_run_id,
            "session_id": self.session_id,
        }
        if self.store is not None:
            event["recovery_scope"] = "metadata_discovery_only"
        try:
            self.hub.publish("engineer_batch_started", **event)
        except Exception:
            # 子工程师已经启动且批次已写成 running。事件账本不可达时不能留下
            # running 孤儿，复用既有取消与对账路径收敛批次状态。
            rollback_ok, rollback_children = (
                self._cancel_started_engineer_children(children))
            rollback_recorded = False
            if self.store is not None:
                try:
                    self.store.update_engineer_batch(
                        self.session_id, result["batch_id"],
                        "failed" if rollback_ok else "recovery_required",
                        children=rollback_children,
                        outcome={
                            "error_code": "batch_event_publish_failed",
                            "rollback": (
                                "children_settled"
                                if rollback_ok else "reconciliation_required"),
                        },
                        expected_status="running",
                    )
                    rollback_recorded = True
                except Exception:
                    pass
            if self.store is not None and not (rollback_ok and rollback_recorded):
                reason = (
                    "engineer batch event publish failed after child launch; "
                    "reconciliation is required"
                )
                self.cancel_event.set()
                with self.lock:
                    if self._goal is not None:
                        self._goal.update(
                            status="needs_reconciliation",
                            phase="reconciliation",
                            next_action="reconcile_engineer_batch",
                            can_resume=False,
                            reason=reason,
                        )
                        self._persist_goal_locked()
                        goal = self._goal_copy_locked()
                    else:
                        goal = None
                if goal is not None:
                    try:
                        self._publish_goal_state()
                    except Exception:
                        pass
                    try:
                        self.hub.publish(
                            "needs_reconciliation", goal=goal,
                            batch_id=result["batch_id"],
                            children=rollback_children, reason=reason,
                            recovery_blocked="batch_event_publish_failure",
                            session_id=self.session_id,
                        )
                    except Exception:
                        pass
                failed = self._goal_result(
                    False, error=reason,
                    error_code="batch_reconciliation_required",
                    batch_id=result["batch_id"],
                )
                failed["engineer_batches"] = self._engineer_batches_projection()
                return failed
            failed = self._goal_error("engineer batch could not start",
                                      "batch_start_failed")
            failed["batch_id"] = result["batch_id"]
            return failed
        self._start_engineer_batch_monitor(
            result["batch_id"], active_run_id, futures)
        return result

    def _cancel_started_engineer_children(
            self, children: list[dict[str, Any]]) -> tuple[bool, list[dict[str, Any]]]:
        cancel = getattr(self.subagent_bridge, "cancel", None)
        result_method = getattr(self.subagent_bridge, "result", None)
        if not callable(cancel) or not callable(result_method):
            return False, [
                {**child, "status": "needs_reconciliation"}
                for child in children
            ]
        terminal_statuses = {"completed", "failed", "cancelled", "timed_out", "killed"}
        projected: list[dict[str, Any]] = []
        settled = True
        for child in children:
            child_id = str(child.get("child_id") or "").strip()
            if not child_id:
                settled = False
                projected.append({**child, "status": "needs_reconciliation"})
                continue
            try:
                if child.get("status") != "completed":
                    cancel(child_id)
                observed = result_method(child_id)
                observed_status = (
                    observed[0] if isinstance(observed, (tuple, list))
                    and observed else ""
                )
                if observed_status not in terminal_statuses:
                    settled = False
                    projected.append({**child, "status": "needs_reconciliation"})
                    continue
                projected.append({**child, "status": observed_status})
            except Exception:
                settled = False
                projected.append({**child, "status": "needs_reconciliation"})
        return settled, projected

    def _start_engineer_batch_monitor(
            self, batch_id: str, parent_run_id: str,
            futures: tuple[Any, ...]) -> None:
        """Start at most one live monitor for a durable engineer batch."""
        if self.store is None:
            return
        bridge = self.subagent_bridge
        if (not callable(getattr(bridge, "result", None))
                or not callable(getattr(bridge, "snapshot", None))):
            return
        batch_key = str(batch_id or "").strip()
        parent_key = str(parent_run_id or "").strip()
        if not batch_key or not parent_key:
            return
        with self._engineer_batch_monitor_lock:
            existing = self._engineer_batch_monitor_threads.get(batch_key)
            if existing is not None and existing.is_alive():
                return
            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._poll_engineer_batch,
                args=(batch_key, parent_key, tuple(futures), stop_event, bridge),
                name=f"oi-web-engineer-batch-{batch_key[:12]}",
                daemon=True,
            )
            self._engineer_batch_monitor_events[batch_key] = stop_event
            self._engineer_batch_monitor_threads[batch_key] = thread
            self._engineer_batch_monitor_parent_runs[batch_key] = parent_key
            thread.start()

    def _stop_engineer_batch_monitor(self, batch_id: str,
                                     *, join_timeout: float = 1.0) -> None:
        batch_key = str(batch_id or "").strip()
        if not batch_key:
            return
        with self._engineer_batch_monitor_lock:
            stop_event = self._engineer_batch_monitor_events.get(batch_key)
            thread = self._engineer_batch_monitor_threads.get(batch_key)
        if stop_event is not None:
            stop_event.set()
        if (thread is not None and thread is not threading.current_thread()
                and thread.is_alive()):
            thread.join(max(0.0, float(join_timeout)))

    def _stop_engineer_batch_monitors(self, parent_run_id: str = "",
                                      *, join_timeout: float = 1.0) -> None:
        parent_key = str(parent_run_id or "").strip()
        with self._engineer_batch_monitor_lock:
            batch_ids = [
                batch_id for batch_id, owner in
                self._engineer_batch_monitor_parent_runs.items()
                if not parent_key or owner == parent_key
            ]
        for batch_id in batch_ids:
            self._stop_engineer_batch_monitor(
                batch_id, join_timeout=join_timeout)

    def _engineer_batch_monitor_ready(self, parent_run_id: str,
                                      bridge: Any) -> bool:
        if self.store is None:
            return False
        with self.lock:
            if self._closing:
                return False
        if self.subagent_bridge is not bridge:
            return False
        try:
            dispatcher = getattr(bridge, "dispatcher", None)
            if dispatcher is None:
                dispatcher = getattr(bridge, "_dispatcher", None)
            dispatcher_parent_run_id = str(
                getattr(dispatcher, "_parent_run_id", "") or "").strip()
        except Exception:
            return False
        return dispatcher_parent_run_id == parent_run_id

    def _has_live_engineer_batch(self, parent_run_id: str) -> bool:
        """Keep the parent bridge alive while a durable child batch is running."""
        if self.store is None or not parent_run_id:
            return False
        try:
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            # Do not cancel a child merely because its durable status cannot
            # be read during parent shutdown.  close() remains the explicit
            # escape hatch for a permanently unavailable ledger.
            with self._engineer_batch_monitor_lock:
                return any(
                    owner == parent_run_id
                    for owner in self._engineer_batch_monitor_parent_runs.values()
                )
        return any(
            isinstance(batch, Mapping)
            and str(batch.get("parent_run_id") or "") == parent_run_id
            and str(batch.get("status") or "") in {"starting", "running"}
            for batch in batches
        )

    def _finish_engineer_batch_parent_if_idle(self, parent_run_id: str,
                                              bridge: Any) -> None:
        """Release a retained parent bridge after all its child batches settle."""
        if self._has_live_engineer_batch(parent_run_id):
            return
        for _ in range(10):
            if self._finalize_verified_engineer_goal():
                break
            time.sleep(0.1)
        try:
            self._flush_engineer_batch_failure_projections(parent_run_id)
        except Exception:
            pass
        try:
            bridge.finish_run()
        except Exception:
            pass

    def _apply_multi_bundle_goal_state(
            self, state: GoalState, task_status: str) -> None:
        payload = state.to_dict()
        with self.lock:
            if (self._goal is None
                    or self._goal.get("goal_id") != state.goal_id):
                return
            for field in (
                    "objective", "acceptance", "phase", "next_action",
                    "beat_count", "checkpoint_ref", "evidence_refs", "reason",
                    "failure_classification", "task_id", "task_generation",
                    "intent_hash", "envelope_hash", "handoff_id",
                    "last_grade"):
                if field in payload:
                    self._goal[field] = payload[field]
            self._goal.update(
                status=state.status,
                task_status=task_status,
                can_resume=state.status not in {
                    "running", "completed", "failed", "cancelled",
                },
            )
        self._publish_goal_state()

    def _commit_multi_bundle_goal_state(
            self, *, task_id: str, generation: int, state: GoalState,
            bundle: GoalContractBundle, expected_revision: int,
            expected_sha256: str, expected_task_status: str,
            new_task_status: str) -> bool:
        commit = getattr(
            self.store, "commit_task_turn_with_goal_snapshot", None)
        if not callable(commit):
            return False
        try:
            committed = commit(
                task_id,
                generation,
                new_task_status,
                str(state.checkpoint_ref or ""),
                state.to_dict(),
                expected_snapshot_revision=expected_revision,
                expected_snapshot_sha256=expected_sha256,
                expected_task_status=expected_task_status,
            )
        except Exception:
            return False
        if not committed:
            return False
        if not self._write_multi_bundle_goal_projection(
                state=state, bundle=bundle):
            return False
        self._apply_multi_bundle_goal_state(state, new_task_status)
        return True

    def _write_multi_bundle_goal_projection(
            self, *, state: GoalState,
            bundle: GoalContractBundle) -> bool:
        """Rewrite the durable JSON projection from an existing snapshot."""
        adapter = self._goal_adapter
        if adapter is None:
            adapter = WebGoalTaskAdapter(
                self,
                goal_id=state.goal_id,
                prompt=state.objective,
                contract_bundle=bundle,
            )
            self._goal_adapter = adapter
        controller = GoalController(
            self.journal_dir / "goal-state.json",
            GoalSpec(
                goal_id=state.goal_id,
                objective=state.objective,
                acceptance=state.acceptance,
                contract_bundle=bundle,
            ),
            adapter,
            cancel_event=self.cancel_event,
        )
        controller._state = state
        try:
            controller._replace_state_projection()
        except Exception:
            return False
        return True

    def _reconcile_multi_bundle_engineer_goal(
            self, *, reconcile_waiting: bool = False) -> str | None:
        """Apply one completion gate to persisted multi-bundle evidence."""
        with self.lock:
            current_goal = self._goal_copy_locked()
            bundle = self.goal_contract_bundle
            bundle_set = _bound_multi_bundle_set(self)
        if (bundle_set is None
                or not isinstance(bundle, GoalContractBundle)
                or not _bundle_belongs_to_set(bundle, bundle_set)):
            return None
        if self.store is None or not isinstance(current_goal, Mapping):
            return None
        goal_id = str(current_goal.get("goal_id") or "")
        envelope = bundle.engineer_envelope
        task_id = envelope.task_id
        if not goal_id or goal_id != envelope.goal_id:
            return None
        try:
            task = self.store.get_task(task_id)
            snapshot = self.store.get_goal_snapshot(task_id)
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            return None
        if (not isinstance(task, Mapping)
                or not isinstance(snapshot, Mapping)
                or snapshot.get("task_id") != task_id
                or task.get("task_id") != task_id):
            return None
        try:
            state = GoalState.from_dict(snapshot["state"])
        except (KeyError, TypeError, ValueError):
            return None
        contract_generation = envelope.generation
        task_generation = task.get("generation")
        if (type(task_generation) is not int or task_generation < 1):
            return None
        generation = task_generation
        if (state.goal_id != goal_id
                or state.task_id != task_id
                or state.task_generation != task_generation
                or snapshot.get("generation") != task_generation
                or task.get("generation") != task_generation
                or snapshot.get("revision") != state.revision
                or state.intent_hash != bundle.intent_hash
                or state.envelope_hash != bundle.envelope_hash
                or state.handoff_id != bundle.handoff_id):
            return None
        task_status = str(task.get("status") or "")
        completed_state = (
            state.status == "completed"
            and state.phase == "done"
            and state.reason == "verified"
        )
        waiting_reasons = {
            "binary_grade_required", "awaiting_verification",
            "awaiting_engineer_batch",
            "pending_task_start_requires_reconciliation",
            "pending_task_start_binding_mismatch",
            "task_status_mismatch", "task_generation_mismatch",
        }
        running_task_verification = (
            task_status == "running"
            and state.status == "paused"
            and state.reason in {
                "awaiting_verification", "binary_grade_required",
                "awaiting_engineer_batch",
            }
        )
        waiting_state = (
            state.status in {"needs_reconciliation", "paused"}
            and state.reason in waiting_reasons
            and (task_status in {
                "completed", "needs_reconciliation", "queued",
            } or running_task_verification)
        )
        if completed_state:
            if task_status != "completed":
                return None
        elif not waiting_state:
            return None
        parent_grade = state.last_grade
        completion = _evaluate_multi_bundle_completion(
            self,
            goal_id=goal_id,
            contract_bundle=bundle,
            parent_grade=parent_grade,
            batches=batches,
        )
        if completion is None:
            return None
        has_accepted_parent = (
            isinstance(parent_grade, BinaryGrade)
            and parent_grade.status == "accepted"
        )
        parent_grade_matches = (
            has_accepted_parent
            and isinstance(completion.parent_grade, BinaryGrade)
            and completion.parent_grade.to_dict() == parent_grade.to_dict()
        )
        valid_rejected_parent = False
        if (isinstance(parent_grade, BinaryGrade)
                and parent_grade.status == "rejected"):
            try:
                expected_rejected = BinaryGrade.from_envelope(
                    bundle.engineer_envelope,
                    parent_grade.item_scores,
                    parent_grade.authority,
                )
            except Exception:
                expected_rejected = None
            valid_rejected_parent = (
                expected_rejected is not None
                and parent_grade.to_dict() == expected_rejected.to_dict()
                and parent_grade.goal_id == goal_id
                and parent_grade.task_id == task_id
                and parent_grade.generation == contract_generation
                and parent_grade.envelope_hash == bundle.envelope_hash
            )
        if completed_state and not parent_grade_matches:
            state.status = "paused"
            state.phase = "verification"
            state.next_action = "verify"
            state.reason = "awaiting_verification"
            state.can_resume = True
            state.last_grade = (
                parent_grade if valid_rejected_parent else None)
            state.last_verified_at = None
            state.revision += 1
            if not self._commit_multi_bundle_goal_state(
                    task_id=task_id, generation=generation, state=state,
                    bundle=bundle, expected_revision=int(snapshot["revision"]),
                    expected_sha256=str(snapshot["state_sha256"]),
                    expected_task_status=task_status,
                    new_task_status="running"):
                return None
            return "paused"
        if has_accepted_parent and not parent_grade_matches:
            return None
        rejected_parent_completion = False
        if parent_grade is not None and not has_accepted_parent:
            if completion.status == "complete":
                if not valid_rejected_parent:
                    return None
                rejected_parent_completion = True
            effective_parent_grade = parent_grade
        elif completion.status == "complete":
            effective_parent_grade = completion.parent_grade
            if (not isinstance(effective_parent_grade, BinaryGrade)
                    or effective_parent_grade.status != "accepted"):
                return None
        else:
            effective_parent_grade = parent_grade
        if completion.status == "complete" and not rejected_parent_completion:
            merged_refs = tuple(sorted(
                set(state.evidence_refs) | set(completion.evidence_refs)))
            if len(merged_refs) > _MAX_EVIDENCE_REFS:
                state.status = "paused"
                state.phase = "verification"
                state.next_action = "verify"
                state.reason = "awaiting_verification"
                state.can_resume = True
                state.last_grade = effective_parent_grade
                state.last_verified_at = None
                state.revision += 1
                new_task_status = (
                    "running" if task_status == "completed" else task_status)
                if not self._commit_multi_bundle_goal_state(
                        task_id=task_id, generation=generation, state=state,
                        bundle=bundle,
                        expected_revision=int(snapshot["revision"]),
                        expected_sha256=str(snapshot["state_sha256"]),
                        expected_task_status=task_status,
                        new_task_status=new_task_status):
                    return None
                return "paused"
            if (completed_state and task_status == "completed"
                    and state.evidence_refs == merged_refs):
                if not self._write_multi_bundle_goal_projection(
                        state=state, bundle=bundle):
                    return None
                self._apply_multi_bundle_goal_state(state, task_status)
                return "completed"
            state.status = "completed"
            state.phase = "done"
            state.next_action = ""
            state.reason = "verified"
            state.can_resume = False
            state.last_grade = effective_parent_grade
            state.pending_task_start = None
            state.evidence_refs = merged_refs
            state.last_verified_at = time.time()
            state.revision += 1
            if not self._commit_multi_bundle_goal_state(
                    task_id=task_id, generation=generation, state=state,
                    bundle=bundle, expected_revision=int(snapshot["revision"]),
                    expected_sha256=str(snapshot["state_sha256"]),
                    expected_task_status=task_status,
                    new_task_status="completed"):
                return None
            return "completed"

        next_reason = (
            "awaiting_verification"
            if (rejected_parent_completion
                    or completion.status == "awaiting_verification")
            else "awaiting_engineer_batch"
        )
        must_downgrade = (
            completed_state
            or (reconcile_waiting
                and str(current_goal.get("status") or "") == "completed")
        )
        if must_downgrade:
            downgraded_refs = tuple(sorted(
                set(state.evidence_refs)
                | set(effective_parent_grade.evidence_refs)
                if isinstance(effective_parent_grade, BinaryGrade)
                else set(state.evidence_refs)))
            state.status = "paused"
            state.phase = "verification"
            state.next_action = "verify"
            state.reason = next_reason
            state.can_resume = True
            state.last_grade = effective_parent_grade
            if len(downgraded_refs) <= _MAX_EVIDENCE_REFS:
                state.evidence_refs = downgraded_refs
            state.last_verified_at = None
            state.revision += 1
            new_task_status = (
                "running" if task_status == "completed" else task_status)
            if not self._commit_multi_bundle_goal_state(
                    task_id=task_id, generation=generation, state=state,
                    bundle=bundle, expected_revision=int(snapshot["revision"]),
                    expected_sha256=str(snapshot["state_sha256"]),
                    expected_task_status=task_status,
                    new_task_status=new_task_status):
                return None
            return "paused"
        if (state.status == "paused"
                and state.reason != next_reason):
            state.phase = "verification"
            state.next_action = "verify"
            state.reason = next_reason
            state.revision += 1
            if not self._commit_multi_bundle_goal_state(
                    task_id=task_id, generation=generation, state=state,
                    bundle=bundle, expected_revision=int(snapshot["revision"]),
                    expected_sha256=str(snapshot["state_sha256"]),
                    expected_task_status=task_status,
                    new_task_status=task_status):
                return None
            return None
        if (reconcile_waiting
                and str(current_goal.get("status") or "") == "completed"):
            self._apply_multi_bundle_goal_state(state, task_status)
            return "paused"
        return None

    def _finalize_multi_bundle_engineer_goal(self) -> bool:
        """Close a multi-bundle Goal only from exact persisted evidence."""
        return self._reconcile_multi_bundle_engineer_goal() == "completed"

    def _finalize_verified_engineer_goal(self) -> bool:
        """Atomically close a parent Goal after a late engineer-batch verdict."""
        # A late verifier may run after the child batch has settled but before
        # the parent task's own terminal transition.  Never finalize while a
        # batch for this Goal is still active, even if the projection is stale.
        goal_id = ""
        with self.lock:
            if isinstance(self._goal, Mapping):
                goal_id = str(self._goal.get("goal_id") or "")
        if self.store is None or not goal_id:
            return False
        try:
            live_batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            return False
        if any(
                isinstance(batch, Mapping)
                and batch.get("goal_id") == goal_id
                and str(batch.get("status") or "") in {"starting", "running"}
                for batch in live_batches):
            return False
        if _bound_multi_bundle_set(self) is not None:
            return self._finalize_multi_bundle_engineer_goal()
        adapter = self._goal_adapter
        verifier = getattr(adapter, "_engineer_batch_verifier_verdict", None)
        bundle = getattr(adapter, "contract_bundle", None)
        descriptor = getattr(self, "engineer_batch_verifier_descriptor", None)
        if descriptor is not None and bundle is not None:
            try:
                if _rubric_hash(bundle.engineer_envelope) != descriptor.rubric_hash:
                    return False
            except Exception:
                return False
        if not callable(verifier) and self.goal_contract_bundle is not None:
            bundle = self.goal_contract_bundle
            batch_verifier, _batch_descriptor = (
                self._engineer_batch_verifier_binding_for_bundle(bundle))
            if callable(batch_verifier):
                try:
                    batches = self._engineer_batches_projection()
                    validated = _validated_engineer_batch_evidence(
                        self,
                        goal_id=bundle.engineer_envelope.goal_id,
                        contract_bundle=bundle,
                        batches=batches,
                    )
                    if validated is None:
                        verifier = None
                    else:
                        safe_batches, available_refs, _evidence_by_task = validated
                        if not safe_batches:
                            verifier = None
                        else:
                            projection = {
                                "goal_id": bundle.engineer_envelope.goal_id,
                                "batches": safe_batches,
                            }
                            verified, verifier_refs, _parent_bound = (
                                _invoke_engineer_batch_verifier(
                                    batch_verifier, projection, available_refs))
                            if verified is True:
                                verifier = lambda: (True, verifier_refs)
                            else:
                                verifier = None
                except Exception:
                    verifier = None
        if not callable(verifier) or bundle is None or self.store is None:
            return False
        try:
            verdict = verifier()
        except Exception:
            return False
        if (not isinstance(verdict, tuple) or len(verdict) != 2
                or verdict[0] is not True):
            return False
        raw_refs = verdict[1]
        if not isinstance(raw_refs, (tuple, list)):
            return False
        evidence_refs = tuple(
            ref for ref in raw_refs if isinstance(ref, str) and ref.strip())
        if not evidence_refs:
            return False
        scores = []
        available = set(evidence_refs)
        for rubric in bundle.engineer_envelope.acceptance_rubric:
            matching = tuple(sorted(
                ref for ref in rubric.required_evidence
                if evidence_ref_satisfies(ref, available)))
            score = int(len(matching) == len(rubric.required_evidence))
            scores.append(BinaryScore(rubric.rubric_id, score, matching))
        try:
            grade = BinaryGrade.from_envelope(
                bundle.engineer_envelope, tuple(scores), "automated_check")
        except Exception:
            return False
        if grade.status != "accepted":
            return False
        try:
            raw = json.loads(
                (self.journal_dir / "goal-state.json").read_text(encoding="utf-8"))
            state = GoalState.from_dict(raw)
            task = self.store.get_task(str(state.task_id or ""))
        except (OSError, TypeError, ValueError, RuntimeError):
            return False
        task_status = str(task.get("status") or "")
        running_task_verification = (
            task_status == "running"
            and state.status == "paused"
            and state.reason in {"awaiting_verification", "binary_grade_required"}
        )
        if (state.status not in {"needs_reconciliation", "paused"}
                or state.reason not in {
                    "binary_grade_required", "awaiting_verification",
                    "pending_task_start_requires_reconciliation",
                    "pending_task_start_binding_mismatch",
                    "task_status_mismatch",
                    "task_generation_mismatch",
                }
                or not isinstance(task, Mapping)
                or (task_status not in {"completed", "needs_reconciliation", "queued"}
                    and not running_task_verification)
                or task.get("generation") != state.task_generation
                or state.goal_id != self._goal.get("goal_id")):
            return False
        state.status = "completed"
        state.phase = "done"
        state.next_action = ""
        state.reason = "verified"
        state.can_resume = False
        state.last_grade = grade
        state.pending_task_start = None
        state.evidence_refs = tuple(sorted(set(state.evidence_refs + grade.evidence_refs)))
        state.last_verified_at = time.time()
        state.revision += 1
        commit = getattr(self.store, "commit_task_turn_with_goal_snapshot", None)
        if not callable(commit):
            return False
        try:
            committed = commit(
                str(state.task_id), int(state.task_generation), "completed",
                str(state.checkpoint_ref or ""), state.to_dict())
        except Exception:
            return False
        if not committed:
            return False
        if self._goal_adapter is None:
            self._goal_adapter = WebGoalTaskAdapter(
                self,
                goal_id=state.goal_id,
                prompt=state.objective,
                contract_bundle=bundle,
            )
        controller = GoalController(
            self.journal_dir / "goal-state.json",
            GoalSpec(goal_id=state.goal_id, objective=state.objective,
                     acceptance=state.acceptance, contract_bundle=bundle),
            adapter, cancel_event=self.cancel_event)
        controller._state = state
        try:
            controller._write_state()
        except Exception:
            return False
        with self.lock:
            if self._goal is not None:
                self._goal.update(
                    status="completed", phase="done", next_action="",
                    reason="verified", can_resume=False,
                    evidence_refs=list(state.evidence_refs),
                    last_grade=grade.to_dict(),
                    task_status="completed")
                self._persist_goal_locked()
        self._publish_goal_state()
        return True

    def _write_parent_failure_projection_locked(
            self, state: GoalState, current_bundle: GoalContractBundle,
            task_status: str) -> bool:
        """Refresh both file projections from one committed SQLite state."""
        state_path = self.journal_dir / "goal-state.json"
        expected = state.to_dict()
        try:
            current = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            current = None
        if current != expected:
            adapter = getattr(self, "_goal_adapter", None)
            if adapter is None:
                adapter = WebGoalTaskAdapter(
                    self,
                    goal_id=state.goal_id,
                    prompt=state.objective,
                    contract_bundle=current_bundle,
                )
            controller = GoalController(
                state_path,
                GoalSpec(
                    goal_id=state.goal_id,
                    objective=state.objective,
                    acceptance=state.acceptance,
                    contract_bundle=current_bundle,
                ),
                adapter,
                cancel_event=self.cancel_event,
            )
            controller._state = state
            try:
                controller._replace_state_projection()
            except Exception:
                return False
        if not isinstance(self._goal, Mapping):
            return False
        web_status = ("budget_exceeded"
                      if state.status == "budget_exhausted"
                      else state.status)
        _, _, _, can_resume = _goal_failure_route(
            state.failure_classification)
        self._goal.update(
            status=web_status,
            phase=state.phase,
            next_action=state.next_action,
            reason=state.reason,
            failure_classification=state.failure_classification,
            can_resume=can_resume,
            checkpoint_ref=state.checkpoint_ref,
            evidence_refs=list(state.evidence_refs),
            task_status=task_status,
            task_generation=state.task_generation,
        )
        return bool(self._persist_goal_locked())

    def _has_other_live_engineer_batch(
            self, goal_id: str, batch_id: str) -> bool:
        if self.store is None:
            return False
        try:
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            return True
        return any(
            isinstance(batch, Mapping)
            and str(batch.get("goal_id") or "") == goal_id
            and str(batch.get("batch_id") or "") != batch_id
            and str(batch.get("status") or "") in {"starting", "running"}
            for batch in batches
        )

    def _resolve_failure_projection_race_locked(
            self, entry: Mapping[str, str], current_bundle: GoalContractBundle,
            durable_status: str, phase: str, next_action: str,
    ) -> tuple[str, bool]:
        """Resolve a lost SQLite CAS without ever rewriting a newer state."""
        try:
            task = self.store.get_task(entry["task_id"])
            snapshot = self.store.get_goal_snapshot(entry["task_id"])
        except Exception:
            return "deferred", False
        if (not isinstance(task, Mapping)
                or task.get("session_id") != self.session_id
                or not isinstance(snapshot, Mapping)):
            return "failed", False
        try:
            state = GoalState.from_dict(snapshot.get("state"))
        except (TypeError, ValueError, RuntimeError):
            return "rejected", False
        if (state.goal_id != entry["goal_id"]
                or state.intent_hash != current_bundle.intent_hash
                or state.envelope_hash != current_bundle.envelope_hash
                or state.handoff_id != current_bundle.handoff_id
                or state.task_generation != task.get("generation")):
            return "rejected", False
        if _goal_failure_state_matches(state, entry["classification"]):
            if task.get("status") != _GOAL_TASK_STATUS_BY_STATUS.get(
                    durable_status, "failed"):
                return "rejected", False
            if not self._write_parent_failure_projection_locked(
                    state, current_bundle, str(task.get("status") or "")):
                return "failed", False
            return "applied", False
        if state.failure_classification:
            if (_goal_failure_priority(entry["classification"])
                    > _goal_failure_priority(state.failure_classification)):
                return "retry", False
            return "superseded", False
        if state.status in _GOAL_RUNNING_PROJECTION_STATUSES:
            return "deferred", False
        if (state.status in _GOAL_SEALED_PROJECTION_STATUSES
                or task.get("status") in _GOAL_SEALED_PROJECTION_STATUSES):
            return "rejected", False
        return "failed", False

    def _pending_engineer_failure_batches(
            self, goal_id: str, proposal_id: str,
            bundle_set_hash: str) -> list[dict[str, Any]] | None:
        """Return same-contract failed batches waiting for parent projection."""
        if self.store is None:
            return None
        try:
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            return None
        pending: list[dict[str, Any]] = []
        for batch in batches:
            if (not isinstance(batch, Mapping)
                    or str(batch.get("status") or "") != "failed"
                    or str(batch.get("goal_id") or "") != goal_id
                    or str(batch.get("proposal_id") or "") != proposal_id
                    or str(batch.get("bundle_set_hash") or "")
                    != bundle_set_hash):
                continue
            outcome = batch.get("outcome")
            if (not isinstance(outcome, Mapping)
                    or str(outcome.get("parent_projection") or "pending")
                    != "pending"
                    or not _safe_goal_failure_classification(
                        outcome.get("classification"))):
                continue
            pending.append(dict(batch))
        return pending

    @staticmethod
    def _select_engineer_failure_winner(
            batches: list[dict[str, Any]]) -> dict[str, Any]:
        """Choose one deterministic failure route from pending batches."""
        return sorted(
            batches,
            key=lambda batch: (
                -_goal_failure_priority(
                    batch["outcome"].get("classification")),
                _safe_goal_failure_classification(
                    batch["outcome"].get("classification")),
                str(batch.get("batch_id") or ""),
            ),
        )[0]

    def _engineer_failure_projection_entry(
            self, batch: Mapping[str, Any]) -> dict[str, Any] | None:
        outcome = batch.get("outcome")
        if not isinstance(outcome, Mapping):
            return None
        classification = _safe_goal_failure_classification(
            outcome.get("classification"))
        task_generation = (
            self._goal.get("task_generation")
            if isinstance(self._goal, Mapping) else None
        )
        entry = {
            "batch_id": str(batch.get("batch_id") or ""),
            "goal_id": str(batch.get("goal_id") or ""),
            "parent_run_id": str(batch.get("parent_run_id") or ""),
            "proposal_id": str(batch.get("proposal_id") or ""),
            "bundle_set_hash": str(batch.get("bundle_set_hash") or ""),
            "task_id": str(self._goal.get("task_id") or "")
            if isinstance(self._goal, Mapping) else "",
            "task_generation": task_generation,
            "classification": classification,
        }
        if (not classification
                or any(not value for key, value in entry.items()
                       if key not in {"classification", "task_generation"})
                or type(task_generation) is not int):
            return None
        return entry

    def _apply_engineer_batch_failure_projection_locked(
            self, entry: Mapping[str, str], *,
            aggregate_peers: bool = False) -> tuple[str, bool]:
        """Apply one durable failed-batch route while holding ``self.lock``."""
        if self.store is None or not isinstance(self._goal, Mapping):
            return "rejected", False
        batch_id = entry["batch_id"]
        try:
            batch = self.store.get_engineer_batch(batch_id)
        except Exception:
            return "deferred", False
        if (not isinstance(batch, Mapping)
                or batch.get("session_id") != self.session_id):
            return "rejected", False
        for key in ("goal_id", "parent_run_id", "proposal_id",
                    "bundle_set_hash"):
            if str(batch.get(key) or "") != entry[key]:
                return "rejected", False
        if str(batch.get("status") or "") != "failed":
            return "rejected", False
        outcome = batch.get("outcome")
        if (not isinstance(outcome, Mapping)
                or outcome.get("classification") != entry["classification"]):
            return "rejected", False
        marker = str(outcome.get("parent_projection") or "pending")
        if marker != "pending":
            return marker, False
        pending = self._pending_engineer_failure_batches(
            entry["goal_id"], entry["proposal_id"],
            entry["bundle_set_hash"])
        if pending is None:
            return "deferred", False
        pending_ids = {
            str(item.get("batch_id") or "") for item in pending
        }
        if batch_id not in pending_ids:
            return "deferred", False
        if aggregate_peers:
            winner = self._select_engineer_failure_winner(pending)
            if (str(winner.get("batch_id") or "") != batch_id
                    or _safe_goal_failure_classification(
                        winner["outcome"].get("classification"))
                    != entry["classification"]):
                return "deferred", False
        elif any(item != batch_id for item in pending_ids):
            # Multiple failed batches must be merged before touching the
            # parent so their arrival order cannot choose the durable route.
            return "deferred", False
        if self._has_other_live_engineer_batch(
                entry["goal_id"], batch_id):
            return "deferred", False

        proposal = self._goal_proposal
        if (not isinstance(proposal, Mapping)
                or proposal.get("status") != "approved"):
            proposal = self._load_goal_proposal()
        if (not isinstance(proposal, Mapping)
                or proposal.get("status") != "approved"
                or proposal.get("proposal_id") != entry["proposal_id"]
                or proposal.get("goal_id") != entry["goal_id"]
                or proposal.get("bundle_set_hash")
                != entry["bundle_set_hash"]):
            return "rejected", False
        try:
            bundle_set = self._proposal_bundle_set(proposal)
        except (KeyError, TypeError, ValueError):
            return "rejected", False
        if bundle_set.bundle_set_hash != entry["bundle_set_hash"]:
            return "rejected", False
        current_set = getattr(self, "goal_contract_bundle_set", None)
        current_bundle = getattr(self, "goal_contract_bundle", None)
        if (not isinstance(current_set, GoalContractBundleSet)
                or current_set.bundle_set_hash != bundle_set.bundle_set_hash
                or not isinstance(current_bundle, GoalContractBundle)
                or not any(
                    self._same_contract_binding(item, current_bundle)
                    for item in bundle_set.bundles
                )):
            return "rejected", False

        goal = self._goal
        if (str(goal.get("goal_id") or "") != entry["goal_id"]
                or goal.get("contract_bound") is not True
                or goal.get("task_id") != entry["task_id"]
                or goal.get("task_generation") != entry["task_generation"]):
            return "rejected", False
        for key, expected in (
                ("intent_hash", current_bundle.intent_hash),
                ("envelope_hash", current_bundle.envelope_hash),
                ("handoff_id", current_bundle.handoff_id)):
            if goal.get(key) != expected:
                return "rejected", False
        if goal.get("generation") != current_bundle.intent_slice.generation:
            return "rejected", False

        try:
            task = self.store.get_task(entry["task_id"])
            snapshot = self.store.get_goal_snapshot(entry["task_id"])
        except Exception:
            return "deferred", False
        if (not isinstance(task, Mapping)
                or task.get("session_id") != self.session_id
                or task.get("task_id") != entry["task_id"]
                or task.get("generation") != entry["task_generation"]
                or not isinstance(snapshot, Mapping)
                or snapshot.get("generation") != entry["task_generation"]):
            return "rejected", False
        try:
            snapshot_state = GoalState.from_dict(snapshot.get("state"))
        except (TypeError, ValueError, RuntimeError):
            return "rejected", False
        if (snapshot.get("revision") != snapshot_state.revision
                or snapshot_state.goal_id != entry["goal_id"]
                or snapshot_state.task_id != entry["task_id"]
                or snapshot_state.intent_hash != current_bundle.intent_hash
                or snapshot_state.envelope_hash != current_bundle.envelope_hash
                or snapshot_state.handoff_id != current_bundle.handoff_id):
            return "rejected", False

        classification = entry["classification"]
        durable_status, phase, next_action, _ = _goal_failure_route(
            classification)
        expected_task_status = _GOAL_TASK_STATUS_BY_STATUS.get(
            durable_status, "failed")
        existing_classification = snapshot_state.failure_classification
        task_status = str(task.get("status") or "")

        if existing_classification:
            if not _goal_failure_state_matches(
                    snapshot_state, existing_classification):
                return "rejected", False
            existing_priority = _goal_failure_priority(
                existing_classification)
            incoming_priority = _goal_failure_priority(classification)
            if (existing_classification == classification
                    and existing_priority == incoming_priority):
                if task_status != expected_task_status:
                    return "rejected", False
                if not self._write_parent_failure_projection_locked(
                        snapshot_state, current_bundle, task_status):
                    return "failed", False
                return "applied", False
            if existing_priority >= incoming_priority:
                return "superseded", False
            existing_task_status = _GOAL_TASK_STATUS_BY_STATUS.get(
                snapshot_state.status, "failed")
            if task_status == "failed" and expected_task_status != "failed":
                # A terminal failed task is not reopened merely to represent
                # a later, differently routed failure.
                return "rejected", False
            if task_status not in {existing_task_status, expected_task_status,
                                   "queued", "running"}:
                return "rejected", False
        else:
            if (snapshot_state.status in _GOAL_SEALED_PROJECTION_STATUSES
                    or task_status in {"completed", "cancelled", "failed"}
                    or str(goal.get("status") or "")
                    in _GOAL_SEALED_PROJECTION_STATUSES):
                return "rejected", False

        try:
            target = GoalState.from_dict(snapshot_state.to_dict())
        except (TypeError, ValueError, RuntimeError):
            return "rejected", False
        target.status = durable_status
        target.phase = phase
        target.next_action = next_action
        target.failure_classification = classification
        target.reason = classification
        target.pending_task_start = None
        target.pending_task_commit = None
        target.revision = snapshot_state.revision + 1
        try:
            committed = self.store.commit_task_turn_with_goal_snapshot(
                target.task_id,
                target.task_generation,
                expected_task_status,
                target.checkpoint_ref,
                target.to_dict(),
                expected_snapshot_revision=snapshot["revision"],
                expected_snapshot_sha256=snapshot["state_sha256"],
                expected_task_status=task_status,
            )
        except Exception:
            return "deferred", False
        if not committed:
            outcome, changed = self._resolve_failure_projection_race_locked(
                entry, current_bundle, durable_status, phase, next_action)
            if outcome == "retry":
                return self._apply_engineer_batch_failure_projection_locked(
                    entry)
            return outcome, changed
        if not self._write_parent_failure_projection_locked(
                target, current_bundle, expected_task_status):
            return "failed", False
        return "applied", True

    def _record_engineer_batch_projection_state(
            self, batch: Mapping[str, Any], state: str) -> None:
        if self.store is None:
            return
        outcome = batch.get("outcome")
        if (not isinstance(outcome, Mapping)
                or outcome.get("parent_projection") != "pending"):
            return
        try:
            self.store.mark_engineer_batch_parent_projection(
                self.session_id, str(batch.get("batch_id") or ""),
                outcome, state)
        except Exception:
            # The parent snapshot is authoritative.  A failed marker update
            # leaves this batch pending for an idempotent replay.
            pass

    def _record_engineer_failure_projection_group(
            self, batches: list[dict[str, Any]],
            selected_classification: str, state: str) -> None:
        for batch in batches:
            target = state
            if state == "applied":
                classification = _safe_goal_failure_classification(
                    (batch.get("outcome") or {}).get("classification"))
                if classification != selected_classification:
                    target = "superseded"
            self._record_engineer_batch_projection_state(batch, target)

    def _project_engineer_batch_failure(
            self, batch: Mapping[str, Any]) -> dict[str, Any]:
        """Project one persisted failed-batch route to its parent Goal."""
        outcome = batch.get("outcome")
        if not isinstance(outcome, Mapping):
            return {
                "parent_projection_status": "rejected",
                "event_publish_failed": False,
            }
        marker = str(outcome.get("parent_projection") or "pending")
        if marker in {"applied", "rejected", "superseded"}:
            return {
                "parent_projection_status": marker,
                "event_publish_failed": False,
            }
        entry = self._engineer_failure_projection_entry(batch)
        if entry is None:
            self._record_engineer_batch_projection_state(batch, "rejected")
            return {
                "parent_projection_status": "rejected",
                "event_publish_failed": False,
            }
        with self.lock:
            current_status = (
                str(self._goal.get("status") or "")
                if isinstance(self._goal, Mapping) else ""
            )
            if (self.busy
                    or current_status in _GOAL_RUNNING_PROJECTION_STATUSES):
                outcome_status, changed = "deferred", False
            else:
                outcome_status, changed = (
                    self._apply_engineer_batch_failure_projection_locked(
                        entry))
        if outcome_status in {"applied", "rejected", "superseded"}:
            self._record_engineer_batch_projection_state(
                batch, outcome_status)
        event_publish_failed = False
        if outcome_status == "applied" and changed:
            try:
                self._publish_goal_state()
            except Exception:
                # Delivery is observational; the SQLite snapshot and both
                # files are already committed and replay stays idempotent.
                event_publish_failed = True
        return {
            "parent_projection_status": outcome_status,
            "event_publish_failed": event_publish_failed,
        }

    def _flush_engineer_batch_failure_projections(
            self, parent_run_id: str = "", *,
            goal_id: str = "") -> int:
        """Merge and replay pending failures per parent contract."""
        if self.store is None:
            return 0
        expected_parent = str(parent_run_id or "").strip()
        expected_goal = str(goal_id or "").strip()
        try:
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            return 0
        selected: list[dict[str, Any]] = []
        for stored in batches:
            if (not isinstance(stored, Mapping)
                    or str(stored.get("status") or "") != "failed"):
                continue
            if expected_parent and (
                    str(stored.get("parent_run_id") or "")
                    != expected_parent):
                continue
            if expected_goal and (
                    str(stored.get("goal_id") or "") != expected_goal):
                continue
            outcome = stored.get("outcome")
            if (not isinstance(outcome, Mapping)
                    or str(outcome.get("parent_projection") or "pending")
                    != "pending"):
                continue
            classification = _safe_goal_failure_classification(
                outcome.get("classification"))
            if not classification:
                self._record_engineer_batch_projection_state(
                    stored, "rejected")
                continue
            selected.append(dict(stored))

        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for batch in selected:
            key = (
                str(batch.get("goal_id") or ""),
                str(batch.get("proposal_id") or ""),
                str(batch.get("bundle_set_hash") or ""),
            )
            groups.setdefault(key, []).append(batch)

        applied = 0
        for key in sorted(groups):
            group = groups[key]
            winner = self._select_engineer_failure_winner(group)
            entry = self._engineer_failure_projection_entry(winner)
            if entry is None:
                self._record_engineer_failure_projection_group(
                    group, "", "rejected")
                continue
            with self.lock:
                current_status = (
                    str(self._goal.get("status") or "")
                    if isinstance(self._goal, Mapping) else ""
                )
                if (self.busy
                        or current_status in _GOAL_RUNNING_PROJECTION_STATUSES):
                    outcome_status, changed = "deferred", False
                else:
                    outcome_status, changed = (
                        self._apply_engineer_batch_failure_projection_locked(
                            entry, aggregate_peers=True))
            if outcome_status in {"applied", "rejected", "superseded"}:
                self._record_engineer_failure_projection_group(
                    group,
                    entry["classification"] if outcome_status == "applied"
                    else "",
                    outcome_status,
                )
            if outcome_status == "applied":
                applied += 1
                if changed:
                    try:
                        self._publish_goal_state()
                    except Exception:
                        pass
        return applied

    def _poll_engineer_batch(self, batch_id: str, parent_run_id: str,
                             futures: tuple[Any, ...],
                             stop_event: threading.Event,
                             bridge: Any) -> None:
        """Reconcile completed children while their parent run is alive."""
        processed: set[str] = set()
        reconcile_pending: set[str] = set()
        observed_statuses: dict[str, str] = {}
        accepted_terminal_statuses = (
            frozenset(status.value for status in RunStatus)
            | (set(ENGINEER_CHILD_STATUSES) - {"running"})
        )
        terminal_statuses = {"completed", "failed", "recovery_required"}
        stop_error_codes = {
            "batch_not_found", "parent_run_mismatch",
            "batch_reconciliation_unavailable", "snapshot_unavailable",
            "permission_denied", "binding_mismatch", "goal_binding_mismatch",
            "proposal_binding_mismatch",
        }
        try:
            while not stop_event.wait(0.1):
                if not self._engineer_batch_monitor_ready(parent_run_id, bridge):
                    return
                try:
                    batch = self.store.get_engineer_batch(batch_id)
                except PermissionError:
                    return
                except Exception:
                    continue
                if batch is None or batch.get("session_id") != self.session_id:
                    self._finish_engineer_batch_parent_if_idle(parent_run_id, bridge)
                    return
                if str(batch.get("status") or "") in terminal_statuses:
                    for _ in range(10):
                        if self._finalize_verified_engineer_goal():
                            break
                        if stop_event.wait(0.1):
                            return
                    self._finish_engineer_batch_parent_if_idle(parent_run_id, bridge)
                    return

                result_method = getattr(bridge, "result", None)
                if not callable(result_method):
                    return
                for future in futures:
                    child_id = str(getattr(future, "child_id", "") or "").strip()
                    if not child_id:
                        continue
                    if child_id in processed:
                        continue
                    try:
                        done = bool(future.done())
                    except PermissionError:
                        return
                    except Exception:
                        continue
                    if not done:
                        continue
                    try:
                        result = result_method(child_id)
                    except PermissionError:
                        return
                    except Exception:
                        # Keep the child pending when the bridge cannot safely
                        # project its completed record yet.
                        continue
                    if not isinstance(result, (tuple, list)) or not result:
                        continue
                    result_status = result[0]
                    if (not isinstance(result_status, str)
                            or not result_status.strip()
                            or result_status == "running"
                            or result_status not in accepted_terminal_statuses):
                        continue
                    processed.add(child_id)
                    reconcile_pending.add(child_id)
                    observed_statuses[child_id] = result_status
                if not reconcile_pending:
                    continue
                if not self._engineer_batch_monitor_ready(parent_run_id, bridge):
                    return
                # Child terminal markers are the durable source of truth when
                # the bridge snapshot lags during process shutdown.
                self._promote_engineer_terminal_markers()
                try:
                    reconciled = self._goal_reconcile_engineer_batch({
                        "action": "reconcile_engineer_batch",
                        "batch_id": batch_id,
                    }, child_ids=set(reconcile_pending),
                        observed_statuses=dict(observed_statuses))
                except PermissionError:
                    return
                except Exception:
                    continue
                if (not isinstance(reconciled, Mapping)
                        or not reconciled.get("ok")):
                    if (isinstance(reconciled, Mapping)
                            and reconciled.get("error_code") in stop_error_codes):
                        return
                    continue
                reconcile_pending.clear()
                observed_statuses.clear()
                try:
                    current = self.store.get_engineer_batch(batch_id)
                except PermissionError:
                    return
                except Exception:
                    continue
                if current is None or str(current.get("status") or "") in terminal_statuses:
                    for _ in range(10):
                        if self._finalize_verified_engineer_goal():
                            break
                        if stop_event.wait(0.1):
                            return
                    self._finish_engineer_batch_parent_if_idle(parent_run_id, bridge)
                    return
        finally:
            with self._engineer_batch_monitor_lock:
                current_thread = self._engineer_batch_monitor_threads.get(batch_id)
                if current_thread is threading.current_thread():
                    self._engineer_batch_monitor_threads.pop(batch_id, None)
                    self._engineer_batch_monitor_events.pop(batch_id, None)
                    self._engineer_batch_monitor_parent_runs.pop(batch_id, None)

    def _goal_reconcile_engineer_batch(
            self, payload: dict[str, Any], *,
            child_ids: set[str] | None = None,
            observed_statuses: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Project current in-memory child statuses into one durable batch."""
        if set(payload) != {"action", "batch_id"}:
            return self._goal_error(
                "reconcile_engineer_batch accepts only action and batch_id",
                "invalid_batch_reconcile_request",
            )
        batch_id = payload.get("batch_id")
        if not isinstance(batch_id, str) or not batch_id.strip():
            return self._goal_error("batch_id is required", "invalid_batch_id")
        if child_ids is not None and not child_ids:
            return self._goal_error(
                "child_ids must not be empty", "invalid_batch_reconcile_request")
        if self.store is None:
            return self._goal_error(
                "engineer batch reconciliation requires durable metadata",
                "batch_reconciliation_unavailable",
            )
        batch = self.store.get_engineer_batch(batch_id.strip())
        if batch is None or batch.get("session_id") != self.session_id:
            return self._goal_error("engineer batch was not found", "batch_not_found")
        try:
            dispatcher = getattr(self.subagent_bridge, "dispatcher", None)
            if dispatcher is None:
                dispatcher = getattr(self.subagent_bridge, "_dispatcher", None)
            dispatcher_parent_run_id = str(
                getattr(dispatcher, "_parent_run_id", "") or "").strip()
        except Exception:
            dispatcher_parent_run_id = ""
        if (not dispatcher_parent_run_id
                or dispatcher_parent_run_id != str(batch.get("parent_run_id") or "")):
            return self._goal_error(
                "dispatcher parent run does not match engineer batch",
                "parent_run_mismatch",
            )
        snapshot_method = getattr(self.subagent_bridge, "snapshot", None)
        if not callable(snapshot_method):
            return self._goal_error(
                "subagent bridge snapshot is unavailable", "snapshot_unavailable")
        try:
            snapshot = snapshot_method()
        except Exception:
            return self._goal_error(
                "subagent bridge snapshot is unavailable", "snapshot_unavailable")
        if not isinstance(snapshot, (list, tuple)):
            return self._goal_error(
                "subagent bridge snapshot is unavailable", "snapshot_unavailable")
        stored_children = batch.get("children")
        if not isinstance(stored_children, list):
            return self._goal_error(
                "engineer batch children metadata is corrupt",
                "batch_reconciliation_unavailable",
            )
        known_child_ids = {
            child.get("child_id") for child in stored_children
            if isinstance(child, Mapping) and isinstance(child.get("child_id"), str)
        }
        if len(known_child_ids) != len(stored_children):
            return self._goal_error(
                "engineer batch children metadata is corrupt",
                "batch_reconciliation_unavailable",
            )
        approved_bundle_set = None
        candidate_proposal = self._goal_proposal
        current_bundle_set = getattr(self, "goal_contract_bundle_set", None)
        if (isinstance(current_bundle_set, GoalContractBundleSet)
                and current_bundle_set.bundle_set_hash == batch.get(
                    "bundle_set_hash")
                and isinstance(candidate_proposal, Mapping)
                and candidate_proposal.get("status") == "approved"
                and candidate_proposal.get("proposal_id") == batch.get(
                    "proposal_id")
                and candidate_proposal.get("goal_id") == batch.get("goal_id")):
            approved_bundle_set = current_bundle_set
        if (approved_bundle_set is None
                and isinstance(candidate_proposal, Mapping)
                and candidate_proposal.get("status") == "approved"):
            try:
                parsed = self._proposal_bundle_set(candidate_proposal)
                if (parsed.bundle_set_hash == batch.get("bundle_set_hash")
                        and candidate_proposal.get("proposal_id") == batch.get(
                            "proposal_id")
                        and candidate_proposal.get("goal_id") == batch.get(
                            "goal_id")):
                    approved_bundle_set = parsed
            except (KeyError, TypeError, ValueError):
                approved_bundle_set = None
        if approved_bundle_set is None:
            persisted_proposal = self._load_goal_proposal()
            if (isinstance(persisted_proposal, Mapping)
                    and persisted_proposal.get("status") == "approved"):
                try:
                    parsed = self._proposal_bundle_set(persisted_proposal)
                    if (parsed.bundle_set_hash == batch.get("bundle_set_hash")
                            and persisted_proposal.get("proposal_id") == batch.get(
                                "proposal_id")
                            and persisted_proposal.get("goal_id") == batch.get(
                                "goal_id")):
                        approved_bundle_set = parsed
                except (KeyError, TypeError, ValueError):
                    approved_bundle_set = None
        if approved_bundle_set is None:
            return self._goal_error(
                "approved engineer bundle binding is unavailable",
                "batch_reconciliation_unavailable",
            )
        bundles_by_task = {
            bundle.engineer_envelope.task_id: bundle
            for bundle in approved_bundle_set.bundles
        }
        bundles_by_child_id: dict[str, GoalContractBundle] = {}
        evidence_allowlists: dict[str, tuple[str, ...]] = {}
        rubric_hashes: dict[str, str] = {}
        expected_generations: dict[str, int] = {}
        try:
            for child in stored_children:
                child_id = child["child_id"]
                bundle = bundles_by_task.get(child["task_id"])
                if (bundle is None
                        or child.get("envelope_hash") != bundle.envelope_hash):
                    raise ValueError("engineer child envelope binding mismatch")
                bundles_by_child_id[child_id] = bundle
                envelope = bundle.engineer_envelope
                allowlist = set(envelope.required_evidence)
                allowlist.update(
                    evidence
                    for rubric in envelope.acceptance_rubric
                    for evidence in rubric.required_evidence
                )
                zero_scores = tuple(
                    BinaryScore(rubric.rubric_id, 0, ())
                    for rubric in envelope.acceptance_rubric
                )
                rubric_hashes[child_id] = BinaryGrade.from_envelope(
                    envelope, zero_scores, "automated_check").rubric_hash
                evidence_allowlists[child_id] = tuple(sorted(allowlist))
                expected_generations[child_id] = envelope.generation
        except Exception:
            return self._goal_error(
                "engineer child evidence binding is unavailable",
                "batch_reconcile_failed",
            )
        snapshot_statuses: dict[str, str] = {}
        snapshot_grades: dict[str, dict[str, Any]] = {}
        snapshot_receipts: dict[str, dict[str, Any]] = {}
        snapshot_records: dict[str, Mapping[str, Any]] = {}
        budget_exhausted_children: set[str] = set()
        for record in snapshot:
            if not isinstance(record, Mapping):
                continue
            child_id = record.get("child_id")
            if not isinstance(child_id, str):
                if "grade" in record:
                    return self._goal_error(
                        "engineer batch grade projection is invalid",
                        "batch_reconcile_failed",
                    )
                continue
            if child_id not in known_child_ids:
                if "grade" in record:
                    return self._goal_error(
                        "engineer batch grade projection is invalid",
                        "batch_reconcile_failed",
                    )
                continue
            raw_status = record.get("status")
            budget_exhausted = raw_status == "budget_exceeded"
            if budget_exhausted:
                budget_exhausted_children.add(child_id)
            # Runtime budget exhaustion is a terminal execution failure.  Keep
            # the storage/receipt contract narrow by normalizing it to the
            # existing failed engineer status at this control-plane boundary.
            if raw_status == "budget_exceeded":
                raw_status = "failed"
            # A response-level safety block is a terminal failure for this
            # engineer task, with its classified route kept for the parent.
            # Unknown blocked states still require reconciliation.
            if raw_status == "blocked":
                blocked_classification = _safe_goal_failure_classification(
                    record.get("classification"))
                if blocked_classification in _SAFE_ERROR_ROUTES:
                    raw_status = "failed"
            snapshot_statuses[child_id] = (
                raw_status if isinstance(raw_status, str)
                and raw_status in ENGINEER_CHILD_STATUSES
                else "needs_reconciliation"
            )
            observed_status = (
                observed_statuses.get(child_id)
                if isinstance(observed_statuses, Mapping) else None
            )
            if observed_status == "budget_exceeded":
                budget_exhausted = True
                observed_status = "failed"
            if observed_status in {
                    "completed", "failed", "cancelled", "timed_out", "killed",
                    "needs_reconciliation",
            }:
                snapshot_statuses[child_id] = observed_status
            snapshot_records[child_id] = record
            if "grade" in record and not budget_exhausted:
                try:
                    bundle = bundles_by_child_id.get(child_id)
                    if bundle is None:
                        raise ValueError("engineer child approved bundle is missing")
                    raw_grade = BinaryGrade.from_dict(record["grade"])
                    expected_grade = BinaryGrade.from_envelope(
                        bundle.engineer_envelope,
                        raw_grade.item_scores,
                        raw_grade.authority,
                    )
                    if raw_grade.to_dict() != expected_grade.to_dict():
                        raise ValueError("engineer child grade envelope mismatch")
                    snapshot_grades[child_id] = expected_grade.to_dict()
                except Exception:
                    return self._goal_error(
                        "engineer batch grade projection is invalid",
                        "batch_reconcile_failed",
                    )
            status = snapshot_statuses.get(child_id)
            if status in {"completed", "failed", "cancelled", "timed_out", "killed"}:
                try:
                    bundle = bundles_by_child_id[child_id]
                    raw_grade = snapshot_grades.get(child_id)
                    grade = (BinaryGrade.from_dict(raw_grade)
                             if raw_grade is not None else None)
                    snapshot_receipts[child_id] = EngineerReceipt.issue(
                        batch_id=batch_id.strip(),
                        child_id=child_id,
                        envelope=bundle.engineer_envelope,
                        status=status,
                        grade=grade,
                    ).to_dict()
                except Exception:
                    return self._goal_error(
                        "engineer batch receipt projection is invalid",
                        "batch_reconcile_failed",
                    )
        selected_child_ids = (
            known_child_ids if child_ids is None
            else {child_id for child_id in child_ids
                  if child_id in known_child_ids}
        )
        projected_children = []
        for child in stored_children:
            projected = {
                "child_id": child["child_id"],
                "status": snapshot_statuses.get(
                    child["child_id"], "needs_reconciliation"),
            }
            if child["child_id"] in snapshot_grades:
                projected["grade"] = snapshot_grades[child["child_id"]]
            receipt = snapshot_receipts.get(child["child_id"])
            if receipt is not None:
                projected["generation"] = bundles_by_child_id[
                    child["child_id"]].engineer_envelope.generation
                projected["receipt_hash"] = receipt["receipt_hash"]
                projected["receipt_authority"] = receipt["authority"]
            if child["child_id"] in selected_child_ids:
                projected_children.append(projected)
        failures: list[tuple[str, str]] = []
        for child in sorted(
                stored_children, key=lambda item: str(item.get("child_id") or "")):
            child_id = child["child_id"]
            if snapshot_statuses.get(child_id) != "failed":
                continue
            if child_id in budget_exhausted_children:
                failures.append((
                    "BUDGET_EXCEEDED",
                    ModelErrorKind.BUDGET_EXCEEDED.value,
                ))
                continue
            record = snapshot_records.get(child_id)
            failure = (
                _safe_engineer_failure_projection(record)
                if record is not None
                else ("UNKNOWN_ERROR", ModelErrorKind.UNKNOWN.value)
            )
            failures.append(failure)
        failure_projection: dict[str, Any] = {}
        if failures:
            selected = sorted(
                failures,
                key=lambda item: (
                    -_goal_failure_priority(item[0]), item[0], item[1]),
            )[0]
            failure_projection = {
                "classification": selected[0],
                "error_code": selected[1],
                "classifications": sorted({
                    classification for classification, _ in failures}),
            }
        durable_outcome = (
            {**failure_projection, "parent_projection": "pending"}
            if failure_projection else None
        )
        try:
            reconciled = self.store.reconcile_engineer_batch(
                self.session_id,
                batch_id.strip(),
                children=projected_children,
                expected_status=str(batch.get("status") or ""),
                evidence_allowlist=evidence_allowlists,
                rubric_hashes=rubric_hashes,
                expected_generations=expected_generations,
                outcome=durable_outcome,
            )
        except Exception:
            return self._goal_error(
                "engineer batch could not be reconciled", "batch_reconcile_failed")
        parent_projection: dict[str, Any] = {}
        if str(reconciled.get("status") or "") == "failed":
            stored_outcome = reconciled.get("outcome")
            if not isinstance(stored_outcome, Mapping):
                stored_outcome = {}
            stored_classification = _safe_goal_failure_classification(
                stored_outcome.get("classification"))
            if stored_classification:
                stored_classes = stored_outcome.get("classifications")
                failure_projection = {
                    "classification": stored_classification,
                    "error_code": str(
                        stored_outcome.get("error_code") or "unknown"),
                    "classifications": [
                        item for item in stored_classes
                        if _safe_goal_failure_classification(item)
                    ] if isinstance(stored_classes, (list, tuple))
                    else [stored_classification],
                }
                parent_projection = self._project_engineer_batch_failure(
                    reconciled)
        recovery_scope = "metadata_discovery_only"
        event_publish_failed = False
        try:
            self.hub.publish(
                "engineer_batch_reconciled",
                batch=reconciled,
                batch_id=reconciled["batch_id"],
                status=reconciled["status"],
                children=reconciled["children"],
                recovery_scope=recovery_scope,
                **failure_projection,
                **({"parent_projection_status":
                    parent_projection["parent_projection_status"]}
                   if "parent_projection_status" in parent_projection else {}),
                session_id=self.session_id,
            )
        except Exception:
            # SQLite reconciliation already committed.  Observability failure
            # must not turn a durable success into an API failure.
            event_publish_failed = True
        result = self._goal_result(
            True,
            batch_id=batch_id.strip(),
            recovery_scope=recovery_scope,
            reconciled=True,
            **failure_projection,
        )
        if event_publish_failed:
            result["event_publish_failed"] = True
        if parent_projection:
            result["parent_projection_status"] = parent_projection.get(
                "parent_projection_status", "failed")
            if parent_projection.get("event_publish_failed"):
                result["parent_projection_event_publish_failed"] = True
        return result

    def _auto_reconcile_engineer_batches(self, parent_run_id: str) -> None:
        """Reconcile unfinished batches owned by one parent run at shutdown."""
        if self.store is None:
            return
        parent_run_id = str(parent_run_id or "").strip()
        if not parent_run_id:
            return

        warning_published = False

        def warn() -> None:
            nonlocal warning_published
            if warning_published:
                return
            warning_published = True
            try:
                self.hub.publish(
                    "log", level="warning",
                    message="engineer batch auto reconciliation was unavailable",
                )
            except Exception:
                pass

        # Child-owned terminal markers are durable evidence. Promote them
        # before reading the bridge snapshot because the snapshot can still
        # expose the older needs_reconciliation state during shutdown.
        self._promote_engineer_terminal_markers()
        try:
            batches = self.store.list_engineer_batches(self.session_id)
        except Exception:
            warn()
            return
        if not isinstance(batches, (list, tuple)):
            warn()
            return
        for batch in batches:
            if (not isinstance(batch, Mapping)
                    or batch.get("parent_run_id") != parent_run_id
                    or batch.get("status") not in {"starting", "running"}):
                continue
            try:
                result = self._goal_reconcile_engineer_batch({
                    "action": "reconcile_engineer_batch",
                    "batch_id": batch.get("batch_id"),
                })
            except Exception:
                warn()
                continue
            if not isinstance(result, Mapping) or not result.get("ok"):
                warn()

    def _rebind_persisted_handoff_locked(self) -> None:
        """Rebind a durable handoff before a Web Goal resume.

        The Goal controller persists the new handoff atomically, while the
        long-lived Web session still holds the prior in-memory bundle. Reload
        only the handoff portion and keep the advisor-approved intent and
        engineer envelope unchanged.
        """
        bundle = self.goal_contract_bundle
        if bundle is None:
            return
        try:
            payload = json.loads(
                (self.journal_dir / "goal-state.json").read_text(encoding="utf-8")
            )
            raw_handoff = payload.get("context_handoff")
            if not isinstance(raw_handoff, Mapping):
                return
            handoff = ContextHandoff.from_persisted_dict(raw_handoff)
            if bundle.context_handoff is not None and (
                    bundle.context_handoff.handoff_id == handoff.handoff_id):
                return
            rebound = GoalContractBundle(
                bundle.intent_slice, bundle.engineer_envelope, handoff)
            self.goal_contract_bundle = rebound
            if self._goal is not None:
                self._goal["intent_hash"] = rebound.intent_hash
                self._goal["envelope_hash"] = rebound.envelope_hash
                self._goal["handoff_id"] = rebound.handoff_id
            bundle_set = self.goal_contract_bundle_set
            if bundle_set is not None:
                replaced = tuple(
                    rebound if item.engineer_envelope.task_id ==
                    bundle.engineer_envelope.task_id else item
                    for item in bundle_set.bundles
                )
                self.goal_contract_bundle_set = GoalContractBundleSet(replaced)
        except (OSError, TypeError, ValueError, KeyError):
            return

    def _validate_resume_execution_identity(self, execution: Mapping[str, Any]) -> str | None:
        """Reject a resume when persisted model identities were changed."""
        persisted_provider = str(execution.get("provider_source") or "").strip()
        if persisted_provider:
            current_provider = str(getattr(self, "_provider_source", "") or "").strip()
            if not current_provider or persisted_provider != current_provider:
                return "provider source does not match persisted Goal execution"
        persisted_profile = execution.get("prompt_profile")
        persisted_model = str(execution.get("model") or "").strip()
        if persisted_profile is not None:
            try:
                expected = PromptProfile.from_dict(persisted_profile)
            except (TypeError, ValueError, ProtocolError) as exc:
                return f"persisted advisor prompt profile is invalid: {type(exc).__name__}"
            current = self.prompt_profile
            if not isinstance(current, PromptProfile):
                return "advisor prompt profile is missing for Goal resume"
            if current.to_dict() != expected.to_dict():
                return "advisor prompt profile does not match persisted Goal execution"
            current_model = str(getattr(self.adapter, "model", "") or "").strip()
            if (not persisted_model or not current_model
                    or persisted_model != current_model):
                return "advisor model does not match persisted Goal execution"
            if expected.model_id != current_model:
                return "advisor prompt profile model does not match current adapter"

        persisted_engineer_profile = execution.get("engineer_prompt_profile")
        persisted_engineer_model = str(execution.get("engineer_model") or "").strip()
        current_goal = self._goal if isinstance(self._goal, Mapping) else {}
        bound_engineer = None
        if (current_goal.get("contract_bound")
                and self.goal_contract_bundle is not None):
            bound_engineer = self.goal_contract_bundle.engineer_envelope.prompt_profile
        if (isinstance(bound_engineer, PromptProfile)
                and persisted_engineer_profile is None
                and not persisted_engineer_model):
            return "engineer prompt profile is missing from persisted Goal execution"
        if persisted_engineer_profile is not None or persisted_engineer_model:
            bundle = self.goal_contract_bundle
            if bundle is None:
                return "engineer prompt profile requires Goal contract bundle for resume"
            try:
                expected_engineer = PromptProfile.from_dict(
                    persisted_engineer_profile)
            except (TypeError, ValueError, ProtocolError) as exc:
                return ("persisted engineer prompt profile is invalid: "
                        f"{type(exc).__name__}")
            bound_engineer = bundle.engineer_envelope.prompt_profile
            if not isinstance(bound_engineer, PromptProfile):
                return "engineer prompt profile is missing from Goal contract bundle"
            if bound_engineer.to_dict() != expected_engineer.to_dict():
                return "engineer prompt profile does not match persisted Goal execution"
            if (not persisted_engineer_model
                    or persisted_engineer_model != expected_engineer.model_id):
                return "engineer model does not match persisted Goal execution"
            handoff = bundle.context_handoff
            target_model = str(getattr(handoff, "target_model_id", "") or "").strip()
            if target_model and target_model != expected_engineer.model_id:
                return "engineer prompt profile model does not match ContextHandoff"
        return None

    def _start_durable_goal(
            self, prompt: str, *, resume: bool = False,
            adopted: bool = False,
            allow_finished: bool = False) -> tuple[bool, str]:
        """Start one Goal through the shared durable runner on a worker thread."""
        if self.store is None:
            return False, "journal disabled"
        if resume and adopted:
            return False, "resume and adopted transitions are mutually exclusive"
        with self.lock:
            if (self._closing or (self.busy and not self._handoff_transitioning)
                    or self._goal is None):
                return False, "run could not start"
            svip_guard = self._publish_goal_svip_blocked()
            if svip_guard is not None:
                return False, svip_guard[0]
            if resume or adopted:
                self._rebind_persisted_handoff_locked()
            goal = self._goal_copy_locked()
            execution = goal.get("execution") or {}
            if (resume or adopted) and isinstance(execution, Mapping):
                identity_error = self._validate_resume_execution_identity(execution)
                if identity_error is not None:
                    return False, identity_error
            budget = execution.get("budget") if isinstance(execution, dict) else {}
            if not isinstance(budget, dict):
                budget = {}
            if isinstance(self._goal.get("execution"), dict):
                self._goal["execution"]["budget_enforced"] = bool(budget)
            goal_id = str(goal.get("goal_id") or "")
            if not goal_id:
                return False, "goal id is missing"
            if bool(goal.get("contract_bound")) and self.goal_contract_bundle is None:
                return False, "contract bundle required for Goal recovery"
            if (self.goal_contract_bundle is not None
                    and goal_id != self.goal_contract_bundle.intent_slice.parent_goal_id):
                return False, "goal contract bundle goal_id mismatch"
            if self.goal_contract_bundle is not None:
                intent = self.goal_contract_bundle.intent_slice
                if (str(goal.get("objective") or "") != intent.objective
                        or str(goal.get("acceptance") or "") != intent.acceptance):
                    return False, "goal contract bundle objective or acceptance mismatch"
            if self.goal_contract_bundle is not None:
                expected_refs = {
                    "intent_hash": self.goal_contract_bundle.intent_hash,
                    "envelope_hash": self.goal_contract_bundle.envelope_hash,
                    "handoff_id": self.goal_contract_bundle.handoff_id,
                }
                if any(str(goal.get(key) or "") != value
                       for key, value in expected_refs.items()):
                    return False, "goal contract bundle binding mismatch"
                capability_error = self._goal_verifier_capability_error(
                    self._goal_capability_bundles(),
                    mode="goal" if adopted else "either",
                    selected_bundle=self.goal_contract_bundle)
                if capability_error is not None:
                    return False, str(capability_error.get("error") or "")
            spec = GoalSpec(
                goal_id=goal_id,
                objective=str(goal.get("objective") or ""),
                acceptance=str(goal.get("acceptance") or ""),
                max_tokens=budget.get("max_tokens"),
                deadline=budget.get("deadline", self.run_deadline_epoch),
                contract_bundle=self.goal_contract_bundle,
            )
            bridge = WebGoalTaskAdapter(
                self, goal_id=goal_id, prompt=prompt, budget=budget,
                first_beat=not (resume or adopted),
                contract_bundle=self.goal_contract_bundle)
            if (self.goal_contract_bundle is not None
                    and bridge.task_id != self.goal_contract_bundle.engineer_envelope.task_id):
                return False, "goal contract bundle task_id binding mismatch"
            # Each Goal beat owns a distinct cancellation event, and the
            # controller must receive the same object that session._runtime
            # hands to the model. Otherwise a compaction-triggered handoff
            # cannot stop the old request. The prior runtime may still set its
            # old event while the continuation is installed; replacing it
            # here keeps that late signal out of the new generation.
            goal_cancel_event = threading.Event()
            self.cancel_event = goal_cancel_event
            controller = GoalController(
                self.journal_dir / "goal-state.json", spec, bridge,
                cancel_event=goal_cancel_event)
            self._goal_controller = controller
            self._goal_adapter = bridge
            # Goal batches use the adapter request id as their durable parent
            # identity.  Keep it stable until the child batch monitor settles.
            parent_run_id = str(self.active_run_id or bridge.request_id).strip()
            self.active_run_id = parent_run_id
            self.busy = True

        def run_goal() -> None:
            auto_handoff = False
            try:
                result = controller.run_durable(
                    self.store,
                    session_id=self.session_id,
                    task_id=bridge.task_id,
                    request_id=bridge.request_id,
                    task_budget=budget,
                    task_deadline=spec.deadline,
                    resume=resume and not adopted,
                    allow_finished=allow_finished,
                )
                auto_handoff = (
                    result.get("status") == "paused"
                    and result.get("phase") == "context_handoff"
                    and result.get("reason") != "context_handoff_repeated_digest"
                )
                self._goal_runner_finished(result)
            except Exception as exc:
                self._goal_runner_finished({
                    "status": "failed", "reason": f"{type(exc).__name__}: {exc}",
                })
            finally:
                # The dispatcher binds children to the concrete runtime run id
                # after the Goal worker is created.  The id captured before
                # starting the worker can still be the adapter request id.
                # Use the dispatcher owner for cleanup and reconciliation so a
                # live batch is not mistaken for a foreign batch.
                dispatcher = getattr(self.subagent_bridge, "dispatcher", None)
                if dispatcher is None:
                    dispatcher = getattr(self.subagent_bridge, "_dispatcher", None)
                effective_parent_run_id = str(
                    getattr(dispatcher, "_parent_run_id", "") or "").strip()
                if not effective_parent_run_id:
                    effective_parent_run_id = parent_run_id
                keep_engineer_batch = self._has_live_engineer_batch(
                    effective_parent_run_id)
                if not keep_engineer_batch:
                    self._stop_engineer_batch_monitors(effective_parent_run_id)
                try:
                    self._auto_reconcile_engineer_batches(effective_parent_run_id)
                except Exception:
                    pass
                try:
                    if not self._has_live_engineer_batch(
                            effective_parent_run_id):
                        self._flush_engineer_batch_failure_projections(
                            effective_parent_run_id)
                except Exception:
                    pass
                self._finish_engineer_batch_parent_if_idle(
                    effective_parent_run_id, self.subagent_bridge)
                with self.lock:
                    self._restore_runtime_tool_specs()
                    self._run_started = 0.0
                    self._active_runtime_adapter = None
                    self.active_run_id = ""
                    if auto_handoff:
                        self._handoff_transitioning = True
                        # Keep busy=True until _start_durable_goal has
                        # installed the continuation thread.
                        self._publish_goal_state()
                    else:
                        # Persist the final projection while the worker is
                        # still observable as busy.  Expose idle only after
                        # the projection reflects the durable Goal snapshot,
                        # so callers polling ``busy`` cannot read stale JSON.
                        self._persist_goal_locked()
                        self.busy = False
                        self._publish_goal_state()
                if not auto_handoff:
                    try:
                        self._flush_engineer_batch_failure_projections(
                            effective_parent_run_id)
                    except Exception:
                        pass
                if auto_handoff:
                    self._resume_context_handoff(
                        "继续当前Goal接管闭环。只执行已授权的下一步并返回证据。"
                    )
                    with self.lock:
                        if self.thread is threading.current_thread():
                            self.busy = False
                        self._handoff_transitioning = False
                        self._publish_goal_state()

        with self.lock:
            if self._closing:
                self.busy = False
                return False, "session is closing"
            self.thread = threading.Thread(
                target=run_goal, name="oi-web-goal", daemon=True)
            self.thread.start()
        return True, ""

    def _resume_context_handoff(self, prompt: str) -> None:
        """Start the target-model beat after a persisted handoff boundary."""
        with self.lock:
            if self._closing or self._goal is None:
                return
        svip_guard = self._publish_goal_svip_blocked()
        if svip_guard is not None:
            error, error_code = svip_guard
            with self.lock:
                if self._goal is None:
                    return
                self._goal.update(
                    status="paused", phase="context_handoff",
                    next_action="resume", can_resume=True,
                    reason=f"{error_code}: {error}"[:200])
            self._publish_goal_state()
            return
        accepted, error = self._start_durable_goal(prompt, resume=True)
        with self.lock:
            if self._goal is None:
                return
            if accepted:
                self._goal.update(
                    status="running", phase="context_handoff",
                    next_action="model_run", can_resume=False, reason="")
            else:
                self._goal.update(
                    status="paused", phase="context_handoff",
                    next_action="resume", can_resume=True,
                    reason=f"automatic handoff resume refused: {error}"[:200])
        self._publish_goal_state()

    def _goal_runner_finished(self, result: Mapping[str, Any]) -> None:
        status = str(result.get("status") or "failed")
        result_phase = str(result.get("phase") or "").strip()
        result_next_action = str(result.get("next_action") or "").strip()
        reason = str(result.get("reason") or status)[:200]
        pending_batch = None
        with self.lock:
            if self._pending_engineer_batch is not None:
                pending_batch = self._pending_engineer_batch
                self._pending_engineer_batch = None
        if pending_batch is not None:
            try:
                self.hub.publish(
                    "engineer_batch_queue_result",
                    queued=False, ok=False,
                    error_code="parent_run_finished",
                    reason="parent Goal ended before dispatcher binding",
                    session_id=self.session_id,
                )
            except Exception:
                pass
        classification = str(result.get("classification") or "").strip()
        route_action = str(result.get("route_action") or "").strip()
        failure_classification = _safe_goal_failure_classification(
            result.get("failure_classification"))
        if not classification:
            if reason in _SAFE_GOAL_CLASSIFICATIONS:
                classification = reason
            elif failure_classification in _SAFE_GOAL_CLASSIFICATIONS:
                classification = failure_classification
        if not failure_classification:
            failure_classification = _safe_goal_failure_classification(
                classification)
        if not route_action and result_next_action in _SAFE_GOAL_ROUTE_ACTIONS:
            route_action = result_next_action
        # A classified provider/model safety outcome owns its route contract.
        # Do not let stale or adversarial runner fields turn a refusal/filter
        # into review_or_retry (or another phase/action combination).
        safe_error_route = _SAFE_ERROR_ROUTES.get(classification)
        if safe_error_route is not None:
            result_phase, route_action = safe_error_route
            result_next_action = route_action
            status = "paused"
        repeated_context_handoff = (
            status == "paused"
            and reason == "context_handoff_repeated_digest"
            and safe_error_route is None
            and route_action not in _SAFE_GOAL_ROUTE_ACTIONS
        )
        safe_pause = status == "paused" and (
            result_phase in _SAFE_GOAL_PAUSE_PHASES
            or classification in _SAFE_GOAL_CLASSIFICATIONS
            or route_action in _SAFE_GOAL_ROUTE_ACTIONS
        )
        if repeated_context_handoff:
            goal_status, phase, next_action, can_resume = (
                "paused", "context_handoff", "replan", True,
            )
        elif safe_pause:
            fallback_phase = (
                "incomplete"
                if classification == "INCOMPLETE_REASONING"
                or route_action == "review_or_retry"
                else "authorization"
                if classification == "MISSING_AUTHORIZATION"
                or route_action == "request_authorization"
                else "clarification"
                if classification == "AMBIGUOUS_REQUEST"
                or route_action == "request_clarification"
                else "capability"
                if classification == "CAPABILITY_GAP"
                or route_action == "resolve_capability_gap"
                else "safety"
            )
            goal_status, phase, next_action, can_resume = (
                "paused", result_phase or fallback_phase,
                result_next_action or route_action or "verify", True,
            )
        else:
            mapping = {
                "paused": ("paused", "verification", "verify", True),
                "waiting_approval": ("waiting_approval", "approval", "approve_or_reject", True),
                "needs_reconciliation": ("needs_reconciliation", "reconciliation", "reconcile", True),
                "budget_exhausted": ("budget_exceeded", "budget", "revise_budget", True),
                "cancelled": ("cancelled", "stopped", "", False),
                "completed": ("completed", "done", "", False),
            }
            goal_status, phase, next_action, can_resume = mapping.get(
                status, ("failed", "error", "recover", True))
        if status == "needs_reconciliation" and reason in _GOAL_BUDGET_GATE_REASONS:
            can_resume = False
        current_run_id = str(result.get("run_id") or "")
        if not current_run_id:
            current_run_id = str(getattr(self._goal_adapter, "_last_run_id", "") or "")
        if not current_run_id:
            current_run_id = str(getattr(self, "active_run_id", "") or "")
        with self.lock:
            if self._goal is None:
                return
            last_run = self.last_run if isinstance(self.last_run, Mapping) else {}
            usage = (
                self._goal_usage_projection(self._goal.get("execution"), last_run)
                if current_run_id and last_run.get("run_id") == current_run_id else None
            )
            if current_run_id:
                self._goal["run_id"] = current_run_id
            if usage is not None:
                execution = self._goal.get("execution")
                if not isinstance(execution, dict):
                    execution = {}
                self._goal["execution"] = {**execution, "usage": usage}
            self._goal.update(
                status=goal_status, phase=phase, next_action=next_action,
                reason=reason, can_resume=can_resume,
                failure_classification=failure_classification,
                beat_count=int(result.get("beat_count") or self._goal.get("beat_count") or 0),
                checkpoint_ref=str(result.get("checkpoint_ref") or self._goal.get("checkpoint_ref") or ""),
                evidence_refs=[str(item) for item in result.get("evidence_refs") or []],
                task_id=str(result.get("task_id") or self._goal.get("task_id") or ""),
                task_status=str(result.get("task_status") or self._goal.get("task_status") or ""),
                task_generation=(
                    int(result["generation"]) if type(result.get("generation")) is int
                    and result["generation"] >= 1 else self._goal.get("task_generation")
                ),
                run_id=current_run_id or str(self._goal.get("run_id") or ""),
            )
            try:
                durable = json.loads((self.journal_dir / "goal-state.json").read_text(
                    encoding="utf-8"))
                parsed_state = None
                try:
                    parsed_state = GoalState.from_dict(durable)
                except (TypeError, ValueError):
                    pass
                controller = self._goal_controller
                handoff_confirmed = False
                if (
                        isinstance(controller, GoalController)
                        and isinstance(controller.contract_bundle, GoalContractBundle)
                        and isinstance(parsed_state, GoalState)
                        and isinstance(durable, dict)
                        and "context_handoff" in durable
                        and "handoff_confirmation_sha256" in durable
                        and parsed_state.context_handoff is not None
                        and parsed_state.handoff_confirmed
                        and bool(parsed_state.handoff_confirmation_sha256)
                        and all(getattr(parsed_state, key)
                                for key in ("intent_hash", "envelope_hash", "handoff_id"))
                ):
                    try:
                        controller._validate_state_contract(
                            parsed_state, source="durable goal-state projection")
                    except (TypeError, ValueError):
                        pass
                    else:
                        handoff_confirmed = True
                self._goal["handoff_confirmed"] = handoff_confirmed
                if handoff_confirmed:
                    for key in ("intent_hash", "envelope_hash", "handoff_id"):
                        self._goal[key] = getattr(parsed_state, key)
                grade = self._safe_goal_grade(
                    durable.get("last_grade") if isinstance(durable, dict) else None)
                if grade is not None:
                    self._goal["last_grade"] = grade
            except (OSError, TypeError, ValueError):
                self._goal["handoff_confirmed"] = False
                pass
            if status == "needs_reconciliation":
                self._goal["execution"] = {
                    **(self._goal.get("execution") or {}),
                    "budget_enforced": bool(self._goal.get("execution", {}).get(
                        "budget_enforced", False)),
                }
        # A conditional Goal commit can finish in the durable journal while
        # the worker returns a reconciliation result after a transient
        # projection write failure.  Reuse the existing reconciliation gate
        # so an authoritative completed snapshot repairs the Web projection,
        # while genuine non-terminal reconciliation states remain untouched.
        if status == "needs_reconciliation":
            self._reconcile_goal_projection()
        goal_snapshot = self.goal_snapshot().get("goal")
        published_usage = (
            goal_snapshot.get("execution", {}).get("usage")
            if isinstance(goal_snapshot, dict)
            and isinstance(goal_snapshot.get("execution"), dict) else None
        )
        try:
            self.hub.publish("goal_runner_result", result={
                "status": status, "reason": reason,
                "phase": phase, "next_action": next_action,
                "classification": classification, "route_action": route_action,
                "task_id": result.get("task_id"),
                "task_status": result.get("task_status"),
                "usage": published_usage,
            }, goal=goal_snapshot, session_id=self.session_id)
        except Exception as exc:
            # 运行结果和Goal终态已经完成收敛。事件只负责观测，不能再次制造运行失败。
            with self.lock:
                if self._goal is not None:
                    execution = self._goal.get("execution")
                    if not isinstance(execution, dict):
                        execution = {}
                        self._goal["execution"] = execution
                    execution.update(
                        event_publish_failed=True,
                        event_kind="goal_runner_result",
                        event_publish_error=str(exc)[:200],
                    )
                    self._persist_goal_locked()

    @staticmethod
    def _goal_evidence_refs(value: Any) -> list[str] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)) or len(value) > 32:
            return []
        refs = []
        for item in value:
            text = str(item).strip()
            if not text or len(text) > 512:
                return []
            refs.append(text)
        return refs

    def _goal_checkpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
        checkpoint_ref = str(payload.get("checkpoint_ref") or "").strip()
        if not checkpoint_ref:
            return self._goal_error("checkpoint_ref is required", "missing_fields")
        evidence_refs = self._goal_evidence_refs(payload.get("evidence_refs"))
        if evidence_refs == [] and payload.get("evidence_refs") not in (None, []):
            return self._goal_error("evidence_refs must contain at most 32 short strings",
                                    "invalid_evidence_refs")
        with self.lock:
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            self._goal["checkpoint_ref"] = checkpoint_ref
            if evidence_refs is not None:
                self._goal["evidence_refs"] = evidence_refs
            self._goal["phase"] = "checkpointed"
            self._goal["next_action"] = "resume"
            self._goal["can_resume"] = not self.busy
            goal = self._goal_copy_locked()
        event_publish_error = ""
        try:
            self.hub.publish("goal_checkpoint", checkpoint_ref=checkpoint_ref,
                             evidence_refs=list(goal["evidence_refs"]), goal=goal,
                             session_id=self.session_id)
        except Exception as exc:
            # 检查点已经写入内存状态。事件只负责观测，不能阻断后续状态落盘。
            event_publish_error = str(exc)[:200]
            with self.lock:
                if self._goal is not None:
                    execution = self._goal.get("execution")
                    if not isinstance(execution, dict):
                        execution = {}
                        self._goal["execution"] = execution
                    execution.update(
                        event_publish_failed=True,
                        event_kind="goal_checkpoint",
                        event_publish_error=event_publish_error,
                    )
        self._publish_goal_state()
        return self._goal_result(True, checkpoint_ref=checkpoint_ref,
                                 evidence_refs=list(goal["evidence_refs"]),
                                 event_publish_failed=bool(event_publish_error),
                                 event_publish_error=event_publish_error)

    def _goal_replan_resume_refused(
            self, error: Mapping[str, Any]) -> dict[str, Any]:
        message = str(error.get("error") or "replan adoption refused")
        code = str(error.get("error_code") or "replan_adoption_refused")
        active = False
        with self.lock:
            active = bool(self.busy)
            if self._goal is not None and not active:
                self._goal.update(
                    status="paused", next_action="resume",
                    reason=message[:200], can_resume=True,
                )
        self._publish_goal_state()
        return self._goal_result(
            False,
            error="a run is active" if active else message,
            error_code="busy" if active else code,
            adopted=False,
        )

    def _start_adopted_replan_resume(
            self, owner: str, prompt: str,
            prepared: Mapping[str, Any],
    ) -> dict[str, Any]:
        state = prepared["state"]
        fresh = bool(prepared["fresh"])
        record = prepared["record"]
        terminal_status = (
            state.status if state.status in {
                "completed", "cancelled", "failed", "deadline",
                "budget_exhausted",
            } else ""
        )
        with self.lock:
            if self.busy or self._goal is None:
                return self._goal_error(
                    "Goal state changed during replan adoption",
                    "replan_state_changed")
            if terminal_status:
                goal = self._goal_copy_locked()
            else:
                generation = max(
                    int(self._goal.get("generation") or 0),
                    int(self.goal_contract_bundle.intent_slice.generation),
                )
                handoff = self.goal_contract_bundle.context_handoff
                phase = (
                    "context_handoff"
                    if handoff is not None and not state.handoff_confirmed
                    else "resume"
                )
                self._goal["generation"] = generation
                self._goal["owner"] = owner
                self._goal["phase"] = phase
                self._goal["next_action"] = "continue"
                self._goal["status"] = "resuming"
                self._goal["can_resume"] = False
                goal = self._goal_copy_locked()
                run_id = self.active_run_id
        if terminal_status:
            self._publish_goal_state()
            return self._goal_result(
                True, adopted=False, resumed=False, reconciled=True,
                task_id=prepared["task"]["task_id"],
                task_generation=prepared["task"]["generation"],
                proposal=self._proposal_metadata(record),
                recovery={
                    "kind": "replan_terminal",
                    "status": terminal_status,
                },
            )
        event_publish_error = ""
        try:
            self.hub.publish(
                "model_resume", generation=generation, owner=owner,
                run_id=run_id, goal=goal, session_id=self.session_id)
        except Exception as exc:
            event_publish_error = str(exc)[:200]
            with self.lock:
                if self._goal is not None:
                    execution = self._goal.get("execution")
                    if not isinstance(execution, dict):
                        execution = {}
                        self._goal["execution"] = execution
                    execution.update(
                        event_publish_failed=True,
                        event_kind="model_resume",
                        event_publish_error=event_publish_error,
                    )
        try:
            accepted, error = self._start_durable_goal(
                prompt, resume=not fresh, adopted=fresh,
            )
        except SkillSelectionError as exc:
            accepted = False
            error = str(exc)
        if not accepted:
            active = False
            with self.lock:
                active = bool(self.busy)
                if self._goal is not None and not active:
                    self._goal.update(
                        status="paused", next_action="resume",
                        reason="resume refused", can_resume=True)
            self._publish_goal_state()
            return self._goal_result(
                False,
                error="a run is active" if active else error,
                error_code="busy" if active else "start_refused",
                adopted=False,
                event_publish_failed=bool(event_publish_error),
                event_publish_error=event_publish_error)
        with self.lock:
            if self._goal is not None and self.busy:
                self._goal.update(
                    status="running", phase=phase,
                    next_action="model_run", can_resume=False, reason="")
        self._publish_goal_state()
        return self._goal_result(
            True, adopted=fresh, resumed=True, prompt=prompt,
            task_id=prepared["task"]["task_id"],
            task_generation=prepared["task"]["generation"],
            proposal=self._proposal_metadata(record),
            replan_reconciled=not fresh,
            event_publish_failed=bool(event_publish_error),
            event_publish_error=event_publish_error)

    def _goal_control(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        blocked = self._contract_bundle_missing_error()
        if blocked is not None:
            return blocked
        message = str(payload.get("message") or "").strip()
        owner = str(payload.get("owner") or "model").strip() or "model"
        with self.lock:
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            goal_before = dict(self._goal)
            busy = bool(self.busy)
            if (action == "resume" and not busy
                    and str(goal_before.get("status") or "")
                    in _GOAL_TERMINAL_STATUSES):
                approved_replan, _blocked_replan = (
                    self._approved_replan_record())
                resumable_failure = (
                    str(goal_before.get("failure_classification") or "")
                    in _REPLAN_RESUMABLE_FAILURES)
                if approved_replan is None or not resumable_failure:
                    return self._goal_error(
                        "terminal Goal cannot resume", "invalid_goal_state")
            prompt = message
            if action == "resume" and not busy:
                prompt = message or str(self._goal.get("objective") or "").strip()
                if not prompt:
                    return self._goal_error("message or objective is required",
                                            "missing_fields")
                svip_guard = self._publish_goal_svip_blocked()
                if svip_guard is not None:
                    error, error_code = svip_guard
                    return self._goal_result(
                        False, error=error, error_code=error_code)
        if action == "resume" and not busy:
            record, blocked_replan = self._approved_replan_record()
            if blocked_replan is not None:
                return self._goal_replan_resume_refused(blocked_replan)
            if record is not None:
                prepared, error = self._prepare_approved_replan_resume(
                    record, goal_before)
                if error is not None or prepared is None:
                    return self._goal_replan_resume_refused(
                        error or self._goal_error(
                            "replan adoption failed", "replan_adoption_refused"))
                return self._start_adopted_replan_resume(
                    owner, prompt, prepared)
        if (action == "resume" and not busy
                and isinstance(self.goal_contract_bundle, GoalContractBundle)):
            capability_error = self._goal_verifier_capability_error(
                self._goal_capability_bundles(), mode="either",
                selected_bundle=self.goal_contract_bundle)
            if capability_error is not None:
                return capability_error
        with self.lock:
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            if bool(self.busy) != busy:
                return self._goal_error(
                    "Goal state changed during resume", "resume_state_changed")
            generation = int(self._goal.get("generation") or 0) + 1
            self._goal["generation"] = generation
            self._goal["owner"] = owner
            self._goal["phase"] = "takeover" if action == "takeover" else "resume"
            self._goal["next_action"] = "continue"
            self._goal["status"] = "taken_over" if action == "takeover" else (
                "running" if busy else "resuming")
            self._goal["can_resume"] = not busy
            goal = self._goal_copy_locked()
            run_id = self.active_run_id
        event_kind = "model_takeover" if action == "takeover" else "model_resume"
        event_publish_error = ""
        try:
            self.hub.publish(event_kind, generation=generation, owner=owner,
                             run_id=run_id, goal=goal, session_id=self.session_id)
        except Exception as exc:
            # 控制状态已经更新。事件只负责观测，不能阻断转向或恢复启动。
            event_publish_error = str(exc)[:200]
            with self.lock:
                if self._goal is not None:
                    execution = self._goal.get("execution")
                    if not isinstance(execution, dict):
                        execution = {}
                        self._goal["execution"] = execution
                    execution.update(
                        event_publish_failed=True,
                        event_kind=event_kind,
                        event_publish_error=event_publish_error,
                    )
        if busy:
            if message:
                steer = self.add_steer(message)
                if not steer.get("ok"):
                    return self._goal_result(False, error=steer.get("error") or "steer failed",
                                             error_code="steer_failed",
                                             event_publish_failed=bool(event_publish_error),
                                             event_publish_error=event_publish_error)
            self._publish_goal_state()
            return self._goal_result(
                True, steered=bool(message),
                event_publish_failed=bool(event_publish_error),
                event_publish_error=event_publish_error)
        if action != "resume":
            self._publish_goal_state()
            return self._goal_result(
                True, resumed=False,
                event_publish_failed=bool(event_publish_error),
                event_publish_error=event_publish_error)
        try:
            accepted, error = self._start_durable_goal(prompt, resume=True)
        except SkillSelectionError as exc:
            accepted = False
            error = str(exc)
        if not accepted:
            with self.lock:
                if self._goal is not None:
                    self._goal.update(status="paused", next_action="resume",
                                      reason="resume refused", can_resume=True)
            self._publish_goal_state()
            return self._goal_result(
                False, error=error, error_code="start_refused",
                event_publish_failed=bool(event_publish_error),
                event_publish_error=event_publish_error)
        with self.lock:
            if self._goal is not None:
                self._goal.update(status="running", phase="resume",
                                  next_action="model_run", can_resume=False,
                                  reason="")
        self._publish_goal_state()
        return self._goal_result(
            True, resumed=True, prompt=prompt,
            event_publish_failed=bool(event_publish_error),
            event_publish_error=event_publish_error)

    def _recover_multi_bundle_goal_snapshot(
            self, owner: str) -> dict[str, Any] | None:
        outcome = self._reconcile_multi_bundle_engineer_goal(
            reconcile_waiting=True)
        if outcome == "completed":
            result = self._goal_result(
                True,
                resumed=False,
                reconciled=True,
                recovery={
                    "kind": "sqlite_goal_snapshot",
                    "status": "completed",
                },
            )
            self._publish_goal_recovery_result(result)
            return result
        if outcome == "paused":
            result = self._goal_result(
                False,
                error="multi-bundle Goal evidence is not complete",
                error_code="engineer_batch_verification_incomplete",
                reconciled=True,
                recovery={
                    "kind": "multi_bundle_completion",
                    "status": "paused",
                },
            )
            self._publish_goal_recovery_result(result)
            return result
        with self.lock:
            current = self._goal_copy_locked()
        if (isinstance(current, Mapping)
                and str(current.get("status") or "") == "completed"):
            result = self._goal_result(
                False,
                error="multi-bundle Goal evidence is unavailable",
                error_code="engineer_batch_verification_incomplete",
            )
            self._publish_goal_recovery_result(result)
            return result
        return None

    def _recover_completed_goal_snapshot(self, owner: str) -> dict[str, Any] | None:
        """Repair a stale Web projection from a completed SQLite Goal snapshot.

        A process can die after the SQLite task/snapshot transaction commits but
        before ``goal.json`` is refreshed.  In that window recovery must repair
        the projection and stop.  Starting another generation would repeat the
        already committed work.
        """
        if self.store is None:
            return None
        with self.lock:
            current = self._goal_copy_locked()
            bundle = self.goal_contract_bundle
        if not isinstance(current, dict) or not current.get("goal_id"):
            return None
        if _bound_multi_bundle_set(self) is not None:
            return self._recover_multi_bundle_goal_snapshot(owner)
        if str(current.get("status") or "") == "completed":
            result = self._goal_result(
                True, resumed=False, reconciled=True,
                recovery={"kind": "already_completed", "status": "completed"},
            )
            self._publish_goal_recovery_result(result)
            return result
        envelope = getattr(bundle, "engineer_envelope", None)
        task_id = str(current.get("task_id") or "").strip()
        if not task_id and envelope is not None:
            task_id = str(getattr(envelope, "task_id", "") or "").strip()
        if not task_id:
            return None
        try:
            task = self.store.get_task(task_id)
            snapshot = self.store.get_goal_snapshot(task_id)
        except Exception:
            return None
        if not isinstance(task, Mapping) or not isinstance(snapshot, Mapping):
            return None
        state = snapshot.get("state")
        if not isinstance(state, Mapping):
            return None
        if (state.get("goal_id") != current.get("goal_id")
                or state.get("status") != "completed"
                or state.get("task_id") != task_id
                or task.get("task_id") != task_id
                or task.get("status") != "completed"):
            return None
        generation = state.get("task_generation")
        if (type(generation) is not int or generation < 1
                or generation != task.get("generation")):
            return None
        revision = state.get("revision")
        if (type(revision) is not int or revision < 0
                or snapshot.get("revision") != revision):
            return None
        for field in ("intent_hash", "envelope_hash", "handoff_id"):
            expected = str(current.get(field) or "")
            if bundle is not None and field == "intent_hash":
                expected = bundle.intent_hash
            elif bundle is not None and field == "envelope_hash":
                expected = bundle.envelope_hash
            elif bundle is not None and field == "handoff_id":
                expected = bundle.handoff_id
            if expected and state.get(field) != expected:
                return None
        grade = self._safe_goal_grade(state.get("last_grade"))
        if (not isinstance(grade, dict)
                or grade.get("status") != "accepted"
                or grade.get("task_id") != task_id
                or grade.get("goal_id") != current.get("goal_id")):
            return None
        with self.lock:
            if (self._goal is None
                    or self._goal.get("goal_id") != current.get("goal_id")):
                return None
            for field in (
                    "objective", "acceptance", "phase", "next_action",
                    "beat_count", "checkpoint_ref", "evidence_refs",
                    "reason", "task_id", "task_status", "task_generation",
                    "intent_hash", "envelope_hash", "handoff_id", "last_grade"):
                if field in state:
                    self._goal[field] = state[field]
            self._goal["task_status"] = str(task.get("status") or "")
            self._goal.update(
                status="completed", phase="done", next_action="",
                reason="verified", can_resume=False, owner=owner,
            )
            self._persist_goal_locked()
        self._publish_goal_state()
        result = self._goal_result(
            True,
            resumed=False,
            reconciled=True,
            recovery={"kind": "sqlite_goal_snapshot", "status": "completed"},
        )
        self._publish_goal_recovery_result(result)
        return result

    def _goal_continue_after_reconciliation(
            self, payload: dict[str, Any]) -> dict[str, Any]:
        """Arm one reconciled Goal for an explicit, later recovery run.

        Tool-level reconciliation is deliberately insufficient to resume a
        Goal.  This action requires the pending task-start binding, an empty
        unknown-operation set, and an explicit human confirmation.  It only
        moves the task back to ``queued`` and leaves model execution to a
        subsequent ``recover`` action.
        """
        blocked = self._contract_bundle_missing_error()
        if blocked is not None:
            return blocked
        if payload.get("confirmed") is not True:
            return self._goal_error(
                "confirmed=true is required", "reconciliation_confirmation_required")
        evidence = str(payload.get("evidence") or "").strip()
        if not evidence:
            return self._goal_error(
                "non-empty evidence is required", "reconciliation_evidence_required")
        budget_confirmed = payload.get("budget_confirmed") is True
        with self.lock:
            goal = self._goal_copy_locked()
            bundle = self.goal_contract_bundle
        if not isinstance(goal, dict) or not isinstance(bundle, GoalContractBundle):
            return self._goal_error("Goal contract bundle is required",
                                    "contract_bundle_required")
        if budget_confirmed:
            execution = goal.get("execution")
            budget = execution.get("budget") if isinstance(execution, Mapping) else None
            if (not isinstance(budget, Mapping)
                    or not any(type(budget.get(name)) is int and budget.get(name) > 0
                               for name in ("max_tokens", "max_attempts"))):
                return self._goal_error(
                    "an existing finite Goal budget is required",
                    "budget_confirmation_required")
        if goal.get("status") != "needs_reconciliation":
            return self._goal_error(
                "Goal is not waiting for reconciliation", "invalid_goal_state")
        try:
            raw = json.loads(
                (self.journal_dir / "goal-state.json").read_text(encoding="utf-8"))
            state = GoalState.from_dict(raw)
        except (OSError, TypeError, ValueError) as exc:
            return self._goal_error(
                f"Goal state is unavailable: {type(exc).__name__}",
                "goal_state_unavailable")
        pending = state.pending_task_start
        envelope = bundle.engineer_envelope
        budget_gate_reconciliation = (
            pending is None
            and state.status == "needs_reconciliation"
            and state.reason in _GOAL_BUDGET_GATE_REASONS
            and state.pending_task_commit is None
            and state.failure_classification == ""
        )
        if budget_gate_reconciliation:
            if not budget_confirmed:
                return self._goal_error(
                    "budget_confirmed=true is required for a budget gate",
                    "budget_confirmation_required")
            task_id = str(
                goal.get("task_id") or state.task_id or envelope.task_id
            ).strip()
            generation = state.task_generation
            if type(generation) is not int:
                generation = goal.get("task_generation")
            if (task_id != envelope.task_id
                    or state.task_id != task_id
                    or generation != envelope.generation
                    or state.goal_id != goal.get("goal_id")
                    or state.intent_hash != bundle.intent_hash
                    or state.envelope_hash != bundle.envelope_hash
                    or state.handoff_id != bundle.handoff_id
                    or (goal.get("task_id")
                        and goal.get("task_id") != task_id)
                    or (type(goal.get("task_generation")) is int
                        and goal.get("task_generation") != generation)):
                return self._goal_error(
                    "budget gate binding does not match the Goal contract",
                    "reconciliation_binding_mismatch")
        else:
            task_id = str(goal.get("task_id") or pending.get("task_id")
                          if isinstance(pending, Mapping) else "").strip()
            if not task_id:
                task_id = envelope.task_id
            generation = (
                pending.get("generation")
                if isinstance(pending, Mapping) else None
            )
            if type(generation) is not int:
                generation = goal.get("task_generation")
            if (not isinstance(pending, Mapping)
                    or pending.get("task_id") != task_id
                    or pending.get("generation") != generation
                    or task_id != envelope.task_id
                    or generation != envelope.generation
                    or state.goal_id != goal.get("goal_id")
                    or state.intent_hash != bundle.intent_hash
                    or state.envelope_hash != bundle.envelope_hash
                    or state.handoff_id != bundle.handoff_id):
                return self._goal_error(
                    "pending task binding does not match the Goal contract",
                    "reconciliation_binding_mismatch")
        try:
            task = self.store.get_task(task_id)
            operations = self.store.list_reconciliation_operations(self.session_id)
            batches = self._engineer_batches_projection(fail_closed=True)
        except Exception as exc:
            return self._goal_error(
                f"reconciliation metadata unavailable: {type(exc).__name__}",
                "reconciliation_metadata_unavailable")
        allowed_task_statuses = (
            {"needs_reconciliation", "queued", "running"}
            if budget_gate_reconciliation
            else {"needs_reconciliation", "queued"}
        )
        if not isinstance(task, Mapping) or (
                task.get("status") not in allowed_task_statuses
                or task.get("generation") != generation
                or (budget_gate_reconciliation
                    and str(task.get("checkpoint_ref") or "")
                    != str(state.checkpoint_ref or ""))):
            return self._goal_error(
                "task is not conditionally reconcilable", "reconciliation_task_mismatch")
        if operations:
            return self._goal_error(
                "unknown tool operations remain", "reconciliation_operations_pending")
        if any(
                isinstance(batch, Mapping)
                and (batch.get("status") == "recovery_required"
                     or any(isinstance(child, Mapping)
                            and child.get("status") in {
                                "needs_reconciliation", "timed_out", "killed",
                            }
                            for child in (batch.get("children") or ())))
                for batch in batches):
            return self._goal_error(
                "engineer batch recovery is still required",
                "engineer_batch_recovery_required")
        capability_error = self._goal_verifier_capability_error(
            self._goal_capability_bundles(bundle),
            mode="either", selected_bundle=bundle)
        if capability_error is not None:
            return capability_error
        state.status = "paused"
        state.phase = "recovery"
        state.next_action = "recover"
        state.reason = "manual_reconciliation_confirmed"
        state.revision += 1
        marker = "manual_reconciliation:" + hashlib.sha256(
            evidence.encode("utf-8")).hexdigest()
        state.evidence_refs = tuple(sorted(set(state.evidence_refs + (marker,))))
        state.pending_task_start = None
        commit = getattr(self.store, "commit_task_turn_with_goal_snapshot", None)
        if not callable(commit):
            return self._goal_error(
                "conditional Goal snapshot commit is unavailable",
                "reconciliation_commit_unavailable")
        try:
            commit_checkpoint_ref = (
                str(task.get("checkpoint_ref") or "")
                if budget_gate_reconciliation
                else pending["checkpoint_ref"]
            )
            committed = commit(
                task_id, generation, "queued", commit_checkpoint_ref,
                state.to_dict(),
            )
        except Exception as exc:
            return self._goal_error(
                f"reconciliation commit failed: {type(exc).__name__}",
                "reconciliation_commit_failed")
        if not committed:
            return self._goal_error(
                "task generation changed during reconciliation",
                "reconciliation_commit_conflict")
        controller = GoalController(
            self.journal_dir / "goal-state.json",
            GoalSpec(goal_id=goal.get("goal_id"), objective=goal.get("objective"),
                     acceptance=goal.get("acceptance"), contract_bundle=bundle),
            self._goal_adapter or WebGoalTaskAdapter(
                self, goal_id=goal.get("goal_id"), prompt=goal.get("objective"),
                contract_bundle=bundle),
            cancel_event=self.cancel_event,
        )
        controller._state = state
        try:
            controller._write_state()
        except Exception:
            return self._goal_error(
                "Goal projection write failed after conditional commit",
                "reconciliation_projection_failed")
        with self.lock:
            if self._goal is not None:
                for field in ("status", "phase", "next_action", "reason",
                              "evidence_refs", "task_id", "task_generation",
                              "task_status"):
                    if field == "task_status":
                        self._goal[field] = "queued"
                    elif hasattr(state, field):
                        self._goal[field] = getattr(state, field)
                self._goal["status"] = "paused"
                self._goal["can_resume"] = True
                self._persist_goal_locked()
        if budget_confirmed:
            prompt = str(goal.get("objective") or "").strip()
            accepted, error = self._start_durable_goal(prompt, resume=False)
            with self.lock:
                if self._goal is not None:
                    if accepted:
                        self._goal.update(
                            status="running", phase="recovery",
                            next_action="model_run", reason="",
                            can_resume=False)
                    else:
                        self._goal.update(
                            status="paused", phase="recovery",
                            next_action="recover",
                            reason=str(error or "resume refused")[:200],
                            can_resume=True)
            self._publish_goal_state()
            return self._goal_result(
                bool(accepted), resumed=bool(accepted),
                budget_reconfirmed=True,
                ready_for_recovery=not accepted,
                error="" if accepted else (error or "resume refused"),
                error_code="" if accepted else "start_refused",
                recovery={"kind": "manual_goal_reconciliation",
                          "status": "running" if accepted else "paused"},
            )
        result = self._goal_result(
            True, ready_for_recovery=True, reconciled=True,
            recovery={"kind": "manual_goal_reconciliation", "status": "paused"},
        )
        self._publish_goal_state()
        self._publish_goal_recovery_result(result)
        return result

    def _goal_recover(self, payload: dict[str, Any]) -> dict[str, Any]:
        blocked = self._contract_bundle_missing_error()
        if blocked is not None:
            return blocked
        owner = str(payload.get("owner") or "recovery").strip() or "recovery"
        with self.lock:
            initial_goal = self._goal_copy_locked()
            initial_bundle = self.goal_contract_bundle
        deferred_capability_error = None
        if (isinstance(initial_goal, Mapping)
                and str(initial_goal.get("status") or "")
                in _GOAL_RECOVERY_RUNNER_STATUSES
                and initial_goal.get("contract_bound")
                and isinstance(initial_bundle, GoalContractBundle)):
            deferred_capability_error = self._goal_verifier_capability_error(
                self._goal_capability_bundles(initial_bundle),
                mode="either",
                selected_bundle=initial_bundle)
        if deferred_capability_error is None:
            self._promote_engineer_terminal_markers()
            try:
                projected_failures = (
                    self._flush_engineer_batch_failure_projections(
                        goal_id=str(initial_goal.get("goal_id") or "")
                        if isinstance(initial_goal, Mapping) else "")
                )
            except Exception:
                projected_failures = 0
            if projected_failures:
                with self.lock:
                    projected_goal = self._goal_copy_locked()
                recovery_status = (
                    str(projected_goal.get("status") or "paused")
                    if isinstance(projected_goal, Mapping) else "paused"
                )
                result = self._goal_result(
                    True, resumed=False, reconciled=True,
                    recovery={
                        "kind": "engineer_batch_failure",
                        "status": recovery_status,
                    },
                )
                self._publish_goal_recovery_result(result)
                return result

        def has_valid_receipts(batch: Mapping[str, Any]) -> bool:
            """Accept recovery only when every persisted child has an OI receipt."""
            batch_id = batch.get("batch_id")
            goal_id = batch.get("goal_id")
            children = batch.get("children")
            if (not isinstance(batch_id, str) or not batch_id.strip()
                    or not isinstance(goal_id, str) or not goal_id.strip()
                    or not isinstance(children, (list, tuple)) or not children):
                return False
            for child in children:
                if not isinstance(child, Mapping):
                    return False
                grade = child.get("grade")
                if grade is not None and not isinstance(grade, Mapping):
                    return False
                evidence_refs = (
                    grade.get("evidence_refs", ())
                    if isinstance(grade, Mapping) else ())
                if not isinstance(evidence_refs, (list, tuple)):
                    return False
                receipt_data = {
                    "batch_id": batch_id,
                    "child_id": child.get("child_id"),
                    "goal_id": goal_id,
                    "generation": child.get("generation"),
                    "task_id": child.get("task_id"),
                    "envelope_hash": child.get("envelope_hash"),
                    "status": child.get("status"),
                    "authority": child.get("receipt_authority"),
                    "evidence_refs": list(evidence_refs),
                    "grade": grade,
                    "receipt_version": 1,
                    "receipt_hash": child.get("receipt_hash"),
                }
                try:
                    receipt = EngineerReceipt.from_dict(receipt_data)
                except Exception:
                    return False
                if (receipt.batch_id != batch_id
                        or receipt.goal_id != goal_id
                        or receipt.child_id != child.get("child_id")
                        or receipt.task_id != child.get("task_id")
                        or receipt.envelope_hash != child.get("envelope_hash")
                        or receipt.generation != child.get("generation")
                        or receipt.status != child.get("status")
                        or receipt.receipt_hash != child.get("receipt_hash")
                        or receipt.authority != child.get("receipt_authority")):
                    return False
            return True

        def has_engineer_batch_recovery(
                batches: list[dict[str, Any]]) -> bool:

            return any(
                isinstance(batch, Mapping)
                and (
                    (batch.get("status") == "recovery_required"
                     and not has_valid_receipts(batch))
                    or (any(
                        isinstance(child, Mapping)
                        and child.get("status") in {
                            "needs_reconciliation", "timed_out", "killed",
                        }
                        for child in (batch.get("children") or ())
                    ) and not has_valid_receipts(batch))
                )
                for batch in batches
            )

        try:
            engineer_batches = self._engineer_batches_projection(
                fail_closed=True)
        except Exception:
            return self._block_goal_recovery_for_engineer_batch(
                owner, [],
                error="engineer batch recovery metadata unavailable",
                error_code="engineer_batch_recovery_unavailable",
                recovery_blocked="engineer_batch_recovery_unavailable",
            )
        if has_engineer_batch_recovery(engineer_batches):
            return self._block_goal_recovery_for_engineer_batch(
                owner, engineer_batches,
                error="engineer batch recovery requires an authoritative receipt",
                error_code="engineer_batch_recovery_required",
                recovery_blocked="engineer_batch_recovery_required",
            )
        completed_snapshot = self._recover_completed_goal_snapshot(owner)
        if completed_snapshot is not None:
            return completed_snapshot
        with self.lock:
            current_goal = self._goal_copy_locked()
        if (isinstance(current_goal, Mapping)
                and current_goal.get("reason") == "budget_snapshot_missing"
                and current_goal.get("task_status") == "queued"):
            result = self._goal_result(
                False,
                error="queued Goal requires explicit budget confirmation",
                error_code="budget_confirmation_required",
                recovery={"kind": "budget", "status": "needs_reconciliation"},
            )
            self._publish_goal_recovery_result(result)
            return result
        if deferred_capability_error is not None:
            return deferred_capability_error
        has_completed_receipt = any(
            isinstance(batch, Mapping)
            and batch.get("status") == "completed"
            and has_valid_receipts(batch)
            for batch in engineer_batches
        )
        if has_completed_receipt and _bound_multi_bundle_set(self) is not None:
            if self._finalize_verified_engineer_goal():
                result = self._goal_result(
                    True, resumed=False, reconciled=True,
                    recovery={"kind": "engineer_batch_verifier",
                              "status": "completed"},
                )
                self._publish_goal_recovery_result(result)
                return result
            # The parent runner may commit the verified multi-bundle snapshot
            # concurrently with this recovery read. If that commit is already
            # visible in the session projection, do not return a contradictory
            # failure response to the caller.
            with self.lock:
                visible_goal = self._goal_copy_locked()
            durable_completed = False
            if (isinstance(visible_goal, Mapping)
                    and visible_goal.get("status") == "completed"
                    and visible_goal.get("reason") == "verified"
                    and self.store is not None):
                try:
                    visible_task_id = str(visible_goal.get("task_id") or "")
                    visible_task = self.store.get_task(visible_task_id)
                    visible_snapshot = self.store.get_goal_snapshot(visible_task_id)
                    visible_state = (
                        GoalState.from_dict(visible_snapshot["state"])
                        if isinstance(visible_snapshot, Mapping)
                        and isinstance(visible_snapshot.get("state"), Mapping)
                        else None)
                    durable_completed = (
                        isinstance(visible_task, Mapping)
                        and visible_task.get("status") == "completed"
                        and isinstance(visible_state, GoalState)
                        and visible_state.status == "completed"
                        and visible_state.phase == "done"
                        and visible_state.reason == "verified"
                        and visible_state.goal_id == visible_goal.get("goal_id")
                        and visible_task.get("session_id") == self.session_id
                        and visible_state.task_id == visible_task_id
                        and visible_state.task_generation == visible_task.get("generation")
                        and visible_state.last_grade is not None
                        and visible_state.last_grade.status == "accepted")
                except (KeyError, TypeError, ValueError, RuntimeError):
                    durable_completed = False
            if durable_completed:
                result = self._goal_result(
                    True, resumed=False, reconciled=True,
                    recovery={"kind": "engineer_batch_verifier",
                              "status": "completed"},
                )
                self._publish_goal_recovery_result(result)
                return result
            result = self._goal_result(
                False,
                error="multi-bundle Goal evidence is not complete",
                error_code="engineer_batch_verification_incomplete",
            )
            self._publish_goal_recovery_result(result)
            return result
        completed_batch_verifier = None
        if has_completed_receipt:
            batch_bundle = getattr(self, "goal_contract_bundle", None)
            completed_batch_verifier, _batch_descriptor = (
                self._engineer_batch_verifier_binding_for_bundle(
                    batch_bundle
                    if isinstance(batch_bundle, GoalContractBundle) else None))
        if has_completed_receipt and not callable(completed_batch_verifier):
            return self._block_goal_recovery_for_engineer_batch(
                owner, engineer_batches,
                error="completed engineer batch requires a parent Goal verifier",
                error_code="engineer_batch_verifier_required",
                recovery_blocked="engineer_batch_verifier_required",
            )
        if has_completed_receipt:
            if self._finalize_verified_engineer_goal():
                result = self._goal_result(
                    True, resumed=False, reconciled=True,
                    recovery={"kind": "engineer_batch_verifier",
                              "status": "completed"},
                )
                self._publish_goal_recovery_result(result)
                return result
            return self._block_goal_recovery_for_engineer_batch(
                owner, engineer_batches,
                error="completed engineer batch verifier could not close Goal",
                error_code="engineer_batch_verifier_failed",
                recovery_blocked="engineer_batch_verifier_failed",
            )
        with self.lock:
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            previous_status = str(self._goal.get("status") or "")
            runner_allowed = previous_status in _GOAL_RECOVERY_RUNNER_STATUSES
            if runner_allowed and self._goal.get("contract_bound"):
                recovery_bundle = self.goal_contract_bundle
                if not isinstance(recovery_bundle, GoalContractBundle):
                    return self._goal_error(
                        "contract bundle required for recovery",
                        "contract_bundle_required")
                capability_error = self._goal_verifier_capability_error(
                    self._goal_capability_bundles(recovery_bundle),
                    mode="either",
                    selected_bundle=recovery_bundle)
                if capability_error is not None:
                    return capability_error
            if runner_allowed:
                svip_guard = self._publish_goal_svip_blocked()
                if svip_guard is not None:
                    error, error_code = svip_guard
                    return self._goal_result(
                        False, error=error, error_code=error_code)
            self._goal.update(
                generation=int(self._goal.get("generation") or 0) + 1,
                owner=owner, status="recovering", phase="recovery",
                next_action="recover_session", can_resume=True)
            goal = self._goal_copy_locked()
        recovery_event_error = ""
        try:
            self.hub.publish("goal_recovery", owner=owner, goal=goal,
                             session_id=self.session_id)
        except Exception as exc:
            # 持久状态已经标记为recovering。EventHub只负责观测，发布不可用
            # 时不能阻断recover_session()收敛Goal状态。
            recovery_event_error = str(exc)[:200]
            with self.lock:
                if self._goal is not None:
                    execution = self._goal.get("execution")
                    if not isinstance(execution, dict):
                        execution = {}
                        self._goal["execution"] = execution
                    execution.update(
                        event_publish_failed=True,
                        event_kind="goal_recovery",
                        event_publish_error=recovery_event_error,
                    )
        result = self.recover_session()
        session_recovered = bool(result.get("ok")) or (
            result.get("error") == "nothing to recover" and runner_allowed)
        if session_recovered and runner_allowed:
            self._promote_engineer_terminal_markers()
            try:
                engineer_batches = self._engineer_batches_projection(
                    fail_closed=True)
            except Exception:
                return self._block_goal_recovery_for_engineer_batch(
                    owner, [],
                    error="engineer batch recovery metadata unavailable",
                    error_code="engineer_batch_recovery_unavailable",
                    recovery_blocked="engineer_batch_recovery_unavailable",
                )
            if has_engineer_batch_recovery(engineer_batches):
                return self._block_goal_recovery_for_engineer_batch(
                    owner, engineer_batches,
                    error="engineer batch recovery requires an authoritative receipt",
                    error_code="engineer_batch_recovery_required",
                    recovery_blocked="engineer_batch_recovery_required",
                )
            prompt = str(goal.get("objective") or "").strip()
            accepted, error = self._start_durable_goal(prompt, resume=True)
            if accepted:
                with self.lock:
                    if self._goal is not None:
                        self._goal.update(
                            status="running", phase="recovery",
                            next_action="model_run", reason="", can_resume=False)
                self._publish_goal_state()
                return self._goal_result(
                    True, resumed=True, recovery=result.get("recovery"),
                    event_publish_failed=bool(recovery_event_error),
                    event_publish_error=recovery_event_error)
            with self.lock:
                if self._goal is not None:
                    self._goal.update(
                        status="paused", phase="recovery", next_action="resume",
                        reason=str(error or "resume refused")[:200], can_resume=True)
            self._publish_goal_state()
            return self._goal_result(
                False, error=error or "resume refused",
                error_code="start_refused", recovery=result.get("recovery"),
                event_publish_failed=bool(recovery_event_error),
                event_publish_error=recovery_event_error)
        with self.lock:
            if self._goal is not None:
                if result.get("ok"):
                    self._goal.update(status="recovered", phase="recovered",
                                      next_action="resume", reason="", can_resume=True)
                else:
                    recovery = result.get("recovery") or {}
                    self._goal.update(status="recovery_required", phase="recovery",
                                      next_action="recover", reason=str(
                                      recovery.get("message") or "recovery failed")[:200],
                                      can_resume=bool(recovery.get("can_recover")))
        self._publish_goal_state()
        return self._goal_result(
            bool(result.get("ok")),
            error=result.get("error") if not result.get("ok") else "",
            recovery=result.get("recovery"),
            event_publish_failed=bool(recovery_event_error),
            event_publish_error=recovery_event_error)

    def _goal_stop(self) -> dict[str, Any]:
        result = self.stop_run()
        with self.lock:
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            if result.get("ok"):
                self._goal.update(status="cancelling", phase="stop",
                                  next_action="wait_for_run", can_resume=True,
                                  reason="stop requested")
            elif result.get("error") == "no active run":
                self._goal.update(status="stopped", phase="stop",
                                  next_action="resume", can_resume=True,
                                  reason="stopped by user")
        self._publish_goal_state()
        details = {key: value for key, value in result.items() if key != "ok"}
        return self._goal_result(bool(result.get("ok")), **details)

    def _goal_rollback_handoff(self) -> dict[str, Any]:
        """Restore the prior confirmed handoff from the SQLite snapshot.

        The SQLite snapshot is authoritative.  The Web projection and Goal
        sidecar are only refreshed after the paired task/snapshot CAS commits.
        This action never starts a runtime, model call or tool execution.
        """
        with self.lock:
            if self._closing or self.busy:
                return self._goal_error("a run is active", "busy")
            goal = self._goal_copy_locked()
            if not isinstance(goal, Mapping):
                return self._goal_error("no active Goal", "no_goal")
            if str(goal.get("status") or "") in _GOAL_TERMINAL_STATUSES:
                return self._goal_error(
                    "terminal Goal cannot roll back a handoff",
                    "invalid_goal_state",
                )
            bundle = self.goal_contract_bundle
            if not isinstance(bundle, GoalContractBundle):
                return self._goal_error(
                    "handoff rollback requires a contract bundle",
                    "rollback_binding_mismatch",
                )
            if self.store is None:
                return self._goal_error(
                    "handoff rollback snapshot is unavailable",
                    "rollback_snapshot_unavailable",
                )
            envelope = bundle.engineer_envelope
            task_id = str(goal.get("task_id") or envelope.task_id).strip()
            if not task_id or task_id != envelope.task_id:
                return self._goal_error(
                    "Goal task binding does not match the contract",
                    "rollback_binding_mismatch",
                )
            try:
                task = self.store.get_task(task_id)
                snapshot = self.store.get_goal_snapshot(task_id)
            except Exception as exc:
                return self._goal_error(
                    f"Goal snapshot is unavailable: {type(exc).__name__}",
                    "rollback_snapshot_unavailable",
                )
            if not isinstance(task, Mapping) or not isinstance(snapshot, Mapping):
                return self._goal_error(
                    "Goal snapshot is unavailable",
                    "rollback_snapshot_unavailable",
                )
            if task.get("session_id") != self.session_id:
                return self._goal_error(
                    "Goal task belongs to another session",
                    "rollback_binding_mismatch",
                )
            if str(task.get("status") or "") in _TASK_TERMINAL_STATUSES:
                return self._goal_error(
                    "terminal task cannot roll back a handoff",
                    "invalid_goal_state",
                )
            try:
                snapshot_state = GoalState.from_dict(snapshot["state"])
            except Exception:
                return self._goal_error(
                    "Goal snapshot is invalid",
                    "rollback_snapshot_unavailable",
                )
            task_generation = task.get("generation")
            if (snapshot_state.goal_id != goal.get("goal_id")
                    or snapshot.get("generation") != task_generation
                    or snapshot_state.task_id != task_id
                    or snapshot_state.task_generation != task_generation
                    or snapshot.get("revision") != snapshot_state.revision):
                return self._goal_error(
                    "Goal snapshot does not match the task binding",
                    "rollback_binding_mismatch",
                )
            if snapshot_state.status in _GOAL_TERMINAL_STATUSES:
                return self._goal_error(
                    "terminal Goal cannot roll back a handoff",
                    "invalid_goal_state",
                )
            if (snapshot_state.handoff_confirmed
                    or snapshot_state.handoff_rollback is None):
                return self._goal_error(
                    "no restorable handoff checkpoint is available",
                    "rollback_unavailable",
                )
            if (snapshot_state.intent_hash != bundle.intent_hash
                    or snapshot_state.envelope_hash != bundle.envelope_hash
                    or snapshot_state.objective != bundle.intent_slice.objective
                    or snapshot_state.acceptance != bundle.intent_slice.acceptance
                    or bundle.intent_slice.parent_goal_id != snapshot_state.goal_id
                    or envelope.goal_id != snapshot_state.goal_id):
                return self._goal_error(
                    "Goal snapshot does not match the contract",
                    "rollback_binding_mismatch",
                )
            if snapshot_state.context_handoff is None:
                return self._goal_error(
                    "no pending handoff is available to roll back",
                    "rollback_unavailable",
                )
            try:
                current_bundle = GoalContractBundle(
                    bundle.intent_slice,
                    bundle.engineer_envelope,
                    snapshot_state.context_handoff,
                )
            except Exception:
                return self._goal_error(
                    "Goal snapshot handoff does not match the contract",
                    "rollback_binding_mismatch",
                )
            bridge = WebGoalTaskAdapter(
                self,
                goal_id=snapshot_state.goal_id,
                prompt=snapshot_state.objective,
                contract_bundle=current_bundle,
            )
            controller = GoalController(
                self.journal_dir / "goal-state.json",
                GoalSpec(
                    goal_id=snapshot_state.goal_id,
                    objective=snapshot_state.objective,
                    acceptance=snapshot_state.acceptance,
                    contract_bundle=current_bundle,
                ),
                bridge,
                cancel_event=self.cancel_event,
            )
            commit_conflict = False
            commit_error = ""

            def paired_commit(candidate: Mapping[str, Any]) -> bool:
                nonlocal commit_conflict, commit_error
                try:
                    committed = self.store.commit_task_turn_with_goal_snapshot(
                        task_id,
                        task_generation,
                        "running",
                        str(candidate.get("checkpoint_ref") or ""),
                        candidate,
                        expected_snapshot_revision=int(snapshot["revision"]),
                        expected_snapshot_sha256=str(snapshot["state_sha256"]),
                        expected_task_status=str(task.get("status") or ""),
                    )
                except Exception as exc:
                    commit_error = type(exc).__name__
                    raise
                if not committed:
                    commit_conflict = True
                return bool(committed)

            try:
                restored = controller.rollback_handoff(
                    state=snapshot_state,
                    persist=paired_commit,
                )
            except ValueError as exc:
                if commit_conflict:
                    return self._goal_error(
                        "Goal snapshot changed during rollback",
                        "rollback_commit_conflict",
                    )
                if commit_error:
                    return self._goal_error(
                        "Goal rollback commit failed: " + commit_error,
                        "rollback_persistence_failed",
                    )
                return self._goal_error(
                    str(exc)[:200] or "handoff rollback is unavailable",
                    "rollback_unavailable",
                )
            except Exception as exc:
                return self._goal_error(
                    "Goal rollback persistence failed: " + type(exc).__name__,
                    "rollback_persistence_failed",
                )
            prior_bundle = controller.contract_bundle
            if not isinstance(prior_bundle, GoalContractBundle):
                return self._goal_error(
                    "rolled back contract bundle is unavailable",
                    "rollback_binding_mismatch",
                )
            self.goal_contract_bundle = prior_bundle
            if self.goal_contract_bundle_set is not None:
                replaced = tuple(
                    prior_bundle
                    if item.engineer_envelope.task_id == task_id else item
                    for item in self.goal_contract_bundle_set.bundles
                )
                if any(
                        item.engineer_envelope.task_id == task_id
                        for item in self.goal_contract_bundle_set.bundles):
                    self.goal_contract_bundle_set = GoalContractBundleSet(
                        replaced)
            bridge.contract_bundle = prior_bundle
            self._goal_controller = controller
            self._goal_adapter = bridge
            safe_grade = self._safe_goal_grade(
                None if restored.last_grade is None
                else restored.last_grade.to_dict()
            )
            if self._goal is None:
                return self._goal_error("no active Goal", "no_goal")
            self._goal.update(
                objective=restored.objective,
                acceptance=restored.acceptance,
                status="paused",
                phase=restored.phase,
                next_action=restored.next_action,
                beat_count=restored.beat_count,
                checkpoint_ref=restored.checkpoint_ref,
                evidence_refs=list(restored.evidence_refs),
                reason=restored.reason,
                failure_classification="",
                can_resume=True,
                task_id=restored.task_id,
                task_status="running",
                task_generation=restored.task_generation,
                contract_bound=True,
                intent_hash=restored.intent_hash,
                envelope_hash=restored.envelope_hash,
                handoff_id=restored.handoff_id,
                last_grade=safe_grade,
            )
            self._persist_goal_locked()
            self._publish_goal_state()
            return self._goal_result(
                True,
                rolled_back=True,
                resumed=False,
                recovery={
                    "kind": "handoff_rollback",
                    "status": "paused",
                },
            )

    def goal_action(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        """Apply one bounded Goal control action and return its safe projection."""
        body = payload if isinstance(payload, dict) else {}
        action = str(body.get("action") or "").strip().lower()
        if action == "plan":
            return self._goal_plan(body)
        if action == "replan":
            return self._goal_replan(body)
        if action == "handoff_replan":
            return self._goal_handoff_replan(body)
        if action == "approve_plan":
            return self._goal_approve_plan(body)
        if action == "start_engineer_batch":
            return self._goal_start_engineer_batch(body)
        if action == "reconcile_engineer_batch":
            return self._goal_reconcile_engineer_batch(body)
        if action == "start":
            return self._goal_start(body)
        if action == "checkpoint":
            return self._goal_checkpoint(body)
        if action in {"takeover", "resume"}:
            return self._goal_control(action, body)
        if action == "revise_budget":
            return self._goal_revise_budget(body)
        if action == "recover":
            return self._goal_recover(body)
        if action in {"continue_after_reconciliation", "reconcile_goal"}:
            return self._goal_continue_after_reconciliation(body)
        if action == "rollback_handoff":
            return self._goal_rollback_handoff()
        if action == "stop":
            return self._goal_stop()
        return self._goal_error("action must be plan/replan/approve_plan/start/start_engineer_batch/reconcile_engineer_batch/checkpoint/takeover/resume/revise_budget/recover/continue_after_reconciliation/rollback_handoff/stop",
                                "invalid_action")

    def _goal_run_finished(self, status: str, run_id: str, turns: Any = 0,
                           reason: str = "") -> None:
        event_kind = ""
        with self.lock:
            if self._goal is None:
                return
            normalized = str(status or "").strip() or "completed"
            if normalized == "completed":
                goal_status, phase, can_resume = "completed", "done", False
            elif normalized in {"cancelled", "cancelling"}:
                goal_status, phase, can_resume = "cancelled", "stopped", True
            elif normalized == "waiting_approval":
                goal_status, phase, can_resume = "waiting_approval", "approval", True
            elif normalized in {"budget_exceeded", "needs_reconciliation",
                                "goal_lease_busy"}:
                goal_status = normalized
                phase = {
                    "budget_exceeded": "budget",
                    "needs_reconciliation": "reconciliation",
                    "goal_lease_busy": "lease",
                }[normalized]
                can_resume = True
                event_kind = normalized
            else:
                goal_status, phase, can_resume = "failed", "error", True
            self._goal.update(
                status=goal_status, phase=phase, next_action=("resume" if can_resume else ""),
                run_id=run_id or self._goal.get("run_id") or "",
                beat_count=int(self._goal.get("beat_count") or 0) + max(1, int(turns or 0)),
                reason=str(reason or normalized)[:200],
                can_resume=can_resume)
            goal = self._goal_copy_locked()
        if event_kind:
            try:
                self.hub.publish(event_kind, goal=goal, run_id=run_id,
                                 reason=str(reason or normalized)[:200],
                                 session_id=self.session_id)
            except Exception:
                # Goal state is already persisted.  A status-event failure
                # must not rewrite budget/reconciliation outcomes as runtime
                # exceptions in the caller's outer cleanup path.
                with self.lock:
                    if self._goal is not None:
                        execution = self._goal.setdefault("execution", {})
                        if isinstance(execution, dict):
                            execution["event_publish_failed"] = True
        self._publish_goal_state()

    def _on_delta(self, stream: str, text: str, message_id: str) -> None:
        now = time.monotonic()
        self._delta_chars += len(text)
        self._delta_events.append((now, len(text)))
        cutoff = now - LIVE_WINDOW_SECONDS
        while self._delta_events and self._delta_events[0][0] < cutoff:
            self._delta_events.popleft()
        window_chars = sum(size for _, size in self._delta_events)
        window_seconds = max(0.2, now - self._delta_events[0][0])
        self.hub.publish(
            "token", stream=stream, text=text, message_id=message_id,
            chars=self._delta_chars,
            est_tokens=round(self._delta_chars / 4, 1),
            tok_per_s=round(window_chars / 4 / window_seconds, 1),
            run_id=self._locked_run_id())

    def _on_response(self, response) -> None:
        reasoning = str(getattr(response, "reasoning", "") or "")
        raw_error_kind = getattr(response, "error_kind", "")
        error_kind = str(getattr(raw_error_kind, "value", raw_error_kind) or "")
        finish_reason = str(getattr(response, "finish_reason", "") or "")
        blocked = bool(getattr(response, "blocked", False))
        runtime_adapter = getattr(self, "_active_runtime_adapter", None)
        active_adapter = (runtime_adapter if runtime_adapter is not None
                          else self.adapter)
        request_messages = getattr(active_adapter, "last_request_messages", []) or []
        if request_messages:
            self.hub.publish(
                "model_request",
                count=len(request_messages),
                messages=[{"role": str(item.get("role") or ""),
                           "content": str(item.get("content") or "")[:600]}
                          for item in request_messages[-12:]],
                run_id=self._locked_run_id())
        metrics = dict(getattr(response, "metrics", {}) or {})
        citations = list(metrics.get("citations") or [])
        self.hub.publish(
            "model_response",
            text="" if getattr(response, "blocked", False) else str(getattr(response, "text", "") or ""),
            finish_reason=finish_reason,
            tool_calls=len(getattr(response, "tool_calls", ()) or ()),
            input_tokens=getattr(response, "input_tokens", None),
            output_tokens=getattr(response, "output_tokens", None),
            reasoning_chars=len(reasoning),
            citation_count=len(citations),
            citations=citations[:10],
            metrics=metrics,
            run_id=self._locked_run_id())
        if error_kind:
            classification_events = {
                "MODEL_REFUSAL": "model_refusal",
                "PROVIDER_CONTENT_FILTER": "provider_content_filter",
                "INCOMPLETE_REASONING": "incomplete_reasoning",
            }
            event_kind = classification_events.get(error_kind, "model_error")
            self.hub.publish(
                event_kind,
                classification=error_kind,
                error_kind=error_kind,
                run_id=self._locked_run_id(),
                finish_reason=finish_reason,
                blocked=blocked)
        self.hub.publish(
            "log", level="info",
            message=(f"model response: finish={getattr(response, 'finish_reason', '')} "
                     f"in={getattr(response, 'input_tokens', None)} "
                     f"out={getattr(response, 'output_tokens', None)} "
                     f"reasoning={len(reasoning)} chars "
                     f"stream={metrics.get('stream')}"),
            run_id=self._locked_run_id())

    def _on_stop(self, context) -> None:
        self.hub.publish("log", level="info",
                         message=f"run stopped: status={getattr(context, 'status', '')} "
                                 f"reason={getattr(context, 'reason', '')}",
                         run_id=self._locked_run_id())

    def _on_compact(self, phase: str, context) -> None:
        summary = str(getattr(context, "summary", "") or "")
        if phase == "before" and not summary:
            return
        self.hub.publish(
            "compaction",
            phase=phase,
            trigger=str(getattr(context, "trigger", "") or ""),
            messages=int(getattr(context, "message_count", 0) or 0),
            estimated_tokens=int(getattr(context, "estimated_tokens", 0) or 0),
            summary=summary[:2000],
            run_id=self._locked_run_id())

    # -- run ----------------------------------------------------------
    def start_run(self, user_text: str, *, input_id: str = "") -> bool:
        with self.lock:
            if self.busy:
                return False
            if self.store is not None and self.store.get_session(self.session_id) is not None:
                state = self.store.get_session(self.session_id)["status"]
                if state == "waiting_approval":
                    self.hub.publish("log", level="warning",
                                     message="a tool call is waiting for approval; "
                                             "approve or reject it before sending another message")
                    return False
            try:
                cards = resolve_skills(self.workspace, user_text)
            except SkillSelectionError as exc:
                if not input_id:
                    raise
                self.hub.publish("log", level="warning", message=str(exc))
                return False
            self.busy = True
            self.status = "running"
            self.cancel_event = threading.Event()
            self._delta_chars = 0
            self._delta_events.clear()
            self._run_input_tokens = 0
            self._run_output_tokens = 0
            self._run_started = time.monotonic()
            self._model_attempt = 0
        self.messages.append({"role": "user", "content": user_text})
        self.hub.publish("user_message", text=user_text)
        run_context = copy_context()
        run_context.run(SESSION_LOG_CONTEXT.set, self.session_id)
        self.thread = threading.Thread(
            target=run_context.run,
            args=(self._run_once, user_text, input_id, cards),
            daemon=True,
        )
        self.thread.start()
        return True

    # -- queue and steering -------------------------------------------
    def _restore_pending_inputs(self) -> None:
        """Reload durable queue/steer rows after a console restart."""
        if self.store is None:
            return
        try:
            items = self.store.pending_session_inputs(self.session_id)
        except Exception as exc:
            self.hub.publish("log", level="warning",
                             message=f"pending inputs were not restored: "
                                     f"{type(exc).__name__}: {exc}")
            return
        for item in items:
            entry = {"id": item["input_id"], "text": item["text"]}
            if item["kind"] == "steer":
                self.steers.append(entry)
            elif item["kind"] == "queue":
                self.queue.append(entry)

    def queue_snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"queue": [dict(item) for item in self.queue],
                    "steers": [dict(item) for item in self.steers]}

    def _store_status(self) -> str:
        if self.store is None:
            return ""
        try:
            record = self.store.get_session(self.session_id)
        except Exception:
            return ""
        return str(record["status"]) if record is not None else ""

    def recovery_state(self) -> dict[str, Any]:
        """Describe whether this session needs recovery or reconciliation."""
        if self.store is None:
            return {"kind": "none", "status": self.status,
                    "can_recover": False, "operations": [], "message": ""}
        status = self._store_status() or self.status
        if status == "interrupted":
            return {"kind": "interrupted", "status": status, "can_recover": True,
                    "message": "会话已中断，可尝试恢复为 idle", "operations": []}
        if status == "running" and not self.busy:
            return {"kind": "stale_running", "status": status, "can_recover": True,
                    "message": "上次运行未正常收尾，可尝试恢复", "operations": []}
        if status == "needs_reconciliation":
            try:
                operations = self.store.list_reconciliation_operations(self.session_id)
            except Exception:
                operations = []
            return {"kind": "needs_reconciliation", "status": status,
                    "can_recover": False,
                    "message": f"有 {len(operations)} 个工具调用需要人工对账",
                    "operations": operations}
        if status == "waiting_approval":
            return {"kind": "waiting_approval", "status": status,
                    "can_recover": False,
                    "message": "有工具调用等待审批，批准或拒绝后继续",
                    "operations": []}
        return {"kind": "none", "status": status, "can_recover": False,
                "message": "", "operations": []}

    def recover_session(self) -> dict[str, Any]:
        """Recover a stale running or interrupted session back to a runnable state."""
        blocked = self._contract_bundle_missing_error()
        if blocked is not None:
            blocked["engineer_batches"] = self._engineer_batches_projection()
            return blocked
        def finish(result: dict[str, Any]) -> dict[str, Any]:
            result["engineer_batches"] = self._engineer_batches_projection()
            self._publish_goal_recovery_result(result)
            return result

        if self.store is None:
            return finish({"ok": False, "error": "journal disabled",
                           "recovery": self.recovery_state()})
        with self.lock:
            if self.busy:
                return finish({"ok": False, "error": "a run is active",
                               "recovery": self.recovery_state()})
        state = self.recovery_state()
        if state["kind"] == "needs_reconciliation":
            return finish({"ok": False, "error": "需要人工对账",
                           "recovery": state, **self.queue_snapshot()})
        if state["kind"] not in {"interrupted", "stale_running"}:
            return finish({"ok": False, "error": "nothing to recover",
                           "recovery": state, **self.queue_snapshot()})
        try:
            if state["kind"] == "stale_running":
                self.store.recover_interrupted(self.session_id)
            if self._store_status() == "interrupted":
                reset = self.store.reset_interrupted_session(self.session_id)
                if not reset.get("ok"):
                    return finish({"ok": False,
                                   "error": reset.get("reason_code") or "reset refused",
                                   "recovery": self.recovery_state(),
                                   **self.queue_snapshot()})
        except Exception as exc:
            return finish({"ok": False, "error": f"{type(exc).__name__}: {exc}",
                           "recovery": self.recovery_state(), **self.queue_snapshot()})
        self._refresh_from_journal()
        self.status = self._store_status() or self.status
        self.pending_approvals = self._pending_approval_records()
        self.hub.publish("state", busy=False, status=self.status,
                         messages=len(self.messages))
        return finish({"ok": True, "status": self.status,
                       "recovery": self.recovery_state(),
                       "queue_state": self.queue_state(), **self.queue_snapshot()})

    def reconcile_session(self, run_id: str, call_id: str, outcome: str,
                          evidence: str, confirmed: bool) -> dict[str, Any]:
        """Record one human reconciliation decision for an uncertain tool call."""
        def finish(result: dict[str, Any]) -> dict[str, Any]:
            self._publish_goal_recovery_result(result)
            return result

        if self.store is None:
            return finish({"ok": False, "error": "journal disabled",
                           "recovery": self.recovery_state()})
        if not confirmed:
            return finish({"ok": False, "error": "explicit confirmation is required",
                           "recovery": self.recovery_state()})
        with self.lock:
            closing = bool(self._closing)
            busy = bool(self.busy)
        if closing:
            return finish({"ok": False, "error": "session is closing",
                           "error_code": "closing",
                           "recovery": self.recovery_state()})
        if busy:
            return finish({"ok": False, "error": "a run is active",
                           "error_code": "busy",
                           "recovery": self.recovery_state()})
        try:
            result = self.store.reconcile_tool_call(
                self.session_id, run_id, call_id, outcome, evidence,
                True, "web-user")
        except Exception as exc:
            return finish({"ok": False, "error": f"{type(exc).__name__}: {exc}",
                           "recovery": self.recovery_state(), **self.queue_snapshot()})
        self._refresh_from_journal()
        self.status = self._store_status() or self.status
        self.pending_approvals = self._pending_approval_records()
        self.hub.publish("state", busy=False, status=self.status,
                         messages=len(self.messages))
        return finish({"ok": True, "result": result,
                       "recovery": self.recovery_state(),
                       "queue_state": self.queue_state(), **self.queue_snapshot()})

    def queue_state(self) -> dict[str, Any]:
        """Explain whether the pending queue may start, and why not."""
        store_status = self._store_status()
        status = store_status or self.status
        base = {"store_status": store_status, "session_status": status}
        if self.busy:
            return {**base, "code": "running", "reason": "运行中",
                    "detail": "当前运行尚未结束", "can_start": False}
        if not self.queue:
            return {**base, "code": "empty", "reason": "队列为空",
                    "detail": "没有待发送的队列消息", "can_start": False}
        if status == "waiting_approval":
            return {**base, "code": "waiting_approval", "reason": "待审批",
                    "detail": "有工具调用等待审批，批准或拒绝后队列才会继续",
                    "can_start": False}
        if status == "needs_reconciliation":
            return {**base, "code": "needs_reconciliation", "reason": "需先对账",
                    "detail": "上次运行有副作用未知的工具，需先对账再继续",
                    "can_start": False}
        if status in {"interrupted", "running", "exception", "persistence_error",
                      "protocol_error", "runtime_error"}:
            return {**base, "code": status, "reason": "需先恢复",
                    "detail": f"会话状态为 {status}，需先恢复或新建会话",
                    "can_start": False}
        if status not in {"idle", "completed", "cancelled", "max_turns",
                          "budget_exceeded", "deadline_exceeded"}:
            return {**base, "code": status, "reason": "暂不可继续",
                    "detail": f"会话状态为 {status}", "can_start": False}
        return {**base, "code": "ready", "reason": "继续",
                "detail": "继续执行队列中的第一条消息", "can_start": True}

    def enqueue(self, text: str) -> dict[str, Any]:
        item = {"id": uuid4().hex, "text": text}
        if self.store is not None:
            try:
                self.store.append_session_input(
                    self.session_id, item["id"], "queue", text,
                    {"kind": "queue_added", "text": text})
            except Exception as exc:
                return {"ok": False, "item": None,
                        "error": f"{type(exc).__name__}: {exc}"}
        with self.lock:
            self.queue.append(item)
        self.hub.publish("queue_updated", **self.queue_snapshot())
        return {"ok": True, "item": dict(item)}

    def add_steer(self, text: str, *, interrupt: bool = False) -> dict[str, Any]:
        if self.goal_contract_bundle is not None:
            self.hub.publish(
                "steer_blocked", reason="engineer_context_isolation",
            )
            return {
                "ok": False,
                "item": None,
                "error": "steer disabled for contract-bound engineer session",
            }
        item = {"id": uuid4().hex, "text": text}
        if interrupt:
            item["interrupt"] = True
        if self.store is not None:
            try:
                state = {"kind": "steer_added", "text": text}
                if interrupt:
                    state["interrupt"] = True
                self.store.append_session_input(
                    self.session_id, item["id"], "steer", text, state)
            except Exception as exc:
                return {"ok": False, "item": None,
                        "error": f"{type(exc).__name__}: {exc}"}
        with self.lock:
            self.steers.append(item)
        self.hub.publish("queue_updated", **self.queue_snapshot())
        return {"ok": True, "item": dict(item)}

    def take_queued(self, input_id: str) -> dict[str, Any]:
        item = None
        if self.store is not None:
            try:
                stored = self.store.take_pending_session_input(
                    self.session_id, input_id)
            except Exception as exc:
                return {"ok": False, "item": None,
                        "error": f"{type(exc).__name__}: {exc}",
                        **self.queue_snapshot()}
            if stored is None:
                return {"ok": False, "item": None,
                        "error": "queued input already started or removed",
                        **self.queue_snapshot()}
            item = {"id": stored["input_id"], "text": stored["text"]}
            with self.lock:
                self.queue = [candidate for candidate in self.queue
                              if candidate["id"] != input_id]
        else:
            with self.lock:
                for index, candidate in enumerate(self.queue):
                    if candidate["id"] == input_id:
                        item = self.queue.pop(index)
                        break
        if item is not None:
            self.hub.publish("queue_updated", **self.queue_snapshot())
        return {"ok": item is not None, "item": item, **self.queue_snapshot()}

    def remove_queued(self, input_id: str) -> dict[str, Any]:
        with self.lock:
            if input_id == self._queue_starting_id:
                return {"ok": False,
                        "error": "queued input is starting",
                        **self.queue_snapshot()}
        if self.store is not None:
            try:
                removed = self.store.remove_pending_session_input(
                    self.session_id, input_id)
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}",
                        **self.queue_snapshot()}
            with self.lock:
                self.queue = [candidate for candidate in self.queue
                              if candidate["id"] != input_id]
        else:
            with self.lock:
                before = len(self.queue)
                self.queue = [candidate for candidate in self.queue
                              if candidate["id"] != input_id]
                removed = len(self.queue) != before
        if removed:
            self.hub.publish("queue_updated", **self.queue_snapshot())
        return {"ok": removed, **self.queue_snapshot()}

    def edit_queued(self, input_id: str, text: str) -> dict[str, Any]:
        if not text.strip():
            return {"ok": False, "item": None,
                    "error": "updated message must be non-empty",
                    **self.queue_snapshot()}
        item = None
        if self.store is not None:
            try:
                stored = self.store.update_pending_session_input(
                    self.session_id, input_id, text)
            except Exception as exc:
                return {"ok": False, "item": None,
                        "error": f"{type(exc).__name__}: {exc}",
                        **self.queue_snapshot()}
            if stored is None:
                return {"ok": False, "item": None,
                        "error": "queued input already started or removed",
                        **self.queue_snapshot()}
            item = {"id": stored["input_id"], "text": stored["text"]}
            with self.lock:
                for candidate in self.queue:
                    if candidate["id"] == input_id:
                        candidate["text"] = text
                        break
        else:
            with self.lock:
                for candidate in self.queue:
                    if candidate["id"] == input_id:
                        candidate["text"] = text
                        item = dict(candidate)
                        break
        if item is not None:
            self.hub.publish("queue_updated", **self.queue_snapshot())
        return {"ok": item is not None, "item": item, **self.queue_snapshot()}

    def promote_queued(self, input_id: str) -> dict[str, Any]:
        """Atomically move a queued input into the steer lane."""
        with self.lock:
            item = next((candidate for candidate in self.queue
                         if candidate["id"] == input_id), None)
        if item is None:
            return {"ok": False, "item": None,
                    "error": "queued input not found", **self.queue_snapshot()}
        if self.store is not None:
            try:
                self.store.promote_session_input(
                    self.session_id, input_id,
                    {"kind": "queue_promoted", "text": item["text"]})
            except Exception as exc:
                return {"ok": False, "item": None,
                        "error": f"{type(exc).__name__}: {exc}",
                        **self.queue_snapshot()}
        with self.lock:
            self.queue = [candidate for candidate in self.queue
                          if candidate["id"] != input_id]
            self.steers.append(dict(item))
        self.hub.publish("queue_updated", **self.queue_snapshot())
        return {"ok": True, "item": dict(item), **self.queue_snapshot()}

    def _start_next_queued(self) -> None:
        with self.lock:
            if not self.queue or self._queue_starting_id:
                return
        state = self.queue_state()
        if not state["can_start"]:
            self.hub.publish("log", level="warning",
                             message=f"queue paused: {state['detail']}")
            return
        with self.lock:
            if self.busy or self._queue_starting_id or not self.queue:
                return
            item = dict(self.queue[0])
            self._queue_starting_id = item["id"]
        started = False
        try:
            # Leave the item in the visible queue while start_run sets busy,
            # appends the user message, and starts the worker thread.
            started = self.start_run(item["text"], input_id=item["id"])
        finally:
            with self.lock:
                if started:
                    self.queue = [candidate for candidate in self.queue
                                  if candidate["id"] != item["id"]]
                self._queue_starting_id = ""
            self.hub.publish("queue_updated", **self.queue_snapshot())

    def start_next_queued(self) -> dict[str, Any]:
        """Resume the first pending queue item after a restart or a pause."""
        state = self.queue_state()
        if not state["can_start"]:
            return {"ok": False, "error": state["reason"],
                    "detail": state["detail"], "queue_state": state,
                    **self.queue_snapshot()}
        self._start_next_queued()
        return {"ok": True, "queue_state": self.queue_state(),
                **self.queue_snapshot()}

    def _splice_steers(self, messages: list[dict[str, Any]]) -> None:
        """Append pending steer messages before the next model request."""
        with self.lock:
            items = list(self.steers)
            self.steers.clear()
        for item in items:
            message = {"role": "user", "content": item["text"]}
            messages.append(message)
            if self.messages is not messages:
                self.messages.append(message)
            if self.store is not None:
                persisted = False
                if self.active_run_id:
                    try:
                        self.store.append_input_message(
                            self.session_id, self.active_run_id,
                            item["id"], message)
                        persisted = True
                    except Exception:
                        persisted = False
                if not persisted:
                    try:
                        self.store.append_messages(
                            self.session_id, [message], source="steer")
                    except Exception as exc:
                        self.hub.publish(
                            "log", level="warning",
                            message=f"steer was injected but not persisted: "
                                    f"{type(exc).__name__}: {exc}")
            self.hub.publish("steer_injected", text=item["text"],
                             input_id=item["id"])
        if items:
            self.hub.publish("queue_updated", **self.queue_snapshot())

    def _before_model(self, messages: list[dict[str, Any]]) -> None:
        """Inject steers, then observe the start of an actual model request."""
        if self.goal_contract_bundle is None:
            self._splice_steers(messages)
        elif self.steers:
            self.hub.publish(
                "steer_blocked", reason="engineer_context_isolation",
                count=len(self.steers),
            )
        with self.lock:
            self._model_attempt += 1
            attempt = self._model_attempt
            run_id = self.active_run_id
        try:
            self.hub.publish(
                "model_request_started",
                run_id=run_id,
                attempt=attempt,
                count=len(messages))
        except Exception:
            # Observation must not turn a model request into a runtime failure.
            pass

    def stop_run(self) -> dict[str, Any]:
        """Cancel the active run at the kernel's next boundary.

        The in-flight HTTP model call cannot be preempted, so the status first
        becomes ``cancelling`` and only then ``cancelled`` when the turn ends.
        """
        with self.lock:
            if not self.busy:
                return {"ok": False, "error": "no active run"}
            self.cancel_event.set()
            self.status = "cancelling"
            run_id = self.active_run_id
        active_adapter = (self._active_runtime_adapter
                          if self._active_runtime_adapter is not None
                          else self.adapter)
        interrupt = getattr(active_adapter, "interrupt", None)
        if callable(interrupt):
            try:
                interrupt()
            except Exception:
                pass
        self.hub.publish("stop_requested", run_id=run_id)
        self.subagent_bridge.cancel_all()
        self._cancel_jobs()
        return {"ok": True, "stopping": True, "run_id": run_id}

    def _bind_job_terminal_listener(self) -> None:
        jobs = getattr(self.executor, "jobs", None)
        if jobs is None:
            return
        jobs.add_terminal_listener(self._on_job_terminal)

    def _on_job_terminal(self, job: Any) -> None:
        """后台 job 终态经 steer 通道推给模型；空闲运行不收，避免灌入下一轮。"""
        try:
            jobs = getattr(self.executor, "jobs", None)
            snapshot = None if jobs is None else jobs.job_snapshot(job.id)
            if snapshot is None:
                return
            with self.lock:
                if not self.busy:
                    return
        except Exception:
            return
        text = (f"[job complete] job {snapshot['id']} "
                f"state={snapshot['state']} rc={snapshot['rc']} "
                "— read its log/output to continue; do not sleep-poll.")
        self.add_steer(text)

    def _job_interrupt_checker(self) -> bool:
        """G0-3 边界打断：只有显式 interrupt steer 才取消在途运行。

        普通 steer（含 job 终态通知）只等下一次模型请求前注入，不能借
        interrupt_checker 误触 cancel_event 把整个 run 终止。
        """
        try:
            with self.lock:
                return bool(self.busy and any(
                    isinstance(item, dict) and item.get("interrupt") is True
                    for item in self.steers))
        except Exception:
            return False

    def _cancel_jobs(self) -> None:
        """Background shell jobs expire with the run, like subagent handles."""
        jobs = getattr(self.executor, "jobs", None)
        if jobs is None:
            return
        try:
            jobs.cancel_all()
        except Exception:
            pass

    @staticmethod
    def _resolve_domain(domain: str | None) -> str:
        """确定会话域：显式入参优先，其次 OI_DOMAIN，守卫环境兜底 DataCon。

        识别不出可用域时返回空串，由 ``_domain_capabilities`` 回落 Null 能力，
        不抛错、不猜测平台契约。
        """
        raw = str(domain or os.environ.get("OI_DOMAIN") or "").strip().lower()
        if raw:
            return raw if raw in {"ctf", "datacon"} else ""
        from adapters.datacon import final_pack_guard_enabled
        if final_pack_guard_enabled(os.environ):
            return "datacon"
        return ""

    def _domain_capabilities(self) -> DomainCapabilities:
        """按会话域装配领域能力钩子；未知/未配置域 fail-closed 回落 Null。"""
        if self._domain == "ctf":
            from adapters.ctf import ctf_capabilities
            from adapters.ctf.verifier import iter_flag_candidates
            from oi_core.note_memory import ledger_weights, read_note_summary
            return ctf_capabilities(
                ledger_weights=lambda workspace: ledger_weights(
                    workspace, extract_values=iter_flag_candidates),
                note_summary=read_note_summary,
            )
        if self._domain == "datacon":
            from adapters.datacon import datacon_capabilities, iter_datacon_values
            from oi_core.note_memory import ledger_weights, read_note_summary
            return datacon_capabilities(
                ledger_weights=lambda workspace: ledger_weights(
                    workspace, extract_values=iter_datacon_values),
                note_summary=read_note_summary,
            )
        return default_capabilities()

    def _domain_hooks(self) -> dict[str, Any] | None:
        """按会话域取适配器提供的决策钩子；未配置/未知域返回 None。

        决赛封装守卫由 datacon adapter 的钩子工厂装配；控制台本身不直接
        构造守卫。工厂失败回落 None，不阻止控制台启动。
        """
        if self._domain != "datacon":
            return None
        try:
            from adapters.datacon import build_final_pack_hooks
            return build_final_pack_hooks(self.workspace)
        except Exception as exc:  # 守卫加载失败不阻止控制台启动
            logging.getLogger("web_chat").warning(
                "final_pack_guard disabled: %s", exc)
            return None

    def _register_domain_hooks(self, hooks: RuntimeHooks) -> None:
        """把域适配器提供的决策钩子合进唯一的 RuntimeHooks 责任链。

        域钩子经适配器工厂装配，不再由控制台重复构造 RuntimeHooks；工厂失败
        时 ``_domain_hooks`` 返回 None，这里不注册任何领域钩子。
        """
        domain_hooks = self._domain_hooks()
        if not domain_hooks:
            return
        before_tool = domain_hooks.get("before_tool")
        before_stop = domain_hooks.get("before_stop")
        if before_tool is not None:
            hooks.register("before_tool", HookRegistration(
                "domain", before_tool, timeout_seconds=60.0))
        if before_stop is not None:
            hooks.register("before_stop", HookRegistration(
                "domain", before_stop, timeout_seconds=60.0))

    @_with_model_lock
    def _runtime(self, messages: list[dict[str, Any]], *, journal: Any = None,
                 start_messages: Any = (), policy: Any = None,
                 start_input_id: str | None = None, skills=(),
                 request_budget: Any = None,
                 adapter: Any | None = None,
                 engineer_envelope: EngineerTaskEnvelope | None = None,
                 confirmation_only: bool = False) -> AgentRuntime:
        if type(confirmation_only) is not bool:
            raise TypeError("confirmation_only must be boolean")
        if confirmation_only and engineer_envelope is None:
            raise ValueError(
                "confirmation-only runtime requires an engineer envelope")
        runtime_adapter = adapter if adapter is not None else self.adapter
        previous_active_runtime_adapter = getattr(
            self, "_active_runtime_adapter", None)
        previous_tool_restore = self._active_runtime_tool_restore
        set_tool_specs = None
        previous_tool_specs = None
        tool_specs_changed = False
        self._active_runtime_adapter = runtime_adapter
        try:
            runtime_executor = self.executor
            runtime_tool_specs = self._runtime_tool_specs
            if engineer_envelope is not None:
                if not isinstance(engineer_envelope, EngineerTaskEnvelope):
                    raise TypeError(
                        "engineer_envelope must be an EngineerTaskEnvelope")
                allowed = set(engineer_envelope.tool_allowlist)
                if engineer_envelope.path_allowlist:
                    allowed.difference_update(_ENGINEER_PATH_BYPASS_TOOLS)
                runtime_tool_specs = {
                    name: spec for name, spec in self._runtime_tool_specs.items()
                    if name in allowed
                }
                runtime_executor = _EngineerRuntimeExecutor(
                    self.executor, engineer_envelope, str(self.workspace))
                if confirmation_only:
                    runtime_tool_specs = {}
                set_tool_specs = getattr(
                    runtime_adapter, "set_tool_specs", None)
                if callable(set_tool_specs):
                    previous_tool_specs = dict(
                        getattr(runtime_adapter, "_tool_specs", {}) or {})
                    tool_specs_changed = True
                    set_tool_specs(runtime_tool_specs)
                    if (previous_tool_restore is None
                            or previous_tool_restore[0] is not runtime_adapter):
                        self._active_runtime_tool_restore = (
                            runtime_adapter, previous_tool_specs)
            runtime_model_capabilities = self.capabilities
            runtime_context_window = self.context_window
            runtime_compact_budget = self.compact_budget
            if runtime_adapter is not self.adapter:
                # A target model must not inherit the parent's catalog snapshot.
                # Without an independently discovered target capability, let the
                # kernel use adapter defaults instead of asserting the source
                # model's context window and limits.
                runtime_model_capabilities = adapter_capabilities(
                    runtime_adapter, refresh=False)
                declared_window = advertised_window(runtime_model_capabilities)
                if declared_window is not None:
                    runtime_context_window = declared_window
                    runtime_compact_budget = min(
                        self._budget_override or declared_window, declared_window)
                elif self._window_override is not None:
                    # An explicit Goal/session window is an execution contract,
                    # not a source-model catalog fact. Keep it for a target model
                    # whose independent catalog has no advertised window so that
                    # sparse handoff can still reach the configured threshold.
                    runtime_context_window = self._window_override
                    runtime_compact_budget = min(
                        self._budget_override or self._window_override,
                        self._window_override)
                else:
                    runtime_context_window = None
                    runtime_compact_budget = None
            hooks = RuntimeHooks(on_event=self._on_event,
                                 on_response=self._on_response,
                                 on_stop=self._on_stop,
                                 before_model=self._before_model,
                                 before_compact=lambda ctx: self._on_compact("before", ctx),
                                 after_compact=lambda ctx: self._on_compact("after", ctx))
            self._register_domain_hooks(hooks)
            active_profile = (
                engineer_envelope.prompt_profile
                if engineer_envelope is not None
                else self.prompt_profile
            )
            prompt_profile_metadata = None
            if isinstance(active_profile, PromptProfile):
                prompt_profile_metadata = {
                    "prompt_profile_id": active_profile.prompt_id,
                    "prompt_profile_version": active_profile.prompt_version,
                    "prompt_profile_model_id": active_profile.model_id,
                    "prompt_profile_template_sha256": active_profile.template_sha256,
                }
            deadline = None
            if self.run_deadline_epoch is not None:
                deadline = time.monotonic() + max(
                    0.0, self.run_deadline_epoch - time.time())
            return AgentRuntime(
                runtime_adapter, runtime_executor, messages,
                tool_specs=runtime_tool_specs, skills=skills,
                capabilities=self._domain_capabilities(),
                hooks=hooks,
                session_id=self.session_id,
                max_turns=1 if confirmation_only else 0,
                context_window_tokens=runtime_context_window,
                compact_budget_tokens=runtime_compact_budget,
                policy=policy or self.policy,
                workspace=str(self.workspace),
                journal=journal,
                start_messages=start_messages,
                start_input_id=start_input_id,
                cancel_event=self.cancel_event,
                interrupt_checker=self._job_interrupt_checker,
                deadline=deadline,
                request_budget=request_budget,
                reasoning_effort=(self.reasoning_effort
                                  if self.reasoning_effort not in {"", "auto"} else None),
                model_capabilities=runtime_model_capabilities,
                intent_arbitrator=self.intent_arbitrator,
                max_arbitrations=self.max_arbitrations,
                auto_compact=LlmAutoCompactor(
                    runtime_adapter.complete,
                    complete_with_context=runtime_adapter.complete_with_context),
                prompt_profile_metadata=prompt_profile_metadata,
            )
        except BaseException:
            if tool_specs_changed and callable(set_tool_specs):
                try:
                    set_tool_specs(previous_tool_specs)
                except Exception:
                    pass
            self._active_runtime_tool_restore = previous_tool_restore
            self._active_runtime_adapter = previous_active_runtime_adapter
            raise

    def _restore_runtime_tool_specs(self) -> None:
        binding = self._active_runtime_tool_restore
        self._active_runtime_tool_restore = None
        if binding is None:
            return
        adapter, previous = binding
        restore = getattr(adapter, "set_tool_specs", None)
        if callable(restore):
            restore(previous)

    def _run_once(self, user_text: str, input_id: str = "", skills=()) -> None:
        log_context_token = SESSION_LOG_CONTEXT.set(self.session_id)
        self._run_count += 1
        run_id = ""
        started = time.monotonic()
        try:
            if self.store is not None:
                runtime = self._runtime(
                    self.messages, journal=self.store,
                    start_messages=({"role": "user", "content": user_text},),
                    start_input_id=input_id or None, skills=skills)
            else:
                runtime = self._runtime(self.messages, skills=skills)
            run_id = runtime.run_id
            self.active_run_id = run_id
            self.subagent_bridge.bind(runtime.request_budget, run_id)
            self.hub.publish("run_started", run_id=run_id,
                             messages=len(self.messages),
                             workspace=str(self.workspace),
                             journal=str(self.journal_dir) if self.store else "")
            with self.lock:
                if self._goal is not None and str(self._goal.get("status") or "") in {
                        "starting", "resuming", "taken_over"}:
                    self._goal.update(status="running", phase="run",
                                      next_action="await_model", run_id=run_id,
                                      can_resume=False, reason="")
            self._publish_goal_state()
            result = runtime.run()
            self._stop_engineer_batch_monitors(run_id)
            self.subagent_bridge.finish_run()
            self._cancel_jobs()
            self.status = str(getattr(result.status, "value", result.status))
            self._run_input_tokens = int(result.input_tokens or 0)
            self._run_output_tokens = int(result.output_tokens or 0)
            if self.store is not None:
                self._refresh_from_journal()
            else:
                self.messages = result.messages
            if self.status == "waiting_approval":
                self.pending_approvals = self._pending_approval_records()
            seconds = round(time.monotonic() - started, 3)
            self.last_run = {
                "status": self.status,
                "seconds": seconds,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "finished_at": time.time(),
            }
            try:
                self.hub.publish(
                    "run_finished",
                    run_id=run_id,
                    status=self.status,
                    turns=result.turns,
                    input_tokens=result.input_tokens,
                    output_tokens=result.output_tokens,
                    estimated_output_tokens=round(self._delta_chars / 4, 1),
                    error=result.error,
                    error_kind=result.error_kind,
                    seconds=seconds,
                    messages=len(self.messages))
            except Exception:
                # The runtime result and Goal transition are authoritative.
                # A telemetry failure must not rewrite a completed run as an
                # exception in the outer cleanup path.
                self.last_run["event_publish_failed"] = True
            raw_error_kind = getattr(result, "error_kind", "")
            result_error_kind = str(getattr(raw_error_kind, "value", raw_error_kind) or "")
            self._goal_run_finished(
                self.status, run_id, getattr(result, "turns", 0),
                str(getattr(result, "error", "") or result_error_kind or self.status))
        except Exception as exc:
            self._stop_engineer_batch_monitors(run_id or self.active_run_id)
            self.subagent_bridge.finish_run()
            self._cancel_jobs()
            self.status = "exception"
            seconds = round(time.monotonic() - started, 3)
            self.last_run = {
                "status": self.status, "seconds": seconds,
                "input_tokens": None, "output_tokens": None,
                "finished_at": time.time(),
            }
            try:
                self.hub.publish("log", level="error",
                                 message=f"{type(exc).__name__}: {exc}",
                                 run_id=run_id)
            except Exception:
                self.last_run["error_event_publish_failed"] = True
            try:
                self.hub.publish("run_finished", run_id=run_id, status="exception",
                                 error=str(exc)[:500],
                                 seconds=seconds,
                                 traceback=traceback.format_exc()[:4000])
            except Exception:
                self.last_run["event_publish_failed"] = True
            self._goal_run_finished("exception", run_id, reason=str(exc))
        finally:
            try:
                self._stop_engineer_batch_monitors(run_id or self.active_run_id)
                try:
                    self.subagent_bridge.finish_run()
                except Exception:
                    pass
                self._cancel_jobs()
                with self.lock:
                    self._restore_runtime_tool_specs()
                    self.busy = False
                    self._run_started = 0.0
                    self._active_runtime_adapter = None
                    if self.active_run_id == run_id:
                        self.active_run_id = ""
                if input_id and self.store is not None:
                    try:
                        record = self.store.get_session_input(self.session_id, input_id)
                    except Exception:
                        record = None
                    if record is not None and record.get("status") == "pending":
                        with self.lock:
                            if all(item["id"] != input_id for item in self.queue):
                                self.queue.insert(0, {"id": input_id, "text": user_text})
                        self.hub.publish("queue_updated", **self.queue_snapshot())
                self.hub.publish("state", busy=False, status=self.status,
                                 messages=len(self.messages))
                self._start_next_queued()
            finally:
                SESSION_LOG_CONTEXT.reset(log_context_token)

    # -- providers ----------------------------------------------------
    def _refresh_model_limits(self) -> None:
        # Browser sessions use the same catalog as the model picker. Never do
        # network I/O during construction or while binding a provider.
        if self._defer_catalog:
            entry = catalog_entry({"data": self._bound_provider.catalog}, self.adapter.model)
            fields = capabilities_from_catalog(entry) if entry else {}
            self.capabilities = resolve_model_capabilities(catalog=fields) if fields else None
            self.adapter.capabilities = self.capabilities
        else:
            self.capabilities = adapter_capabilities(self.adapter, refresh=True)
        declared = advertised_window(self.capabilities)
        if self._window_override is not None:
            self.context_window, self.window_source = self._window_override, "explicit"
        elif declared is not None:
            self.context_window, self.window_source = declared, self.capabilities.source.value
        else:
            self.context_window, self.window_source = 32000, "fallback"
        budget = self._budget_override
        if budget is None:
            budget = 16000 if self.window_source == "fallback" else self.context_window
        self.compact_budget = min(budget, self.context_window)

    def _capabilities_payload(self) -> dict[str, Any] | None:
        capabilities = self.capabilities
        if capabilities is None:
            return None
        return {
            "context_window_tokens": capabilities.context_window_tokens,
            "catalog_window_tokens": (advertised_window(capabilities)
                                      if capabilities.source is CapabilitySource.CATALOG else None),
            "max_output_tokens": capabilities.max_output_tokens,
            "supports_tools": capabilities.supports_tools,
            "supports_reasoning": capabilities.supports_reasoning,
            "reasoning_levels": list(capabilities.reasoning_levels),
            "supports_streaming": capabilities.supports_streaming,
            "source": capabilities.source.value,
        }

    def _rebuild_adapter(self, provider) -> None:
        """Replace the adapter with the provider's protocol implementation."""
        if not isinstance(self.adapter, OpenAIChatAdapter):
            return
        adapter_class = (AnthropicMessagesAdapter
                         if provider.api_format == "anthropic" else OpenAIChatAdapter)
        self.adapter = adapter_class(
            base_url=provider.base_url,
            model=provider.model or self.adapter.model,
            api_key=provider.api_key,
            timeout=getattr(self.adapter, "timeout", None),
            stream=getattr(self.adapter, "stream", True),
            reasoning_effort=getattr(self, "reasoning_effort", "") or "",
            tool_specs=WEB_TOOL_SPECS)

    @_with_model_lock
    def apply_provider(self, provider_id: str) -> dict[str, Any]:
        provider = self.providers.select(provider_id)
        if provider is None:
            return {"error": "unknown provider"}
        if isinstance(self.adapter, OpenAIChatAdapter):
            self._rebuild_adapter(provider)
        else:
            self.adapter.base_url = provider.base_url
            if provider.model:
                self.adapter.model = provider.model
            self.adapter.api_key = provider.api_key
        self._bound_provider = provider
        self._refresh_model_limits()
        levels = (tuple(self.capabilities.reasoning_levels)
                  if self.capabilities is not None else ())
        warning = ""
        if (self.reasoning_effort not in {"", "auto"} and levels
                and self.reasoning_effort not in levels):
            warning = (f"model does not advertise reasoning effort "
                       f"{self.reasoning_effort}")
        self.hub.publish("provider_changed", provider=provider.id,
                         base_url=provider.base_url, model=self.adapter.model)
        result = {"ok": True, "provider": provider.public(),
                  "model": getattr(self.adapter, "model", ""),
                  "context_window_tokens": self.context_window,
                  "compact_budget_tokens": self.compact_budget,
                  "context_window_source": self.window_source,
                  "capabilities": self._capabilities_payload()}
        if warning:
            result["warning"] = warning
        return result

    @_with_model_lock
    def select_model(self, model_id: str) -> dict[str, Any]:
        model_id = str(model_id or "").strip()
        if not model_id:
            return {"error": "model_id is required"}
        provider = self.providers.active
        provider.model = model_id
        self.providers.save()
        result = self.apply_provider(provider.id)
        if result.get("ok") and self._on_model_change is not None:
            try:
                self._on_model_change(self.adapter.model)
            except Exception:
                logging.getLogger(__name__).exception(
                    "model change callback failed for session %s", self.session_id)
        return result

    def add_provider(self, name: str, base_url: str, api_key: str = "",
                     model: str = "", api_format: str = "openai") -> dict[str, Any]:
        if not base_url.strip():
            return {"error": "base_url is required"}
        provider = self.providers.add(name, base_url, api_key, model, api_format)
        return self.apply_provider(provider.id)

    def remove_provider(self, provider_id: str) -> dict[str, Any]:
        if not self.providers.remove(provider_id):
            return {"error": "cannot remove this provider"}
        return self.apply_provider(self.providers.active_id)

    def test_provider(self, provider_id: str = "") -> dict[str, Any]:
        with self._model_lock:
            provider = self.providers.get(provider_id) if provider_id else self.providers.active
            if provider is None:
                return {"error": "unknown provider"}
            provider.revision += 1
            revision = provider.revision
            url, key = provider.base_url, provider.api_key
        try:
            items, elapsed = fetch_catalog(url, key)
            models = [model_summary(item) for item in items]
            result = {"ok": True, "models": len(models), "seconds": round(elapsed, 3)}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        with self._model_lock:
            if self.providers.get(provider.id) is not provider or provider.revision != revision:
                return {"ok": False, "error": "provider changed"}
            if result["ok"]:
                provider.catalog, provider.models = items, models
                if self._defer_catalog and self._bound_provider is provider:
                    self._refresh_model_limits()
            provider.last_test = {**result, "at": time.time()}
            return {**result, "provider": provider.public()}

    def provider_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("action") in ("test", "refresh"):
            return self.test_provider(str(payload.get("provider_id") or ""))
        return self._change_provider(payload)

    @_with_model_lock
    def _change_provider(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "")
        provider_id = str(payload.get("provider_id") or "")
        if action == "select":
            return self.apply_provider(provider_id)
        if action == "add":
            return self.add_provider(
                str(payload.get("name") or ""), str(payload.get("base_url") or ""),
                str(payload.get("api_key") or ""), str(payload.get("model") or ""),
                str(payload.get("api_format") or "openai"))
        if action == "remove":
            return self.remove_provider(provider_id)
        if action == "update":
            provider = self.providers.update(
                provider_id, name=payload.get("name"),
                base_url=payload.get("base_url"), api_key=payload.get("api_key"),
                model=payload.get("model"), api_format=payload.get("api_format"))
            if provider is None:
                return {"error": "unknown provider"}
            return self.apply_provider(provider_id)
        return {"error": "unknown action"}

    # -- subagents ----------------------------------------------------
    @_with_model_lock
    def new_child_adapter(self, target_model: str | None = None) -> Any:
        """Build a non-streaming child adapter with an optional trusted model."""
        adapter = self.adapter
        if not isinstance(adapter, OpenAIChatAdapter):
            return adapter
        model = str(target_model or "").strip() or adapter.model
        child = type(adapter)(
            base_url=adapter.base_url, model=model,
            api_key=adapter.api_key, timeout=adapter.timeout,
            max_output_tokens=getattr(adapter, "_configured_output_limit", None),
            max_attempts=getattr(adapter, "max_attempts", None),
            reasoning_effort=getattr(adapter, "reasoning_effort", None),
            stream=False,
            tool_specs=child_tool_specs(WEB_TOOL_SPECS))
        if self.capabilities is not None:
            child.apply_capabilities(self.capabilities)
        return child

    def child_system_prompt(self, extra: str) -> str:
        system = ""
        if self.messages and self.messages[0].get("role") == "system":
            system = str(self.messages[0].get("content") or "")
        return f"{system}\n{extra}".strip()

    def cancel_subagent(self, child_id: str) -> bool:
        return self.subagent_bridge.cancel(child_id)

    def cancel_all_subagents(self) -> int:
        return self.subagent_bridge.cancel_all()

    # -- approvals ----------------------------------------------------
    def _pending_approval_records(self) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        if self.store is not None:
            try:
                for run in self.store.list_runs(self.session_id):
                    for item in self.store.list_approval_requests(run["run_id"]):
                        if item["status"] == "pending":
                            records.append(item)
            except Exception:
                pass
            try:
                latest_engineer: dict[tuple[str, str], dict[str, Any]] = {}
                cursor = 0
                while True:
                    event_page = self.store.ui_events_after(
                        self.session_id, after=cursor, limit=2000)
                    for event in event_page.get("events", ()):
                        if not isinstance(event, dict):
                            continue
                        if event.get("kind") not in {
                                "engineer_approval_pending",
                                "engineer_approval_resolved"}:
                            continue
                        run_id = event.get("run_id")
                        call_id = event.get("call_id")
                        if not isinstance(run_id, str) or not isinstance(call_id, str):
                            continue
                        latest_engineer[(run_id, call_id)] = event
                    if not event_page.get("has_more"):
                        break
                    next_cursor = event_page.get("cursor")
                    if type(next_cursor) is not int or next_cursor <= cursor:
                        break
                    cursor = next_cursor
                for item in latest_engineer.values():
                    if item.get("kind") != "engineer_approval_pending":
                        continue
                    records.append({
                        "run_id": item["run_id"],
                        "call_id": item["call_id"],
                        "tool_name": item.get("tool_name", ""),
                        "arguments_sha256": item.get("arguments_sha256", ""),
                        "child_id": item.get("child_id", ""),
                        "engineer": True,
                        "recovery_required": True,
                    })
            except Exception:
                pass
        try:
            records.extend(self.subagent_bridge.pending_engineer_approvals())
        except Exception:
            pass
        deduped: dict[tuple[str, str], dict[str, Any]] = {}
        for item in records:
            key = (str(item.get("run_id", "")), str(item.get("call_id", "")))
            prior = deduped.get(key)
            if prior is None or prior.get("recovery_required"):
                deduped[key] = item
        return list(deduped.values())

    def approve(self, run_id: str, call_id: str, remember: bool = False) -> dict[str, Any]:
        blocked = self._contract_bundle_missing_error()
        if blocked is not None:
            return blocked
        try:
            engineer_pending = self.subagent_bridge.pending_engineer_approvals()
        except Exception:
            engineer_pending = []
        if any(item.get("run_id") == run_id and item.get("call_id") == call_id
               and item.get("engineer") and item.get("recovery_required")
               for item in self.pending_approvals):
            return {"ok": False,
                    "error_code": "engineer_approval_recovery_required"}
        if any(item.get("run_id") == run_id and item.get("call_id") == call_id
               for item in engineer_pending):
            if remember:
                tool_name = next(
                    str(item.get("tool_name") or "") for item in engineer_pending
                    if item.get("run_id") == run_id and item.get("call_id") == call_id)
                if tool_name:
                    self.policy.allow_all_tools.add(tool_name)
            resolved = self.subagent_bridge.resolve_engineer_approval(
                run_id, call_id, approved=True, remember=remember)
            if resolved is not None:
                self.pending_approvals = self._pending_approval_records()
                return resolved
        if self.store is None:
            return {"error": "approval requires the journal"}
        with self.lock:
            if self.busy:
                return {"error": "a run is active"}
            self.busy = True
            self.cancel_event = threading.Event()
        try:
            pending = [item for item in self.store.list_approval_requests(run_id)
                       if item["call_id"] == call_id and item["status"] == "pending"]
            if not pending:
                return {"error": "approval request is not pending"}
            tool_name = str(pending[0]["tool_name"])
            if remember:
                self.policy.allow_all_tools.add(tool_name)
            runtime = self._runtime(self.messages, journal=self.store,
                                    policy=self.policy)
            from oi_core.approval_resume import ApprovalResumer
            result = ApprovalResumer(runtime).resume(run_id, call_id, "web-user")
            self.status = str(getattr(result.status, "value", result.status))
            self._refresh_from_journal()
            self.pending_approvals = self._pending_approval_records()
            self.hub.publish("approval_resolved", run_id=run_id, call_id=call_id,
                             approved=True, remembered=remember,
                             status=self.status, tool=tool_name)
            return {"ok": True, "status": self.status, "tool": tool_name}
        except Exception as exc:
            self.hub.publish("log", level="error",
                             message=f"approval failed: {type(exc).__name__}: {exc}")
            return {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            with self.lock:
                self._restore_runtime_tool_specs()
                self.busy = False
            self.hub.publish("state", busy=False, status=self.status,
                             messages=len(self.messages))
            self._start_next_queued()

    def reject(self, run_id: str, call_id: str) -> dict[str, Any]:
        blocked = self._contract_bundle_missing_error()
        if blocked is not None:
            return blocked
        if any(item.get("run_id") == run_id and item.get("call_id") == call_id
               and item.get("engineer") and item.get("recovery_required")
               for item in self.pending_approvals):
            return {"ok": False,
                    "error_code": "engineer_approval_recovery_required"}
        try:
            resolved = self.subagent_bridge.resolve_engineer_approval(
                run_id, call_id, approved=False)
        except Exception:
            resolved = None
        if resolved is not None:
            self.pending_approvals = self._pending_approval_records()
            return resolved
        if self.store is None:
            return {"error": "approval requires the journal"}
        with self.lock:
            if self.busy:
                return {"error": "a run is active"}
            self.busy = True
        try:
            outcome = self.store.reject_approval_request(
                self.session_id, run_id, call_id, "web-user")
            self._refresh_from_journal()
            self.pending_approvals = self._pending_approval_records()
            self.hub.publish("approval_resolved", run_id=run_id, call_id=call_id,
                             approved=False, status=outcome.get("session_status", ""))
            return {"ok": True, **outcome}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            with self.lock:
                self.busy = False
            self.hub.publish("state", busy=False, status=self.status,
                             messages=len(self.messages))
            self._start_next_queued()

    # -- settings -----------------------------------------------------
    def set_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        effort = payload.get("reasoning_effort")
        if effort is not None:
            if effort not in {"auto", "low", "medium", "high", "max", "xhigh", ""}:
                return {"error": "reasoning_effort must be auto|low|medium|high|max|xhigh"}
            levels = (tuple(self.capabilities.reasoning_levels)
                      if self.capabilities is not None else ())
            if effort not in {"auto", ""} and levels and effort not in levels:
                return {"error": f"this model supports: auto/{'/'.join(levels)}"}
            self.reasoning_effort = str(effort)
            # Keep the adapter default in sync for calls that bypass the
            # request context (legacy ``complete`` path).
            if hasattr(self.adapter, "reasoning_effort"):
                self.adapter.reasoning_effort = str(effort)
        return {"ok": True, "reasoning_effort": self.reasoning_effort}

    def _preview_messages(self, limit: int = STATE_MESSAGE_LIMIT) -> list[dict[str, Any]]:
        """Pick a readable tail for the UI: start at a user turn, trim tool text.

        A plain tail slice can open with an orphan tool result, which makes the
        repainted transcript look like the conversation lost its prompts.
        """
        total = len(self.messages)
        if not total:
            return []
        start = max(0, total - limit)
        floor = max(0, start - limit)
        for index in range(start, floor - 1, -1):
            if self.messages[index].get("role") == "user":
                start = index
                break
        preview: list[dict[str, Any]] = []
        for message in self.messages[start:]:
            item = dict(message)
            if item.get("role") == "tool":
                text = str(item.get("content") or "")
                if len(text) > STATE_TOOL_PREVIEW_CHARS:
                    item["content"] = (text[:STATE_TOOL_PREVIEW_CHARS]
                                       + "\n…（预览已截断）")
            preview.append(item)
        return preview

    def snapshot(self, *, sessions_builder: Any | None = None) -> dict[str, Any]:
        with self._model_lock, self.lock:
            now = time.monotonic()
            window = [(stamp, size) for stamp, size in self._delta_events
                      if stamp >= now - LIVE_WINDOW_SECONDS]
            window_chars = sum(size for _, size in window)
            window_seconds = max(0.2, now - window[0][0]) if window else 0.0
            # The state payload is a preview: the UI renders live events and
            # only needs the recent tail.  Full history stays in the journal.
            recent_messages = self._preview_messages()
            events, event_cursor = self.hub.snapshot_with_cursor(STATE_EVENT_LIMIT)
            payload = {
                "session_id": self.session_id,
                "busy": self.busy,
                "status": self.status,
                "messages": [dict(item) for item in recent_messages],
                "message_count": len(self.messages),
                "events": events,
                "event_cursor": event_cursor,
                "model": getattr(self.adapter, "model", type(self.adapter).__name__),
                **self._model_roles_payload(),
                # Provider default for new sessions; this session may have
                # kept the model it was bound to before the default changed.
                "default_model": getattr(self.providers.active, "model", ""),
                "base_url": getattr(self.adapter, "base_url", ""),
                "workspace": str(self.workspace),
                "stream": bool(getattr(self.adapter, "stream", False)),
                "reasoning_effort": self.reasoning_effort,
                "context_window_tokens": self.context_window,
                "compact_budget_tokens": self.compact_budget,
                "context_window_source": self.window_source,
                "capabilities": self._capabilities_payload(),
                "providers": self.providers.snapshot(),
                "journal": str(self.journal_dir) if self.store else "",
                "usage": {
                    "input_tokens": getattr(self.adapter, "input_tokens", 0),
                    "output_tokens": getattr(self.adapter, "output_tokens", 0),
                    "calls": getattr(self.adapter, "calls", 0),
                },
                "live": {
                    "chars": self._delta_chars,
                    "est_tokens": round(self._delta_chars / 4, 1),
                    "tok_per_s": (round(window_chars / 4 / window_seconds, 1)
                                  if window_seconds else 0.0),
                    "run_input_tokens": self._run_input_tokens,
                    "run_output_tokens": self._run_output_tokens,
                    "run_seconds": (round(now - self._run_started, 1)
                                    if self._run_started else 0.0),
                },
                "pending_approvals": self.pending_approvals,
                "subagents": self.subagent_bridge.snapshot(),
                "last_run": dict(self.last_run),
                "queue": [dict(item) for item in self.queue],
                "steers": [dict(item) for item in self.steers],
                "store_status": self._store_status(),
                "queue_state": self.queue_state(),
                "recovery": self.recovery_state(),
                "goal": self._goal_copy_locked(),
            }
            if callable(sessions_builder):
                payload["sessions"] = sessions_builder()
            return payload

    def reset(self) -> None:
        with self.lock:
            if self.busy:
                return
            if self.store is not None:
                # Start a fresh journal session instead of deleting history;
                # the old runs stay queryable for debugging.
                self.session_id = f"web-chat-{uuid4().hex[:8]}"
                try:
                    self.store.create_session(
                        self.session_id,
                        {"kind": "web-chat", "model": getattr(self.adapter, "model", "")},
                        initial_messages=[{"role": "system", "content": self.system_prompt}])
                except Exception:
                    pass
                if self._log_handler is not None:
                    self._log_handler.session_id = self.session_id
                self.messages = self._load_messages()
            else:
                self.messages = [{"role": "system", "content": self.system_prompt}]
            self.status = "idle"
            self.pending_approvals = []
            self.queue = []
            self.steers = []
            self._goal = None
            self._persist_goal_locked()
        self.hub.publish("reset")
        self.hub.publish("queue_updated", queue=[], steers=[])
        self.hub.publish("state", busy=False, status=self.status,
                         messages=len(self.messages))

    def close(self, *, timeout: float = GOAL_CLOSE_JOIN_TIMEOUT_SECONDS) -> bool:
        """Release the SQLite journal so the file can be moved or deleted."""
        with self.lock:
            self._closing = True
            worker = self.thread
        if (worker is not None and worker.is_alive()
                and worker is not threading.current_thread()):
            # ``busy`` can become false during the final Goal projection while
            # the worker still owns the journal.  Stop and join before closing
            # SQLite, otherwise a caller that observes idle can race the last
            # ``goal_state`` write and create a false reconciliation result.
            if self.busy:
                self.stop_run()
            try:
                join_timeout = max(0.0, float(timeout))
            except (TypeError, ValueError, OverflowError):
                join_timeout = GOAL_CLOSE_JOIN_TIMEOUT_SECONDS
            worker.join(timeout=join_timeout)
            if worker.is_alive():
                self.hub.publish(
                    "close_deferred",
                    reason="goal_worker_did_not_stop",
                    timeout_seconds=join_timeout,
                    session_id=self.session_id,
                )
                return False
        self._stop_engineer_batch_monitors()
        try:
            self.subagent_bridge.finish_run()
        except Exception:
            pass
        handler = self._log_handler
        if handler is not None:
            for name in ("oi_core", "harness.tools.web_chat"):
                logging.getLogger(name).removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
            self._log_handler = None
        if self.store is not None:
            try:
                self.store.close()
            except Exception:
                pass
            self.store = None
        return True

    def _attach_log_handler(self) -> None:
        handler = HubLogHandler(
            self.hub,
            run_id_getter=self._locked_run_id,
            session_id=self.session_id,
            session_context_getter=SESSION_LOG_CONTEXT.get,
        )
        handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        for name in ("oi_core", "harness.tools.web_chat"):
            logger = logging.getLogger(name)
            logger.addHandler(handler)
        self._log_handler = handler
        if logging.getLogger("oi_core").level > logging.INFO:
            logging.getLogger("oi_core").setLevel(logging.INFO)


class WebApprovalPolicy(CapabilityPolicy):
    """CapabilityPolicy with a per-tool 'always allow' override."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.allow_all_tools: set[str] = set()

    def authorize(self, request):
        decision = super().authorize(request)
        if (decision.action is PolicyAction.REQUIRE_APPROVAL
                and request.call.name in self.allow_all_tools):
            return type(decision)(
                action=PolicyAction.ALLOW,
                policy_version=decision.policy_version,
                rule_id="web.allow_all",
                reason="tool was explicitly allowed for the rest of this session",
                arguments_sha256=decision.arguments_sha256,
                workspace=decision.workspace,
                required_capabilities=decision.required_capabilities,
                call_id=decision.call_id,
                tool_name=decision.tool_name)
        return decision


_SingleSessionManager = SingleSessionManager


class ChatHandler(BaseHTTPRequestHandler):
    @property
    def manager(self) -> Any:
        return self.server.session_manager

    @property
    def session(self) -> ChatSession:
        return self.manager.active

    def _active_stream_session(self) -> tuple[Any, str]:
        """Read the active session and its id without crossing a switch."""
        manager = self.manager
        manager_lock = getattr(manager, "_lock", None)
        if manager_lock is None:
            current = manager.active
            return current, str(
                getattr(current, "session_id", "") or manager.active_id)
        with manager_lock:
            return manager.active, str(manager.active_id)

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: bytes | str, content_type: str) -> None:
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return None
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def _state_snapshot(self) -> dict[str, Any]:
        """Build chat state and the session list from one serialized snapshot."""
        manager = self.manager
        manager_lock = getattr(manager, "_lock", None)
        def snapshot_active() -> dict[str, Any]:
            snapshot = manager.active.snapshot
            try:
                parameters = inspect.signature(snapshot).parameters.values()
            except (TypeError, ValueError):
                parameters = ()
            accepts_builder = any(
                parameter.name == "sessions_builder"
                or parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters
            )
            if accepts_builder:
                return snapshot(sessions_builder=manager.snapshot)
            payload = dict(snapshot())
            payload["sessions"] = manager.snapshot()
            return payload

        if manager_lock is None:
            return snapshot_active()
        with manager_lock:
            return snapshot_active()

    def _history_snapshot(self, requested_session: str) -> tuple[dict[str, Any], int]:
        def build() -> tuple[dict[str, Any], int]:
            current = self.manager.active
            actual = current.session_id
            if requested_session and requested_session != actual:
                return {
                    "error": "session changed",
                    "code": "session_mismatch",
                    "requested_session_id": requested_session,
                    "session_id": actual,
                }, 409
            payload = current.history_snapshot()
            if requested_session and payload["session_id"] != requested_session:
                return {
                    "error": "session changed",
                    "code": "session_mismatch",
                    "requested_session_id": requested_session,
                    "session_id": payload["session_id"],
                }, 409
            return payload, 200

        manager = self.manager
        manager_lock = getattr(manager, "_lock", None)
        if manager_lock is None:
            return build()
        with manager_lock:
            return build()

    def _file_request(self, requested_session: str,
                      operation: Any) -> tuple[dict[str, Any], int]:
        """Run one file operation against the active session under its manager lock."""
        def build() -> tuple[dict[str, Any], int]:
            current = self.manager.active
            actual = str(getattr(current, "session_id", "")
                         or getattr(self.manager, "active_id", ""))
            if requested_session and requested_session != actual:
                return {
                    "error": "session mismatch",
                    "code": "session_mismatch",
                    "requested_session_id": requested_session,
                    "session_id": actual,
                }, 409
            try:
                payload = dict(operation(current))
            except FileConflictError as exc:
                return {
                    "error": "file hash conflict",
                    "code": "file_conflict",
                    "path": exc.path,
                    "expected_sha256": exc.expected_sha256,
                    "current_sha256": exc.current_sha256,
                    "session_id": actual,
                }, 409
            except PermissionError as exc:
                text = str(exc)
                if "journal" in text.lower():
                    code, message = "journal_protected", "journal paths are protected"
                elif "write" in text.lower():
                    code, message = "writes_disabled", "writes are disabled"
                else:
                    code, message = "permission_denied", "file operation is not permitted"
                return {"error": message, "code": code, "session_id": actual}, 403
            except FileNotFoundError:
                return {"error": "file not found", "code": "file_not_found",
                        "session_id": actual}, 404
            except (IsADirectoryError, NotADirectoryError):
                return {"error": "invalid file path", "code": "invalid_file_path",
                        "session_id": actual}, 400
            except ValueError as exc:
                text = str(exc)
                if "path escapes workspace" in text:
                    text, code = "path escapes workspace", "path_outside_workspace"
                else:
                    code = "invalid_file_request"
                return {"error": text, "code": code, "session_id": actual}, 400
            payload["session_id"] = actual
            return payload, 200

        manager_lock = getattr(self.manager, "_lock", None)
        if manager_lock is None:
            return build()
        with manager_lock:
            return build()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if path in process_view.ASSETS:
            self._send(200, *process_view.asset(path))
            return
        if path == "/api/process-view":
            query = parse_qs(urlparse(self.path).query)
            selected = (query.get("node") or [""])[0]
            try:
                current = self.session
                if router_worker_view.is_router_target(selected):
                    if not self.server.worker_status_enabled:
                        self._json({"state": "unavailable", "nodes": []}, 404)
                        return
                    try:
                        base = process_view.resolve(current, "")
                        web_nodes = base.get("nodes", []) if base.get("state") == "ok" else []
                    except Exception:
                        web_nodes = []
                    payload = router_worker_view.snapshot(
                        selected, web_nodes=web_nodes)
                else:
                    payload = process_view.snapshot(current, selected)
                if current is not self.session:
                    payload = {"state": "changed", "nodes": []}
            except Exception:
                self._json({"state": "unavailable", "nodes": []}, 503)
                return
            self._json(payload)
            return
        if path == "/api/router/status":
            if not self.server.worker_status_enabled:
                self._json({"error": "not found"}, 404)
                return
            self._json(read_worker_slots(self.server.worker_status_source))
            return
        if path == "/api/state":
            self._json(self._state_snapshot())
            return
        if path == "/api/history":
            query = parse_qs(urlparse(self.path).query)
            requested_session = str((query.get("session_id") or [""])[0])
            try:
                payload, status = self._history_snapshot(requested_session)
            except Exception as exc:
                self._json({
                    "error": f"{type(exc).__name__}: {exc}",
                    "code": "history_unavailable",
                    "persistent": self.session.store is not None,
                    "messages": [],
                }, 503)
                return
            self._json(payload, status)
            return
        if path == "/api/trajectory":
            query = parse_qs(urlparse(self.path).query)
            selected = (query.get("node") or [""])[0]
            if router_worker_view.is_router_target(selected):
                if not self.server.worker_status_enabled:
                    self._json({"error": "not found", "runs": []}, 404)
                    return
                payload = router_worker_view.trajectory(selected)
                if not payload.get("available"):
                    self._json({
                        "error": payload.get("reason") or "worker unavailable",
                        "runs": [],
                    }, 404)
                    return
                self._json(payload)
                return
            self._trajectory_json(selected)
            return
        if path == "/api/queue":
            payload = self.session.queue_snapshot()
            payload["queue_state"] = self.session.queue_state()
            self._json(payload)
            return
        if path == "/api/session/recovery":
            self._json(self.session.recovery_state())
            return
        if path == "/api/goal":
            self._json(self.session.goal_snapshot())
            return
        if path == "/api/worktree":
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            requested_session = str((query.get("session_id") or [""])[0])
            payload, status = self._file_request(
                requested_session,
                lambda current: inspect_worktree(current.workspace))
            self._json(payload, status)
            return
        if path == "/api/sessions":
            self._json(self.manager.snapshot())
            return
        if path == "/api/providers":
            self._json(self.session.providers.snapshot())
            return
        if path == "/api/files":
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            requested_session = str((query.get("session_id") or [""])[0])
            requested_path = (query.get("path") or ["."])[0]
            raw_depth = (query.get("depth") or ["1"])[0]
            payload, status = self._file_request(
                requested_session,
                lambda current: current.executor.list_files_view(requested_path, raw_depth))
            self._json(payload, status)
            return
        if path == "/api/file":
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            requested_session = str((query.get("session_id") or [""])[0])
            requested_path = (query.get("path") or [""])[0]
            raw_max_chars = (query.get("max_chars") or [""])[0]
            max_chars = raw_max_chars or None
            payload, status = self._file_request(
                requested_session,
                lambda current: current.executor.read_file_view(requested_path, max_chars))
            self._json(payload, status)
            return
        if path == "/api/events":
            self._stream_events(goal_only=False)
            return
        if path == "/api/goal/events":
            self._stream_events(goal_only=True)
            return
        self._json({"error": "not found"}, 404)

    def _trajectory_json(self, selected: str = "") -> None:
        """Serve the existing journal projection; the console only renders it.

        ``selected`` 指向 worker 时投影它的子会话，主会话与 worker 共用同一渲染。
        """
        store = self.session.store
        if store is None:
            self._json({"error": "journal disabled", "runs": []})
            return
        try:
            target = process_view.resolve(self.session, selected)
            if target["state"] != "ok":
                self._json({"error": "session not found"}, 404)
                return
            payload = session_trajectory(store, target["session_id"])
        except KeyError:
            self._json({"error": "session not found"}, 404)
            return
        except Exception as exc:  # pragma: no cover - store failures are environmental
            self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
            return
        payload["active"] = True
        self._json(payload)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        body = self._read_json() or {}
        if path == "/api/file":
            requested_session = str(body.get("session_id") or "")
            target: dict[str, Any] = {}

            def save(current: Any) -> dict[str, Any]:
                target["session"] = current
                return current.executor.write_file_view(
                    body.get("path"), body.get("content"),
                    body.get("expected_sha256"))

            payload, status = self._file_request(requested_session, save)
            if status == 200:
                target["session"].hub.publish(
                    "file_saved",
                    session_id=payload["session_id"],
                    path=payload["path"],
                    sha256=payload["sha256"],
                    size=payload["size"],
                )
            self._json(payload, status)
            return
        if path == "/api/goal":
            action = str(body.get("action") or "").strip().lower()
            result = self.session.goal_action(body)
            if not result.get("ok"):
                status = (409 if result.get("error_code") in {
                    "busy", "replan_in_progress"} else 400)
            elif action in {"start", "start_engineer_batch"}:
                status = 202
            else:
                status = 200
            self._json(result, status)
            return
        if path == "/api/chat":
            text = str(body.get("message") or "").strip()
            if not text:
                self._json({"error": "message is required"}, 400)
                return
            mode = str(body.get("mode") or "send").lower()
            if mode in {"queue", "steer"} and self.session.busy:
                result = (self.session.enqueue(text) if mode == "queue"
                          else self.session.add_steer(text))
                if not result.get("ok"):
                    self._json(result, 500)
                    return
                payload = self.session.queue_snapshot()
                payload.update({"accepted": True, "mode": mode,
                                "item": result["item"]})
                self._json(payload, 202)
                return
            try:
                accepted = self.session.start_run(text)
            except SkillSelectionError as exc:
                self._json({"accepted": False, "error": str(exc)}, 400)
                return
            self._json({"accepted": accepted, "busy": self.session.busy,
                        "mode": "send"}, 202 if accepted else 409)
            return
        if path == "/api/queue/take":
            self._json(self.session.take_queued(str(body.get("id") or "")))
            return
        if path == "/api/queue/remove":
            self._json(self.session.remove_queued(str(body.get("id") or "")))
            return
        if path == "/api/queue/edit":
            self._json(self.session.edit_queued(
                str(body.get("id") or ""), str(body.get("message") or "")))
            return
        if path == "/api/queue/promote":
            self._json(self.session.promote_queued(str(body.get("id") or "")))
            return
        if path == "/api/queue/start":
            self._json(self.session.start_next_queued())
            return
        if path == "/api/session/recover":
            self._json(self.session.recover_session())
            return
        if path == "/api/session/reconcile":
            self._json(self.session.reconcile_session(
                str(body.get("run_id") or ""),
                str(body.get("call_id") or ""),
                str(body.get("outcome") or ""),
                str(body.get("evidence") or ""),
                bool(body.get("confirmed"))))
            return
        if path == "/api/stop":
            self._json(self.session.stop_run())
            return
        if path == "/api/settings":
            self._json(self.session.set_settings(body))
            return
        if path == "/api/providers":
            self._json(self.session.provider_action(body))
            return
        if path == "/api/models/select":
            self._json(self.session.select_model(str(body.get("model_id") or "")))
            return
        if path == "/api/approve":
            self._json(self.session.approve(
                str(body.get("run_id") or ""), str(body.get("call_id") or ""),
                bool(body.get("remember"))))
            return
        if path == "/api/reject":
            self._json(self.session.reject(
                str(body.get("run_id") or ""), str(body.get("call_id") or "")))
            return
        if path == "/api/subagent/cancel":
            child_id = str(body.get("child_id") or "")
            self._json({"ok": self.session.cancel_subagent(child_id),
                        "child_id": child_id})
            return
        if path == "/api/subagent/cancel_all":
            self._json({"ok": True,
                        "cancelled": self.session.cancel_all_subagents()})
            return
        if path == "/api/reset":
            self.session.reset()
            self._json({"ok": True})
            return
        if path == "/api/sessions":
            handler = getattr(self.manager, "create", None)
            if not callable(handler):
                self._json({"error": "session creation is not available"}, 400)
                return
            try:
                session = handler(str(body.get("name") or ""))
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 400)
                return
            payload = session.snapshot()
            payload["sessions"] = self.manager.snapshot()
            self._json(payload)
            return
        if path == "/api/sessions/select":
            session_id = str(body.get("session_id") or "")
            selector = getattr(self.manager, "select", None)
            session = selector(session_id) if callable(selector) else None
            if session is None:
                self._json({"error": "unknown session"}, 404)
                return
            payload = session.snapshot()
            payload["sessions"] = self.manager.snapshot()
            self._json(payload)
            return
        if path == "/api/sessions/rename":
            rename = getattr(self.manager, "rename", None)
            ok = bool(rename(str(body.get("session_id") or ""),
                             str(body.get("name") or ""))) if callable(rename) else False
            self._json({"ok": ok, "sessions": self.manager.snapshot()})
            return
        if path == "/api/sessions/delete":
            delete = getattr(self.manager, "delete", None)
            if not callable(delete):
                self._json({"error": "session deletion is not available"}, 400)
                return
            result = delete(str(body.get("session_id") or ""),
                            str(body.get("name") or ""))
            if not result.get("ok"):
                self._json(result, 400)
                return
            payload = self.manager.snapshot()
            payload.update(result)
            self._json(payload)
            return
        self._json({"error": "not found"}, 404)

    def _stream_events(self, *, goal_only: bool = False) -> None:
        query = parse_qs(urlparse(self.path).query)
        query_cursor = str((query.get("cursor") or [""])[0]).strip()
        last_event_id = self.headers.get("Last-Event-ID", "").strip()
        current, current_id = self._active_stream_session()
        gap_detection_enabled = True
        if last_event_id:
            generation, separator, _ = last_event_id.rpartition(":")
            if separator and generation != current.hub.generation:
                cursor = 0
                gap_detection_enabled = False
            else:
                cursor = current.hub.resolve_cursor(last_event_id)
        else:
            generation, separator, _ = query_cursor.rpartition(":")
            if separator and generation != current.hub.generation:
                cursor = 0
                gap_detection_enabled = False
            else:
                cursor = current.hub.resolve_cursor(
                    query_cursor, allow_latest=(query_cursor == "latest"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            def write_event(event: dict[str, Any], event_sequence: int) -> None:
                event_id = current.hub.event_id(event_sequence).encode("ascii")
                body = json.dumps(event, ensure_ascii=False).encode("utf-8")
                self.wfile.write(b"id: " + event_id + b"\n")
                self.wfile.write(b"data: " + body + b"\n\n")

            def write_initial_goal_state() -> None:
                if not goal_only:
                    return
                snapshot = current.goal_snapshot()
                if snapshot.get("goal") is None:
                    return
                initial = {"kind": "goal_state", "initial": True, **snapshot}
                write_event(initial, cursor)

            write_initial_goal_state()
            self.wfile.flush()
            while True:
                latest, latest_id = self._active_stream_session()
                if latest_id != current_id or latest is not current:
                    current, current_id = latest, latest_id
                    # The client repaints history from the journal on switch;
                    # start the stream at the tail so nothing is doubled.
                    cursor = current.hub.current_sequence()
                    gap_detection_enabled = True
                    self.wfile.write(b": switched\n\n")
                    self.wfile.flush()
                    write_initial_goal_state()
                    self.wfile.flush()
                if gap_detection_enabled:
                    gap = current.hub.gap_info(cursor)
                    if gap is not None:
                        gap_event = {"seq": gap["oldest_sequence"],
                                     "kind": "event_gap", "event_gap": True,
                                     **gap, "recovery": "history_reload"}
                        body = json.dumps(gap_event, ensure_ascii=False).encode("utf-8")
                        if not goal_only or "event_gap" in GOAL_EVENT_KINDS:
                            event_id = current.hub.event_id(
                                gap["oldest_sequence"] - 1).encode("ascii")
                            self.wfile.write(b"id: " + event_id + b"\n")
                            self.wfile.write(b"data: " + body + b"\n\n")
                        self.wfile.flush()
                        cursor = gap["oldest_sequence"] - 1
                events = current.hub.wait(cursor, 15)
                if not events:
                    self.wfile.write(b": ping\n\n")
                for event in events:
                    event_sequence = int(event["seq"])
                    cursor = max(cursor, event_sequence)
                    if goal_only and event.get("kind") not in GOAL_EVENT_KINDS:
                        continue
                    write_event(event, event_sequence)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return


class ConsoleHTTPServer(ThreadingHTTPServer):
    """Quiet server: a closed browser tab is normal, not a traceback."""

    daemon_threads = True

    def __init__(self, server_address: Any, request_handler: Any, *,
                 session_manager: Any, worker_status_source: Any = None) -> None:
        self.session_manager = session_manager
        self.worker_status_source = worker_status_source
        super().__init__(server_address, request_handler)
        self.worker_status_enabled = _is_loopback_host(self.server_address[0])

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError,
                            BrokenPipeError, ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def _is_loopback_host(host: str) -> bool:
    candidate = str(host).strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate.lower().rstrip(".") == "localhost":
        return True
    candidate = candidate.split("%", 1)[0]
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def serve(target: Any, host: str = "127.0.0.1", port: int = 8767, *,
          worker_status_source: Any = None) -> ConsoleHTTPServer:
    """Accept a SessionManager or a single ChatSession (wrapped for tests)."""
    if hasattr(target, "active") and hasattr(target, "snapshot"):
        manager = target
    else:
        manager = _SingleSessionManager(target)
    return ConsoleHTTPServer(
        (host, port), ChatHandler, session_manager=manager,
        worker_status_source=worker_status_source)


class WorkerSmokeLifecycle:
    """Own one offline fixture and poll it until its cached state is terminal."""

    _TERMINAL_STATES = frozenset({
        "completed", "failed", "cancelled", "timed_out",
    })

    def __init__(self, smoke: Any, *, poll_interval: float = 0.25) -> None:
        self._smoke = smoke
        self._poll_interval = max(0.01, float(poll_interval))
        self._stop_event = threading.Event()
        self._close_lock = threading.Lock()
        self._closed = False
        self._thread: threading.Thread | None = None

    @classmethod
    def start(cls, *, smoke_factory: Any = None,
              poll_interval: float = 0.25) -> "WorkerSmokeLifecycle":
        if smoke_factory is None:
            from .worker_smoke import WorkerSmoke

            smoke_factory = WorkerSmoke
        smoke = smoke_factory()
        lifecycle = cls(smoke, poll_interval=poll_interval)
        try:
            initial = smoke.start()
            if not isinstance(initial, dict):
                initial = smoke.snapshot()
            run_dir = initial.get("run_dir")
            display_dir = str(run_dir) if isinstance(run_dir, (str, Path)) else "unavailable"
            print(f"WorkerSmoke 合成模式启动结果：state={initial.get('state', 'unknown')}；"
                  f"run_dir={display_dir}")
            print("夹具证据保留在该临时目录，直至用户处理。")
            if initial.get("state") not in cls._TERMINAL_STATES:
                lifecycle._start_monitor()
            return lifecycle
        except BaseException:
            lifecycle.close()
            raise

    def snapshot(self) -> Any:
        """Return only this fixture's thread-safe cached snapshot."""
        return self._smoke.snapshot()

    def _start_monitor(self) -> None:
        self._thread = threading.Thread(
            target=self._poll_until_terminal,
            name="worker-smoke-monitor",
            daemon=True,
        )
        self._thread.start()

    def _poll_until_terminal(self) -> None:
        while not self._stop_event.is_set():
            try:
                state = self._smoke.poll()
            except Exception:
                # A failed observation is retried; it never means lack of
                # fixture progress and never triggers a timeout decision.
                if self._stop_event.wait(self._poll_interval):
                    return
                continue
            if (isinstance(state, dict)
                    and state.get("state") in self._TERMINAL_STATES):
                return
            if self._stop_event.wait(self._poll_interval):
                return

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self._stop_event.set()
        try:
            if self._thread is not None and self._thread.ident is not None:
                self._thread.join()
        finally:
            self._smoke.close()


def main() -> None:
    import argparse
    from harness.tools.cli import _load_local_env

    _load_local_env()
    parser = argparse.ArgumentParser(description="Minimal oi_core web console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--workspace", default="_temp/web_chat")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--context-window", type=int, help="Override the model context window")
    parser.add_argument("--compact-budget", type=int, help="Limit the automatic compaction budget")
    parser.add_argument("--no-journal", action="store_true")
    parser.add_argument("--no-stream", action="store_true")
    parser.add_argument("--worker-smoke", action=argparse.BooleanOptionalAction,
                        default=False,
                        help="start the local five-process synthetic worker fixture")
    parser.add_argument("--reasoning", default=None,
                        choices=["auto", "low", "medium", "high", "xhigh", "max"])
    args = parser.parse_args()

    workspace = Path(args.workspace)
    session = ChatSession(workspace, model=args.model, base_url=args.base_url,
                          context_window=args.context_window,
                          compact_budget=args.compact_budget,
                          use_journal=not args.no_journal,
                          reasoning_effort=args.reasoning)
    if args.no_stream:
        session.adapter.stream = False
    if args.reasoning:
        applied = session.set_settings({"reasoning_effort": args.reasoning})
        if applied.get("error"):
            raise SystemExit(applied["error"])
    worker_lifecycle = None
    server = None
    print(f"oi web chat: http://{args.host}:{args.port}/")
    print(f"model={session.adapter.model} base_url={session.adapter.base_url}")
    print(f"workspace={session.workspace} journal={session.journal_dir}")
    if session.capabilities is not None:
        cap = session.capabilities
        print(f"capabilities: ctx={cap.context_window_tokens} max_out={cap.max_output_tokens} "
              f"tools={cap.supports_tools} reasoning={cap.supports_reasoning} "
              f"levels={cap.reasoning_levels}")
    try:
        if args.worker_smoke:
            worker_lifecycle = WorkerSmokeLifecycle.start()
        server = serve(
            session, args.host, args.port,
            worker_status_source=(worker_lifecycle.snapshot
                                  if worker_lifecycle is not None else None),
        )
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if server is not None:
                server.server_close()
        finally:
            if worker_lifecycle is not None:
                worker_lifecycle.close()


if __name__ == "__main__":
    main()
