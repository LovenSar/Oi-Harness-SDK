"""Immutable advisor-to-engineer task envelope and binary rubric."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping

from .intent_contract import IntentSlice


class EngineerEnvelopeError(ValueError):
    """An engineer task envelope is invalid or internally inconsistent."""


def _text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise EngineerEnvelopeError(f"{name} must be non-empty text")
    if len(value) > 4096:
        raise EngineerEnvelopeError(f"{name} is too long")
    return value


def _items(name: str, value: Any, *, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise EngineerEnvelopeError(f"{name} must be a tuple of strings")
    if not allow_empty and not value:
        raise EngineerEnvelopeError(f"{name} must be non-empty")
    if len(value) > 128 or any(not isinstance(item, str) or not item.strip() for item in value):
        raise EngineerEnvelopeError(f"{name} contains invalid items")
    if len(set(value)) != len(value) or tuple(sorted(value)) != value:
        raise EngineerEnvelopeError(f"{name} must be unique and sorted")
    return value


@dataclass(frozen=True)
class BinaryRubric:
    """One deterministic 0/1 acceptance condition owned by the advisor."""

    rubric_id: str
    pass_condition: str
    required_evidence: tuple[str, ...]
    rubric_version: int = 1

    def __post_init__(self) -> None:
        _text("rubric_id", self.rubric_id)
        _text("pass_condition", self.pass_condition)
        _items("required_evidence", self.required_evidence)
        if type(self.rubric_version) is not int or self.rubric_version != 1:
            raise EngineerEnvelopeError("unsupported rubric version")

    def to_dict(self) -> dict[str, Any]:
        return {
            "rubric_id": self.rubric_id,
            "pass_condition": self.pass_condition,
            "required_evidence": list(self.required_evidence),
            "rubric_version": self.rubric_version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "BinaryRubric":
        if not isinstance(value, Mapping):
            raise EngineerEnvelopeError("binary rubric must be an object")
        if set(value) != {"rubric_id", "pass_condition", "required_evidence", "rubric_version"}:
            raise EngineerEnvelopeError("binary rubric fields do not match its contract")
        evidence = value["required_evidence"]
        if not isinstance(evidence, (list, tuple)):
            raise EngineerEnvelopeError("required_evidence must be an array")
        return cls(value["rubric_id"], value["pass_condition"], tuple(evidence), value["rubric_version"])


@dataclass(frozen=True)
class EngineerTaskEnvelope:
    """The only global-to-local contract an engineer receives."""

    task_id: str
    goal_id: str
    generation: int
    intent_slice: IntentSlice
    tool_allowlist: tuple[str, ...]
    path_allowlist: tuple[str, ...]
    acceptance_rubric: tuple[BinaryRubric, ...]
    required_evidence: tuple[str, ...]
    report_schema: str
    schema_version: int = 1
    envelope_hash: str = ""

    def __post_init__(self) -> None:
        _text("task_id", self.task_id)
        _text("goal_id", self.goal_id)
        if type(self.generation) is not int or self.generation < 0:
            raise EngineerEnvelopeError("generation must be a non-negative integer")
        if not isinstance(self.intent_slice, IntentSlice):
            raise EngineerEnvelopeError("intent_slice must be an IntentSlice")
        _items("tool_allowlist", self.tool_allowlist, allow_empty=True)
        _items("path_allowlist", self.path_allowlist)
        if (not isinstance(self.acceptance_rubric, tuple)
                or not self.acceptance_rubric
                or any(not isinstance(item, BinaryRubric) for item in self.acceptance_rubric)):
            raise EngineerEnvelopeError("acceptance_rubric must contain BinaryRubric items")
        rubric_ids = tuple(item.rubric_id for item in self.acceptance_rubric)
        if len(set(rubric_ids)) != len(rubric_ids) or tuple(sorted(rubric_ids)) != rubric_ids:
            raise EngineerEnvelopeError("acceptance_rubric ids must be unique and sorted")
        _items("required_evidence", self.required_evidence)
        _text("report_schema", self.report_schema)
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise EngineerEnvelopeError("unsupported envelope schema version")
        if self.intent_slice.parent_goal_id != self.goal_id:
            raise EngineerEnvelopeError("intent_slice parent_goal_id must match goal_id")
        if self.intent_slice.generation != self.generation:
            raise EngineerEnvelopeError("intent_slice generation must match envelope generation")
        expected = self._digest()
        if self.envelope_hash:
            if self.envelope_hash != expected:
                raise EngineerEnvelopeError("envelope_hash does not match canonical content")
        else:
            object.__setattr__(self, "envelope_hash", expected)

    def _canonical_payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal_id": self.goal_id,
            "generation": self.generation,
            "intent_slice": self.intent_slice.to_dict(),
            "tool_allowlist": list(self.tool_allowlist),
            "path_allowlist": list(self.path_allowlist),
            "acceptance_rubric": [item.to_dict() for item in self.acceptance_rubric],
            "required_evidence": list(self.required_evidence),
            "report_schema": self.report_schema,
            "schema_version": self.schema_version,
        }

    def _digest(self) -> str:
        data = json.dumps(
            self._canonical_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(data).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload()
        payload["envelope_hash"] = self.envelope_hash
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "EngineerTaskEnvelope":
        if not isinstance(value, Mapping):
            raise EngineerEnvelopeError("engineer task envelope must be an object")
        expected = set(cls.__dataclass_fields__)
        if set(value) != expected:
            raise EngineerEnvelopeError("engineer task envelope fields do not match its contract")
        intent = IntentSlice.from_dict(value["intent_slice"])
        rubric = value["acceptance_rubric"]
        if not isinstance(rubric, (list, tuple)):
            raise EngineerEnvelopeError("acceptance_rubric must be an array")
        def sequence(name: str) -> tuple[str, ...]:
            items = value[name]
            if not isinstance(items, (list, tuple)):
                raise EngineerEnvelopeError(f"{name} must be an array")
            return tuple(items)
        return cls(
            task_id=value["task_id"], goal_id=value["goal_id"], generation=value["generation"],
            intent_slice=intent,
            tool_allowlist=sequence("tool_allowlist"),
            path_allowlist=sequence("path_allowlist"),
            acceptance_rubric=tuple(BinaryRubric.from_dict(item) for item in rubric),
            required_evidence=sequence("required_evidence"),
            report_schema=value["report_schema"], envelope_hash=value["envelope_hash"],
        )


__all__ = ["BinaryRubric", "EngineerEnvelopeError", "EngineerTaskEnvelope"]
