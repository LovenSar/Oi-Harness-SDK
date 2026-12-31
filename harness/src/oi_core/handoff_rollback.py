"""Restorable checkpoint for a handoff that has not been confirmed yet.

The checkpoint intentionally stores continuation metadata only.  Counters,
evidence, task binding and revisions stay in the current GoalState and are
never rewound by a rollback.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .context_handoff import ContextHandoff, ContextHandoffError


_FIELDS = frozenset({
    "for_handoff_id", "phase", "next_action", "checkpoint_ref", "reason",
    "handoff_id", "context_handoff", "handoff_confirmed",
    "handoff_confirmation_sha256", "intent_hash", "envelope_hash",
})


def _bounded_text(name: str, value: Any, limit: int) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if len(value) > limit:
        raise ValueError(f"{name} exceeds its bounded length")
    return value


def _required_sha256(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if (len(value) != 64
            or any(char not in "0123456789abcdef" for char in value)):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest")
    return value


@dataclass(frozen=True)
class HandoffRollbackCheckpoint:
    """The pre-handoff continuation state, bound to one pending handoff."""

    for_handoff_id: str
    phase: str
    next_action: str
    checkpoint_ref: str
    reason: str
    handoff_id: str
    context_handoff: ContextHandoff
    handoff_confirmed: bool
    handoff_confirmation_sha256: str
    intent_hash: str
    envelope_hash: str

    def __post_init__(self) -> None:
        _bounded_text("for_handoff_id", self.for_handoff_id, 256)
        if not self.for_handoff_id:
            raise ValueError("for_handoff_id must be non-empty")
        _bounded_text("phase", self.phase, 256)
        _bounded_text("next_action", self.next_action, 256)
        _bounded_text("checkpoint_ref", self.checkpoint_ref, 1024)
        _bounded_text("reason", self.reason, 512)
        _bounded_text("handoff_id", self.handoff_id, 256)
        if not isinstance(self.context_handoff, ContextHandoff):
            raise TypeError("context_handoff must be a ContextHandoff")
        if self.context_handoff.handoff_mode == "provider_cache":
            raise ContextHandoffError(
                "rollback checkpoint must use a persisted handoff"
            )
        if self.handoff_id != self.context_handoff.handoff_id:
            raise ValueError(
                "rollback checkpoint handoff_id must match context_handoff"
            )
        if self.for_handoff_id == self.handoff_id:
            raise ValueError(
                "rollback checkpoint must target a different handoff"
            )
        if type(self.handoff_confirmed) is not bool:
            raise TypeError("handoff_confirmed must be boolean")
        if not self.handoff_confirmed:
            raise ValueError(
                "rollback checkpoint requires a confirmed handoff"
            )
        _required_sha256(
            "handoff_confirmation_sha256",
            self.handoff_confirmation_sha256,
        )
        _required_sha256("intent_hash", self.intent_hash)
        _required_sha256("envelope_hash", self.envelope_hash)

    @classmethod
    def capture(cls, state: Any, *, for_handoff_id: str) -> "HandoffRollbackCheckpoint":
        """Snapshot only continuation fields before replacing the handoff."""
        if not isinstance(for_handoff_id, str) or not for_handoff_id:
            raise ValueError("for_handoff_id must be non-empty text")
        handoff = getattr(state, "context_handoff", None)
        if (getattr(state, "handoff_confirmed", False) is not True
                or not isinstance(handoff, ContextHandoff)):
            raise ValueError(
                "rollback checkpoint requires a confirmed context handoff"
            )
        if handoff.handoff_mode == "provider_cache":
            raise ContextHandoffError(
                "rollback checkpoint must use a persisted handoff"
            )
        payload = {
            "for_handoff_id": for_handoff_id,
            "phase": getattr(state, "phase", ""),
            "next_action": getattr(state, "next_action", ""),
            "checkpoint_ref": getattr(state, "checkpoint_ref", ""),
            "reason": getattr(state, "reason", ""),
            "handoff_id": getattr(state, "handoff_id", ""),
            "context_handoff": handoff.to_dict(),
            "handoff_confirmed": getattr(state, "handoff_confirmed", False),
            "handoff_confirmation_sha256": getattr(
                state, "handoff_confirmation_sha256", ""),
            "intent_hash": getattr(state, "intent_hash", ""),
            "envelope_hash": getattr(state, "envelope_hash", ""),
        }
        return cls.from_dict(payload)

    def to_dict(self) -> dict[str, Any]:
        return {
            "for_handoff_id": self.for_handoff_id,
            "phase": self.phase,
            "next_action": self.next_action,
            "checkpoint_ref": self.checkpoint_ref,
            "reason": self.reason,
            "handoff_id": self.handoff_id,
            "context_handoff": self.context_handoff.to_dict(),
            "handoff_confirmed": self.handoff_confirmed,
            "handoff_confirmation_sha256": self.handoff_confirmation_sha256,
            "intent_hash": self.intent_hash,
            "envelope_hash": self.envelope_hash,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "HandoffRollbackCheckpoint":
        if not isinstance(payload, Mapping) or set(payload) != _FIELDS:
            raise ValueError("handoff rollback fields do not match its contract")
        raw_handoff = payload["context_handoff"]
        try:
            handoff = ContextHandoff.from_persisted_dict(raw_handoff)
        except (TypeError, ValueError) as exc:
            raise ContextHandoffError(
                "handoff rollback context_handoff is invalid"
            ) from exc
        return cls(
            for_handoff_id=payload["for_handoff_id"],
            phase=payload["phase"],
            next_action=payload["next_action"],
            checkpoint_ref=payload["checkpoint_ref"],
            reason=payload["reason"],
            handoff_id=payload["handoff_id"],
            context_handoff=handoff,
            handoff_confirmed=payload["handoff_confirmed"],
            handoff_confirmation_sha256=payload[
                "handoff_confirmation_sha256"],
            intent_hash=payload["intent_hash"],
            envelope_hash=payload["envelope_hash"],
        )


__all__ = ["HandoffRollbackCheckpoint"]
