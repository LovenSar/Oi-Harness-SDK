"""Domain-neutral subtask contract, version 1.

This module owns the wire schema shared by in-process dispatchers and
out-of-process workers.  It contains data structures, validation, JSON
round-tripping and the RunStatus to canonical outcome mapping.  Scheduling,
retries, leases and completion authority stay with the domain.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

SUBTASK_CONTRACT_VERSION = 1

CANONICAL_OUTCOMES = frozenset({
    "completed", "failed", "timed_out", "cancelled", "killed",
    "blocked", "needs_reconciliation",
})

_SUMMARY_LIMIT = 2000
_SUMMARY_WITH_RESULT_REF_LIMIT = 180

# Every current RunStatus value has an explicit entry.  An unknown status
# falls back to "failed" so a new kernel status cannot claim success.
_RUN_STATUS_OUTCOMES = {
    "completed": "completed",
    "cancelled": "cancelled",
    "deadline_exceeded": "timed_out",
    "needs_reconciliation": "needs_reconciliation",
    "waiting_approval": "blocked",
    "blocked": "blocked",
    "budget_exceeded": "failed",
    "model_error": "failed",
    "max_turns": "failed",
    "protocol_error": "failed",
    "persistence_error": "failed",
    "runtime_error": "failed",
    "incomplete": "failed",
    "empty": "failed",
    "stop_hook_prevented": "failed",
    "aborted_streaming": "cancelled",
    "aborted_tools": "cancelled",
}


def outcome_for_run_status(status: str) -> str:
    """Map a kernel run status to a canonical subtask outcome."""
    if isinstance(status, Enum):
        status = status.value
    if not isinstance(status, str):
        raise ValueError("run status must be a string")
    return _RUN_STATUS_OUTCOMES.get(status, "failed")


def _check_version(value: Any) -> None:
    if type(value) is not int or value != SUBTASK_CONTRACT_VERSION:
        raise ValueError(
            f"contract_version must be {SUBTASK_CONTRACT_VERSION}")


def _check_id(name: str, value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _check_text(name: str, value: Any) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")


def _check_int(name: str, value: Any, *, allow_none: bool = True,
               positive: bool = False) -> None:
    if value is None:
        if allow_none:
            return
        raise ValueError(f"{name} is required")
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    if positive and value <= 0:
        raise ValueError(f"{name} must be greater than zero")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")


def _check_bool(name: str, value: Any) -> None:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a boolean")


def _as_limits(value: Any) -> SubtaskLimits | None:
    if value is None or isinstance(value, SubtaskLimits):
        return value
    if isinstance(value, Mapping):
        return SubtaskLimits.from_dict(value)
    raise ValueError("limits must be an object or null")


def _as_usage(value: Any) -> SubtaskUsage:
    if value is None:
        return SubtaskUsage()
    if isinstance(value, SubtaskUsage):
        return value
    if isinstance(value, Mapping):
        return SubtaskUsage.from_dict(value)
    raise ValueError("usage must be an object or null")


def _object(payload: Any, label: str) -> Mapping:
    if not isinstance(payload, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    return payload


def _required(payload: Mapping, name: str) -> Any:
    if name not in payload:
        raise ValueError(f"missing required field: {name}")
    return payload[name]


@dataclass(frozen=True)
class SubtaskLimits:
    """Ceilings handed to a child before it starts."""

    max_attempts: int | None = None
    max_model_tokens: int | None = None
    max_turns: int | None = None
    max_seconds: int | None = None
    deadline_epoch: float | None = None

    def __post_init__(self) -> None:
        _check_int("max_attempts", self.max_attempts)
        _check_int("max_model_tokens", self.max_model_tokens)
        _check_int("max_turns", self.max_turns, positive=True)
        _check_int("max_seconds", self.max_seconds, positive=True)
        epoch = self.deadline_epoch
        if epoch is not None:
            if type(epoch) not in (int, float):
                raise ValueError("deadline_epoch must be a number")
            if not epoch >= 0:
                raise ValueError("deadline_epoch must be non-negative")
            object.__setattr__(self, "deadline_epoch", float(epoch))

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "max_model_tokens": self.max_model_tokens,
            "max_turns": self.max_turns,
            "max_seconds": self.max_seconds,
            "deadline_epoch": self.deadline_epoch,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SubtaskLimits:
        data = _object(payload, "SubtaskLimits")
        return cls(
            max_attempts=data.get("max_attempts"),
            max_model_tokens=data.get("max_model_tokens"),
            max_turns=data.get("max_turns"),
            max_seconds=data.get("max_seconds"),
            deadline_epoch=data.get("deadline_epoch"),
        )


@dataclass(frozen=True)
class SubtaskGrant:
    """What a parent hands to a child before the child runs."""

    contract_version: int
    child_id: str
    parent_id: str
    depth: int
    limits: SubtaskLimits

    def __post_init__(self) -> None:
        _check_version(self.contract_version)
        _check_id("child_id", self.child_id)
        _check_id("parent_id", self.parent_id)
        _check_int("depth", self.depth, allow_none=False)
        if not isinstance(self.limits, SubtaskLimits):
            raise ValueError("limits must be a SubtaskLimits instance")

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "child_id": self.child_id,
            "parent_id": self.parent_id,
            "depth": self.depth,
            "limits": self.limits.to_dict(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SubtaskGrant:
        data = _object(payload, "SubtaskGrant")
        return cls(
            contract_version=_required(data, "contract_version"),
            child_id=_required(data, "child_id"),
            parent_id=_required(data, "parent_id"),
            depth=_required(data, "depth"),
            limits=_as_limits(_required(data, "limits")),
        )


@dataclass(frozen=True)
class SubtaskUsage:
    """Observed child usage.

    ``usage_complete`` is false when some counters were never reported.  A
    None counter stays None and must not be read as zero.
    """

    attempts: int | None = None
    tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    tool_uses: int | None = None
    duration_ms: int | None = None
    usage_complete: bool = False

    def __post_init__(self) -> None:
        for name in ("attempts", "tokens", "input_tokens", "output_tokens",
                     "tool_uses", "duration_ms"):
            _check_int(name, getattr(self, name))
        _check_bool("usage_complete", self.usage_complete)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempts": self.attempts,
            "tokens": self.tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "tool_uses": self.tool_uses,
            "duration_ms": self.duration_ms,
            "usage_complete": self.usage_complete,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SubtaskUsage:
        data = _object(payload, "SubtaskUsage")
        return cls(
            attempts=data.get("attempts"),
            tokens=data.get("tokens"),
            input_tokens=data.get("input_tokens"),
            output_tokens=data.get("output_tokens"),
            tool_uses=data.get("tool_uses"),
            duration_ms=data.get("duration_ms"),
            usage_complete=data.get("usage_complete", False),
        )


@dataclass(frozen=True)
class SubtaskReceipt:
    """What a parent receives after a child reaches a terminal state."""

    contract_version: int
    child_id: str
    parent_id: str
    run_id: str
    session_id: str = ""
    outcome: str = "failed"
    reason: str = ""
    retryable: bool | None = None
    summary: str = ""
    result_ref: str = ""
    usage: SubtaskUsage = SubtaskUsage()
    limits: SubtaskLimits | None = None
    domain: str = ""
    domain_status: str = ""

    def __post_init__(self) -> None:
        _check_version(self.contract_version)
        _check_id("child_id", self.child_id)
        _check_id("parent_id", self.parent_id)
        _check_id("run_id", self.run_id)
        for name in ("session_id", "reason", "summary", "result_ref",
                     "domain", "domain_status"):
            _check_text(name, getattr(self, name))
        if not isinstance(self.outcome, str) or self.outcome not in CANONICAL_OUTCOMES:
            raise ValueError("outcome must be a canonical outcome")
        if self.retryable is not None and type(self.retryable) is not bool:
            raise ValueError("retryable must be a boolean or null")
        if not isinstance(self.usage, SubtaskUsage):
            raise ValueError("usage must be a SubtaskUsage instance")
        if self.limits is not None and not isinstance(self.limits, SubtaskLimits):
            raise ValueError("limits must be a SubtaskLimits instance")
        limit = (_SUMMARY_WITH_RESULT_REF_LIMIT if self.result_ref
                 else _SUMMARY_LIMIT)
        object.__setattr__(self, "summary", self.summary[:limit])

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "child_id": self.child_id,
            "parent_id": self.parent_id,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "outcome": self.outcome,
            "reason": self.reason,
            "retryable": self.retryable,
            "summary": self.summary,
            "result_ref": self.result_ref,
            "usage": self.usage.to_dict(),
            "limits": None if self.limits is None else self.limits.to_dict(),
            "domain": self.domain,
            "domain_status": self.domain_status,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> SubtaskReceipt:
        data = _object(payload, "SubtaskReceipt")
        return cls(
            contract_version=_required(data, "contract_version"),
            child_id=_required(data, "child_id"),
            parent_id=_required(data, "parent_id"),
            run_id=_required(data, "run_id"),
            session_id=data.get("session_id", ""),
            outcome=data.get("outcome", "failed"),
            reason=data.get("reason", ""),
            retryable=data.get("retryable"),
            summary=data.get("summary", ""),
            result_ref=data.get("result_ref", ""),
            usage=_as_usage(data.get("usage")),
            limits=_as_limits(data.get("limits")),
            domain=data.get("domain", ""),
            domain_status=data.get("domain_status", ""),
        )
