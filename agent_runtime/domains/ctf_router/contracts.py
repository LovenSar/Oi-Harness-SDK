"""Data contracts shared by the CTF router core.

This module is dependency-free so that board, scheduler, stagnation, and
handoff can all import it without creating import cycles.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

# Router-wide limits. At least ``MIN_RESERVE_WORKERS`` of the worker slots
# stay out of the active-lease pool for handoff and replacement work.
MIN_RESERVE_WORKERS = 2
MAX_WORKER_SLOTS = 5
# Default active-lease limit and backward-compatible alias. Callers that need
# a smaller pool configure ``lease_limit``/``active_slots`` explicitly.
MAX_ACTIVE_LEASES = MAX_WORKER_SLOTS - MIN_RESERVE_WORKERS
DEFAULT_TOOL_CALL_BUDGET = 60
DEFAULT_INPUT_TOKEN_BUDGET = 200_000
DEFAULT_LEASE_TTL_SECONDS = 900
MAX_BUDGET_EXTENSIONS = 1
EXTENSION_RATIO = 0.5
GLOBAL_RESERVE_RATIO = 0.10

# Router actions.
ACTION_ASSIGN = "assign"
ACTION_CONTINUE = "continue"
ACTION_EXTEND = "extend"
ACTION_HANDOFF = "handoff"
ACTION_PARK = "park"
ACTION_CLOSE = "close"
ACTION_ESCALATE = "escalate"
ACTION_VERIFY = "verify"
ACTIONS = frozenset({
    ACTION_ASSIGN, ACTION_CONTINUE, ACTION_EXTEND, ACTION_HANDOFF,
    ACTION_PARK, ACTION_CLOSE, ACTION_ESCALATE, ACTION_VERIFY,
})

# Worker report statuses. A worker only proposes; the router decides.
REPORT_PROGRESS = "progress"
REPORT_NO_PROGRESS = "no_progress"
REPORT_STUCK = "stuck"
REPORT_SOLVED = "solved"
REPORT_BLOCKED = "blocked"
REPORT_ERROR = "error"
REPORT_STATUSES = frozenset({
    REPORT_PROGRESS, REPORT_NO_PROGRESS, REPORT_STUCK,
    REPORT_SOLVED, REPORT_BLOCKED, REPORT_ERROR,
})

# Intent statuses.
INTENT_ACTIVE = "active"
INTENT_RELEASED = "released"
INTENT_SUPERSEDED = "superseded"
INTENT_COMPLETED = "completed"
INTENT_FAILED = "failed"
INTENT_PARKED = "parked"
INTENT_STATUSES = frozenset({
    INTENT_ACTIVE, INTENT_RELEASED, INTENT_SUPERSEDED,
    INTENT_COMPLETED, INTENT_FAILED, INTENT_PARKED,
})

# Lease statuses.
LEASE_ACTIVE = "active"
LEASE_RELEASED = "released"
LEASE_EXPIRED = "expired"
LEASE_COMPLETED = "completed"
LEASE_STATUSES = frozenset({
    LEASE_ACTIVE, LEASE_RELEASED, LEASE_EXPIRED, LEASE_COMPLETED,
})

# Challenge statuses kept on the board. Solved and closed are terminal.
CHALLENGE_OPEN = "open"
CHALLENGE_LEASED = "leased"
CHALLENGE_SOLVED = "solved"
CHALLENGE_CLOSED = "closed"
CHALLENGE_PARKED = "parked"
CHALLENGE_STATUSES = frozenset({
    CHALLENGE_OPEN, CHALLENGE_LEASED, CHALLENGE_SOLVED,
    CHALLENGE_CLOSED, CHALLENGE_PARKED,
})
TERMINAL_CHALLENGE_STATUSES = frozenset({CHALLENGE_SOLVED, CHALLENGE_CLOSED})

# Fact kind vocabulary. This is the single definition in the router;
# ``handoff`` and ``context`` import it instead of keeping private copies
# (AGENTS.md: one behaviour, one implementation).
RULED_OUT_KINDS = frozenset({"ruled_out", "dead_end", "excluded", "negative"})
OPEN_QUESTION_KINDS = frozenset({"open_question", "question", "unknown"})
FLAG_CORRECT_KIND = "flag_correct"
# Kinds whose truth depends on the live environment. Everything in these sets,
# plus a plain "confirmed" claim, is a conclusion and expires with the epoch.
CONCLUSION_KINDS = RULED_OUT_KINDS | OPEN_QUESTION_KINDS
# Platform-authoritative facts. A flag receipt keeps its truth across replays,
# so these never age out.
PLATFORM_AUTHORITY_KINDS = frozenset({FLAG_CORRECT_KIND})

# Fact lifecycle statuses. ``active`` is the only status a consumer may treat
# as current evidence; ``stale`` means the environment moved on and ``reverify``
# means a reset invalidated it but the statement is kept for the next worker.
FACT_STATUS_ACTIVE = "active"
FACT_STATUS_STALE = "stale"
FACT_STATUS_REVERIFY = "reverify"
FACT_STATUSES = frozenset({
    FACT_STATUS_ACTIVE, FACT_STATUS_STALE, FACT_STATUS_REVERIFY,
})

DIFFICULTY_SECONDS = {"easy": 300, "medium": 600, "hard": 900}
MULTI_FLAG_SECONDS = 1200


def difficulty_rank(difficulty: str) -> int:
    """Rank difficulties for tie-breaking: easy, medium, hard, other."""
    return {"easy": 0, "medium": 1, "hard": 2}.get(
        str(difficulty).strip().lower(), 3)


def expected_seconds_for(difficulty: str, flag_count: int = 1) -> int:
    """Difficulty prior used for priority, budgets, and stall thresholds."""
    if int(flag_count or 1) > 1:
        return MULTI_FLAG_SECONDS
    return DIFFICULTY_SECONDS.get(str(difficulty).strip().lower(), 600)


budget_seconds_for = expected_seconds_for


class RouterError(RuntimeError):
    """Base class for router-core failures."""


class BoardError(RouterError):
    """The board rejected an operation or hit a storage error."""


class LeaseLimitError(BoardError):
    """The configured global active-lease limit would be exceeded."""


class LeaseConflictError(BoardError):
    """A challenge already has an active lease held by another worker."""


class DuplicateIntentError(BoardError):
    """An active intent with the same (challenge_code, signature) exists."""

    def __init__(self, challenge_code: str, signature: str, intent_id: str = ""):
        super().__init__(
            f"active intent {intent_id or '?'} already owns signature "
            f"{signature!r} on challenge {challenge_code!r}")
        self.challenge_code = challenge_code
        self.signature = signature
        self.intent_id = intent_id


class HandoffViolation(RouterError):
    """A replacement worker proposed a hypothesis that was already tried."""


@dataclass(frozen=True, slots=True)
class Challenge:
    code: str
    difficulty: str = "easy"
    points: int = 0
    flag_count: int = 1
    correct_flags: int = 0
    container_status: str = "stopped"
    container_addr: str | Mapping[str, Any] | None = None
    description: str = ""
    # Router-local state, never reset by a platform listing sync.
    status: str = CHALLENGE_OPEN
    assigned_worker: str | None = None
    lease_id: str | None = None
    # Environment identity. ``instance_id`` is the platform instance handle last
    # observed; ``epoch`` increments whenever that handle changes or a replay
    # reopens the challenge, which invalidates conclusion facts recorded under
    # the old environment.
    instance_id: str = ""
    epoch: int = 0

    def __post_init__(self) -> None:
        for name in ("points", "flag_count", "correct_flags", "epoch"):
            object.__setattr__(self, name, int(getattr(self, name)))
        object.__setattr__(self, "code", str(self.code))
        object.__setattr__(self, "instance_id", str(self.instance_id or ""))
        object.__setattr__(self, "difficulty",
                           str(self.difficulty).strip().lower() or "easy")


@dataclass(frozen=True, slots=True)
class Intent:
    intent_id: str
    challenge_code: str
    worker_id: str
    hypothesis: str
    technique: str
    signature: str
    status: str = INTENT_ACTIVE
    started_at: float = 0.0
    last_progress_at: float = 0.0
    evidence_refs: tuple[str, ...] = ()
    # Environment epoch the attempt belongs to. An attempt tried in an older
    # environment no longer blocks a replacement worker in the current one.
    epoch: int = 0

    def __post_init__(self) -> None:
        if self.status not in INTENT_STATUSES:
            raise ValueError(f"unknown intent status: {self.status!r}")
        object.__setattr__(self, "evidence_refs",
                           _as_tuple(self.evidence_refs))
        object.__setattr__(self, "epoch", int(self.epoch))


@dataclass(frozen=True, slots=True)
class Fact:
    fact_id: str
    challenge_code: str
    kind: str
    statement: str
    evidence_ref: str = ""
    source_worker: str = ""
    confidence: float = 1.0
    created_at: float = 0.0
    # Environment epoch the fact was observed in, and its lifecycle status.
    # A fact is only current evidence while ``status == "active"``.
    epoch: int = 0
    status: str = FACT_STATUS_ACTIVE

    def __post_init__(self) -> None:
        object.__setattr__(self, "confidence", float(self.confidence))
        object.__setattr__(self, "epoch", int(self.epoch))
        if self.status not in FACT_STATUSES:
            raise ValueError(f"unknown fact status: {self.status!r}")

    @property
    def is_conclusion(self) -> bool:
        """True when the statement is an inference, not a platform receipt.

        Everything except a platform-authority receipt (an accepted flag) is a
        conclusion: it was observed in one environment and must carry an
        evidence reference and expire when that environment is replaced.
        """
        return str(self.kind or "").strip().lower() not in PLATFORM_AUTHORITY_KINDS


@dataclass(frozen=True, slots=True)
class FlagCandidate:
    value: str
    question_id: str = ""
    evidence_ref: str = ""
    source_call_id: str = ""


@dataclass(frozen=True, slots=True)
class WorkerReport:
    worker_id: str
    challenge_code: str
    intent_id: str
    status: str
    facts: tuple[Fact, ...] = ()
    flags: tuple[FlagCandidate, ...] = ()
    commands: tuple[str, ...] = ()
    output_summary: str = ""
    context_tokens: int = 0
    elapsed_seconds: float = 0.0
    next_hypothesis: str = ""
    artifacts: tuple[str, ...] = ()
    # Optional SubtaskReceipt payload. Workers outside this process write it
    # into ``result.json``; the supervisor validates it and prefers its usage
    # counters over the legacy fields.
    receipt: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.status not in REPORT_STATUSES:
            raise ValueError(f"unknown worker report status: {self.status!r}")
        if self.receipt is not None:
            if not isinstance(self.receipt, Mapping):
                raise ValueError("receipt must be a mapping or None")
            object.__setattr__(self, "receipt", dict(self.receipt))
        object.__setattr__(self, "facts", tuple(
            Fact(**item) if isinstance(item, Mapping) else item
            for item in _as_tuple(self.facts)))
        object.__setattr__(self, "flags", tuple(
            FlagCandidate(**item) if isinstance(item, Mapping) else item
            for item in _as_tuple(self.flags)))
        object.__setattr__(self, "commands", _as_tuple(self.commands))
        object.__setattr__(self, "artifacts", _as_tuple(self.artifacts))
        object.__setattr__(self, "context_tokens", int(self.context_tokens))
        object.__setattr__(self, "elapsed_seconds", float(self.elapsed_seconds))


@dataclass(frozen=True, slots=True)
class HandoffDossier:
    challenge_code: str = ""
    difficulty: str = "medium"
    points: int = 0
    container_addr: str | Mapping[str, Any] | None = None
    confirmed_facts: tuple[Fact, ...] = ()
    ruled_out: tuple[str, ...] = ()
    commands_tried: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    current_hypothesis: str = ""
    remaining_budget: Mapping[str, Any] = field(default_factory=dict)
    avoid_repeating: tuple[str, ...] = ()
    context_summary: str = ""
    context_dropped: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "confirmed_facts", tuple(
            Fact(**item) if isinstance(item, Mapping) else item
            for item in _as_tuple(self.confirmed_facts)))
        for name in ("ruled_out", "commands_tried", "open_questions",
                     "avoid_repeating"):
            object.__setattr__(self, name, _as_tuple(getattr(self, name)))
        object.__setattr__(self, "remaining_budget",
                           dict(self.remaining_budget or {}))
        object.__setattr__(self, "points", int(self.points))
        object.__setattr__(self, "context_summary", str(self.context_summary or ""))
        object.__setattr__(self, "context_dropped",
                           {str(key): int(value) for key, value in
                            dict(self.context_dropped or {}).items()})

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenge_code": self.challenge_code,
            "difficulty": self.difficulty,
            "points": self.points,
            "container_addr": self.container_addr,
            "confirmed_facts": [_fact_dict(fact)
                                for fact in self.confirmed_facts],
            "ruled_out": list(self.ruled_out),
            "commands_tried": list(self.commands_tried),
            "open_questions": list(self.open_questions),
            "current_hypothesis": self.current_hypothesis,
            "remaining_budget": dict(self.remaining_budget),
            "avoid_repeating": list(self.avoid_repeating),
            "context_summary": self.context_summary,
            "context_dropped": dict(self.context_dropped),
        }


@dataclass(frozen=True, slots=True)
class RouterDecision:
    action: str
    challenge_code: str = ""
    worker_id: str = ""
    reason: str = ""
    budget_seconds: int | None = None
    handoff_to: str | None = None
    lens: str | None = None

    def __post_init__(self) -> None:
        if self.action not in ACTIONS:
            raise ValueError(f"unknown router action: {self.action!r}")
        if self.budget_seconds is not None:
            object.__setattr__(self, "budget_seconds", int(self.budget_seconds))

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "challenge_code": self.challenge_code,
            "worker_id": self.worker_id,
            "reason": self.reason,
            "budget_seconds": self.budget_seconds,
            "handoff_to": self.handoff_to,
            "lens": self.lens,
        }


@dataclass(frozen=True, slots=True)
class Lease:
    lease_id: str
    challenge_code: str
    worker_id: str
    acquired_at: float
    expires_at: float
    status: str = LEASE_ACTIVE

    def __post_init__(self) -> None:
        if self.status not in LEASE_STATUSES:
            raise ValueError(f"unknown lease status: {self.status!r}")


@dataclass(frozen=True, slots=True)
class Budget:
    challenge_code: str
    max_seconds: int
    max_tool_calls: int = DEFAULT_TOOL_CALL_BUDGET
    max_input_tokens: int = DEFAULT_INPUT_TOKEN_BUDGET
    used_seconds: float = 0.0
    used_tool_calls: int = 0
    used_input_tokens: int = 0
    extensions: int = 0

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, float(self.max_seconds) - float(self.used_seconds))

    @property
    def remaining_tool_calls(self) -> int:
        return max(0, int(self.max_tool_calls) - int(self.used_tool_calls))

    @property
    def remaining_input_tokens(self) -> int:
        return max(0, int(self.max_input_tokens) - int(self.used_input_tokens))


def _as_tuple(values: Any) -> tuple:
    if values is None:
        return ()
    if isinstance(values, str):
        return (values,)
    return tuple(values)


def _fact_dict(fact: Fact) -> dict[str, Any]:
    return {
        "fact_id": fact.fact_id,
        "challenge_code": fact.challenge_code,
        "kind": fact.kind,
        "statement": fact.statement,
        "evidence_ref": fact.evidence_ref,
        "source_worker": fact.source_worker,
        "confidence": fact.confidence,
        "created_at": fact.created_at,
        "epoch": fact.epoch,
        "status": fact.status,
    }
