"""Structured model-response confirmation for a Goal context handoff.

The confirmation is an acknowledgement of the bounded engineer contract, not
an acceptance grade.  It is parsed from one JSON response and then compared
with values recomputed from the current IntentSlice and EngineerTaskEnvelope.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping

from .context_handoff import ContextHandoff
from .engineer_envelope import EngineerTaskEnvelope
from .intent_contract import IntentSlice


class HandoffConfirmationError(ValueError):
    """A model response is not a valid structured handoff confirmation."""


_MAX_RESPONSE_CHARS = 131072
_MAX_TEXT_CHARS = 4096
_MAX_ITEMS = 64
_MAX_ITEM_CHARS = 1024
_SHA256_HEX = frozenset("0123456789abcdef")
_MODEL_FIELDS = (
    "schema_version",
    "handoff_id",
    "generation",
    "intent_hash",
    "envelope_hash",
    "objective",
    "acceptance",
    "authorization_scope",
    "prohibitions",
    "completed",
    "unresolved",
    "next_action",
    "rubric_versions",
)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise HandoffConfirmationError("handoff response has duplicate keys")
        value[key] = item
    return value


def _text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise HandoffConfirmationError(f"{name} must be text")
    if len(value) > _MAX_TEXT_CHARS:
        raise HandoffConfirmationError(f"{name} is too long")
    return value


def _digest(name: str, value: Any) -> str:
    value = _text(name, value)
    if len(value) != 64 or any(char not in _SHA256_HEX for char in value):
        raise HandoffConfirmationError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _items(name: str, value: Any) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise HandoffConfirmationError(f"{name} must be a tuple of strings")
    if len(value) > _MAX_ITEMS:
        raise HandoffConfirmationError(f"{name} has too many items")
    if any(not isinstance(item, str) or not item.strip()
           or len(item) > _MAX_ITEM_CHARS for item in value):
        raise HandoffConfirmationError(f"{name} contains invalid items")
    return value


@dataclass(frozen=True)
class HandoffRubricVersion:
    """One rubric identity and version acknowledged by the engineer."""

    rubric_id: str
    rubric_version: int

    def __post_init__(self) -> None:
        _text("rubric_id", self.rubric_id)
        if type(self.rubric_version) is not int or self.rubric_version < 1:
            raise HandoffConfirmationError(
                "rubric_version must be a positive integer"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rubric_id": self.rubric_id,
            "rubric_version": self.rubric_version,
        }

    @classmethod
    def from_raw(cls, value: Any) -> "HandoffRubricVersion":
        if not isinstance(value, Mapping) or set(value) != {
                "rubric_id", "rubric_version"}:
            raise HandoffConfirmationError(
                "rubric_versions items must contain rubric_id and rubric_version"
            )
        return cls(value["rubric_id"], value["rubric_version"])


@dataclass(frozen=True)
class HandoffConfirmation:
    """Exact acknowledgement derived from one model response.

    ``completed`` contains only evidence references already marked verified by
    the advisor.  An engineer cannot promote an unresolved item by listing it
    here because the control plane compares the response with the current
    contract before persisting confirmation.
    """

    handoff_id: str
    generation: int
    intent_hash: str
    envelope_hash: str
    objective: str
    acceptance: str
    authorization_scope: tuple[str, ...]
    prohibitions: tuple[str, ...]
    completed: tuple[str, ...]
    unresolved: tuple[str, ...]
    next_action: str
    rubric_versions: tuple[HandoffRubricVersion, ...]
    schema_version: int = 1
    confirmation_sha256: str = ""

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise HandoffConfirmationError("unsupported confirmation schema_version")
        _text("handoff_id", self.handoff_id)
        if type(self.generation) is not int or self.generation < 0:
            raise HandoffConfirmationError(
                "generation must be a non-negative integer"
            )
        _digest("intent_hash", self.intent_hash)
        _digest("envelope_hash", self.envelope_hash)
        _text("objective", self.objective)
        _text("acceptance", self.acceptance)
        _items("authorization_scope", self.authorization_scope)
        _items("prohibitions", self.prohibitions)
        _items("completed", self.completed)
        _items("unresolved", self.unresolved)
        _text("next_action", self.next_action, allow_empty=True)
        if (not isinstance(self.rubric_versions, tuple)
                or not self.rubric_versions
                or any(not isinstance(item, HandoffRubricVersion)
                       for item in self.rubric_versions)):
            raise HandoffConfirmationError(
                "rubric_versions must contain HandoffRubricVersion items"
            )
        ids = tuple(item.rubric_id for item in self.rubric_versions)
        if len(set(ids)) != len(ids) or tuple(sorted(ids)) != ids:
            raise HandoffConfirmationError(
                "rubric_versions ids must be unique and sorted"
            )
        expected = self._digest()
        if self.confirmation_sha256:
            if self.confirmation_sha256 != expected:
                raise HandoffConfirmationError(
                    "confirmation_sha256 does not match canonical content"
                )
        else:
            object.__setattr__(self, "confirmation_sha256", expected)

    def _canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "handoff_id": self.handoff_id,
            "generation": self.generation,
            "intent_hash": self.intent_hash,
            "envelope_hash": self.envelope_hash,
            "objective": self.objective,
            "acceptance": self.acceptance,
            "authorization_scope": list(self.authorization_scope),
            "prohibitions": list(self.prohibitions),
            "completed": list(self.completed),
            "unresolved": list(self.unresolved),
            "next_action": self.next_action,
            "rubric_versions": [
                item.to_dict() for item in self.rubric_versions
            ],
        }

    def _digest(self) -> str:
        encoded = json.dumps(
            self._canonical_payload(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_model_payload(self) -> dict[str, Any]:
        """Return the exact JSON object a handoff response must contain."""
        return self._canonical_payload()

    @staticmethod
    def model_response_fields() -> tuple[str, ...]:
        """Return the exact top-level keys accepted from a model response."""
        return _MODEL_FIELDS

    def to_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload()
        payload["confirmation_sha256"] = self.confirmation_sha256
        return payload

    def same_contract(self, other: "HandoffConfirmation") -> bool:
        return (
            isinstance(other, HandoffConfirmation)
            and self.to_dict() == other.to_dict()
        )

    @classmethod
    def for_contract(
            cls,
            handoff: ContextHandoff,
            intent_slice: IntentSlice,
            engineer_envelope: EngineerTaskEnvelope,
    ) -> "HandoffConfirmation":
        """Recompute the only confirmation valid for this engineer contract."""
        if not isinstance(handoff, ContextHandoff):
            raise TypeError("handoff must be a ContextHandoff")
        if not isinstance(intent_slice, IntentSlice):
            raise TypeError("intent_slice must be an IntentSlice")
        if not isinstance(engineer_envelope, EngineerTaskEnvelope):
            raise TypeError("engineer_envelope must be an EngineerTaskEnvelope")
        if (engineer_envelope.intent_slice.intent_hash
                != intent_slice.intent_hash):
            raise HandoffConfirmationError(
                "engineer envelope does not bind the active intent"
            )
        if handoff.sparse_intent_hash != intent_slice.intent_hash:
            raise HandoffConfirmationError(
                "context handoff does not bind the active intent"
            )
        if handoff.source_generation != intent_slice.generation:
            raise HandoffConfirmationError(
                "context handoff generation does not match the active intent"
            )
        completed = (
            intent_slice.evidence_refs
            if intent_slice.status == "verified"
            else ()
        )
        return cls(
            handoff_id=handoff.handoff_id,
            generation=intent_slice.generation,
            intent_hash=intent_slice.intent_hash,
            envelope_hash=engineer_envelope.envelope_hash,
            objective=intent_slice.objective,
            acceptance=intent_slice.acceptance,
            authorization_scope=intent_slice.authorization_scope,
            prohibitions=intent_slice.prohibitions,
            completed=completed,
            unresolved=intent_slice.unresolved,
            next_action=intent_slice.next_action,
            rubric_versions=tuple(
                HandoffRubricVersion(item.rubric_id, item.rubric_version)
                for item in engineer_envelope.acceptance_rubric
            ),
        )

    @classmethod
    def from_model_response(cls, response_text: str) -> "HandoffConfirmation":
        """Parse one strict JSON final response without extracting prose."""
        if not isinstance(response_text, str) or not response_text.strip():
            raise HandoffConfirmationError("handoff response must be non-empty text")
        if len(response_text) > _MAX_RESPONSE_CHARS:
            raise HandoffConfirmationError("handoff response is too long")
        try:
            raw = json.loads(
                response_text, object_pairs_hook=_unique_json_object)
        except HandoffConfirmationError:
            raise
        except (TypeError, ValueError) as exc:
            raise HandoffConfirmationError(
                "handoff response must be one JSON object"
            ) from exc
        if not isinstance(raw, dict) or set(raw) != set(_MODEL_FIELDS):
            raise HandoffConfirmationError(
                "handoff response fields do not match the contract"
            )
        try:
            for name in (
                    "authorization_scope", "prohibitions", "completed",
                    "unresolved"):
                value = raw[name]
                if not isinstance(value, list) or any(
                        not isinstance(item, str) for item in value):
                    raise HandoffConfirmationError(
                        f"{name} must be an array of strings"
                    )
            raw_versions = raw["rubric_versions"]
            if not isinstance(raw_versions, list):
                raise HandoffConfirmationError(
                    "rubric_versions must be an array"
                )
            return cls(
                schema_version=raw["schema_version"],
                handoff_id=raw["handoff_id"],
                generation=raw["generation"],
                intent_hash=raw["intent_hash"],
                envelope_hash=raw["envelope_hash"],
                objective=raw["objective"],
                acceptance=raw["acceptance"],
                authorization_scope=tuple(raw["authorization_scope"]),
                prohibitions=tuple(raw["prohibitions"]),
                completed=tuple(raw["completed"]),
                unresolved=tuple(raw["unresolved"]),
                next_action=raw["next_action"],
                rubric_versions=tuple(
                    HandoffRubricVersion.from_raw(item)
                    for item in raw_versions
                ),
            )
        except KeyError as exc:
            raise HandoffConfirmationError(
                f"handoff response is missing {exc.args[0]}"
            ) from exc


__all__ = [
    "HandoffConfirmation", "HandoffConfirmationError",
    "HandoffRubricVersion",
]
