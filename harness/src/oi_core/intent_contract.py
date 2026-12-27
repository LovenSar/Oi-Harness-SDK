"""安全、可验收的稀疏意图切片契约。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any, Mapping


class IntentContractError(ValueError):
    """意图切片不满足可持久化或可合并契约。"""


_STATUSES = frozenset({
    "pending", "active", "verified", "rejected", "blocked", "needs_reconciliation",
})
_HASH_LENGTH = 64
_MAX_TEXT_LENGTH = 4096
_MAX_ITEMS = 64
_MAX_ITEM_LENGTH = 1024
_PROJECTION_FIELDS = (
    "schema_version", "intent_id", "parent_goal_id", "parent_intent_hash", "step_id", "objective",
    "authorization_scope", "prohibitions", "acceptance", "status", "evidence_refs",
    "unresolved", "next_action", "generation", "checkpoint_ref", "intent_hash",
    "projection_version",
)


def _text(name: str, value: Any, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise IntentContractError(f"{name} must be non-empty text")
    if len(value) > _MAX_TEXT_LENGTH:
        raise IntentContractError(f"{name} is too long")
    return value


def _hash(name: str, value: Any) -> str:
    value = _text(name, value)
    if (len(value) != _HASH_LENGTH
            or any(char not in "0123456789abcdef" for char in value)):
        raise IntentContractError(f"{name} must be a lowercase SHA-256 digest")
    return value


def _items(name: str, value: Any, *, required: bool, sorted_items: bool) -> tuple[str, ...]:
    if not isinstance(value, tuple):
        raise IntentContractError(f"{name} must be a tuple of strings")
    if required and not value:
        raise IntentContractError(f"{name} must be non-empty")
    if len(value) > _MAX_ITEMS:
        raise IntentContractError(f"{name} has too many items")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise IntentContractError(f"{name} must contain non-empty strings")
    if any(len(item) > _MAX_ITEM_LENGTH for item in value):
        raise IntentContractError(f"{name} contains an item that is too long")
    if len(set(value)) != len(value):
        raise IntentContractError(f"{name} must not contain duplicates")
    if sorted_items and tuple(sorted(value)) != value:
        raise IntentContractError(f"{name} must be sorted")
    return value


@dataclass(frozen=True)
class IntentSlice:
    """顾问下发给工程师的一个最小、可验收工作闭环。"""

    intent_id: str
    parent_goal_id: str
    parent_intent_hash: str
    step_id: str
    objective: str
    authorization_scope: tuple[str, ...]
    prohibitions: tuple[str, ...]
    acceptance: str
    status: str = "pending"
    evidence_refs: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()
    next_action: str = ""
    generation: int = 0
    checkpoint_ref: str = ""
    schema_version: int = 1
    projection_version: int = 1
    intent_hash: str = ""

    def __post_init__(self) -> None:
        for name in ("intent_id", "parent_goal_id", "step_id", "objective", "acceptance"):
            _text(name, getattr(self, name))
        _hash("parent_intent_hash", self.parent_intent_hash)
        _items("authorization_scope", self.authorization_scope, required=True, sorted_items=True)
        _items("prohibitions", self.prohibitions, required=True, sorted_items=True)
        _items("evidence_refs", self.evidence_refs, required=False, sorted_items=False)
        _items("unresolved", self.unresolved, required=False, sorted_items=False)
        _text("next_action", self.next_action, allow_empty=True)
        _text("checkpoint_ref", self.checkpoint_ref, allow_empty=True)
        if self.status not in _STATUSES:
            raise IntentContractError(f"unsupported intent slice status: {self.status!r}")
        if type(self.generation) is not int or self.generation < 0:
            raise IntentContractError("generation must be a non-negative integer")
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise IntentContractError("unsupported intent slice schema version")
        if type(self.projection_version) is not int or self.projection_version != 1:
            raise IntentContractError("unsupported intent projection version")
        expected = self._digest()
        if self.intent_hash:
            if _hash("intent_hash", self.intent_hash) != expected:
                raise IntentContractError("intent_hash does not match the canonical intent")
        else:
            object.__setattr__(self, "intent_hash", expected)

    def _canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "intent_id": self.intent_id,
            "parent_goal_id": self.parent_goal_id,
            "parent_intent_hash": self.parent_intent_hash,
            "step_id": self.step_id,
            "objective": self.objective,
            "authorization_scope": list(self.authorization_scope),
            "prohibitions": list(self.prohibitions),
            "acceptance": self.acceptance,
            "status": self.status,
            "evidence_refs": list(self.evidence_refs),
            "unresolved": list(self.unresolved),
            "next_action": self.next_action,
            "generation": self.generation,
            "checkpoint_ref": self.checkpoint_ref,
            "projection_version": self.projection_version,
        }

    def _digest(self) -> str:
        encoded = json.dumps(
            self._canonical_payload(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload()
        payload["intent_hash"] = self.intent_hash
        return payload

    def sparse_projection(self) -> dict[str, Any]:
        """返回给工程师的最小闭环投影，不携带全局Goal或原始工具输出。"""
        payload = self.to_dict()
        return {name: payload[name] for name in _PROJECTION_FIELDS}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "IntentSlice":
        if not isinstance(value, Mapping):
            raise IntentContractError("intent slice must be an object")
        expected = set(cls.__dataclass_fields__)
        if set(value) != expected:
            raise IntentContractError("intent slice fields do not match its contract")
        try:
            converted = dict(value)
            for name in ("authorization_scope", "prohibitions", "evidence_refs", "unresolved"):
                items = converted[name]
                if not isinstance(items, (list, tuple)):
                    raise IntentContractError(f"{name} must be an array")
                converted[name] = tuple(items)
            return cls(**converted)
        except KeyError as exc:
            raise IntentContractError(f"intent slice is missing {exc.args[0]}") from exc


def can_merge_intent_slice(
    intent_slice: IntentSlice,
    parent_intent_hash: str,
    parent_generation: int,
) -> bool:
    """只有经过验收的小闭环才能推进父Goal进度。"""
    if not isinstance(intent_slice, IntentSlice):
        return False
    if intent_slice.status != "verified" or not intent_slice.evidence_refs:
        return False
    if intent_slice.unresolved:
        return False
    if (not isinstance(parent_intent_hash, str)
            or intent_slice.parent_intent_hash != parent_intent_hash):
        return False
    if type(parent_generation) is not int or parent_generation < 0:
        return False
    return intent_slice.generation == parent_generation


__all__ = ["IntentContractError", "IntentSlice", "can_merge_intent_slice"]
