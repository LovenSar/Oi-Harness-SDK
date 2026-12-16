"""CTF router core: contracts, board, scheduler, stagnation, handoff."""
from __future__ import annotations

from adapters.ctf.ctf_router.board import CTFRouterBoard, RouterBoard
from adapters.ctf.ctf_router.capacity import (
    CapacityDecision, calculate_worker_capacity, parse_worker_memory_mb,
    resolve_worker_capacity,
)
from adapters.ctf.ctf_router.contracts import (
    ACTIONS, ACTION_ASSIGN, ACTION_CLOSE, ACTION_CONTINUE, ACTION_ESCALATE,
    ACTION_EXTEND, ACTION_HANDOFF, ACTION_PARK, ACTION_VERIFY, BoardError,
    Budget, Challenge, CHALLENGE_STATUSES, DEFAULT_INPUT_TOKEN_BUDGET,
    DEFAULT_LEASE_TTL_SECONDS, DEFAULT_TOOL_CALL_BUDGET, DuplicateIntentError,
    EXTENSION_RATIO, Fact, FlagCandidate, GLOBAL_RESERVE_RATIO, HandoffDossier,
    HandoffViolation, Intent, INTENT_STATUSES, Lease, LEASE_STATUSES,
    LeaseConflictError, LeaseLimitError, MAX_ACTIVE_LEASES,
    MAX_BUDGET_EXTENSIONS, MAX_WORKER_SLOTS, DEFAULT_WORKER_SLOTS,
    REPORT_STATUSES, RouterDecision,
    RouterError, TERMINAL_CHALLENGE_STATUSES, WorkerReport,
    budget_seconds_for, difficulty_rank, expected_seconds_for,
)
from adapters.ctf.ctf_router.handoff import build_dossier, dossier_json, signature_allowed, validate_new_intent
from adapters.ctf.ctf_router.scheduler import Scheduler, priority_score
from adapters.ctf.ctf_router.stagnation import (
    CONTEXT_PRESSURE_RATIO, EXTEND_NEAR_RATIO, NO_PROGRESS_CALL_LIMIT,
    Signals, StagnationSignals, decide, evaluate, threshold_for,
)

__all__ = [
    "ACTIONS", "ACTION_ASSIGN", "ACTION_CLOSE", "ACTION_CONTINUE",
    "ACTION_ESCALATE", "ACTION_EXTEND", "ACTION_HANDOFF", "ACTION_PARK",
    "ACTION_VERIFY", "BoardError", "Budget", "CapacityDecision",
    "CTFRouterBoard", "Challenge",
    "CHALLENGE_STATUSES", "CONTEXT_PRESSURE_RATIO",
    "DEFAULT_INPUT_TOKEN_BUDGET", "DEFAULT_LEASE_TTL_SECONDS",
    "DEFAULT_TOOL_CALL_BUDGET", "DuplicateIntentError", "EXTENSION_RATIO",
    "EXTEND_NEAR_RATIO", "Fact", "FlagCandidate", "GLOBAL_RESERVE_RATIO",
    "HandoffDossier", "HandoffViolation", "Intent", "INTENT_STATUSES", "Lease",
    "LEASE_STATUSES", "LeaseConflictError", "LeaseLimitError",
    "MAX_ACTIVE_LEASES", "MAX_BUDGET_EXTENSIONS", "MAX_WORKER_SLOTS",
    "DEFAULT_WORKER_SLOTS",
    "NO_PROGRESS_CALL_LIMIT", "REPORT_STATUSES", "RouterBoard",
    "RouterDecision", "RouterError", "Scheduler", "Signals",
    "StagnationSignals", "TERMINAL_CHALLENGE_STATUSES", "WorkerReport",
    "budget_seconds_for", "build_dossier", "decide", "difficulty_rank",
    "dossier_json", "evaluate", "expected_seconds_for", "priority_score",
    "calculate_worker_capacity", "parse_worker_memory_mb",
    "resolve_worker_capacity",
    "signature_allowed", "threshold_for", "validate_new_intent",
]
