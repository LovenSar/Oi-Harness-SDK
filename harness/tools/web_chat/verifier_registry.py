"""Secret-free descriptors for deterministic parent Goal verifiers.

Only an identity, version and rubric digest are persisted.  The callable stays
in a process-local, explicitly supplied registry and is never serialized.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class VerifierDescriptor:
    verifier_id: str
    version: str
    rubric_hash: str

    def __post_init__(self) -> None:
        for name in ("verifier_id", "version", "rubric_hash"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty text")
        if (len(self.rubric_hash) != 64
                or any(c not in "0123456789abcdef" for c in self.rubric_hash)):
            raise ValueError("rubric_hash must be a lowercase SHA-256 digest")

    def to_dict(self) -> dict[str, str]:
        return {
            "verifier_id": self.verifier_id,
            "version": self.version,
            "rubric_hash": self.rubric_hash,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "VerifierDescriptor":
        if not isinstance(value, Mapping):
            raise ValueError("verifier descriptor must be an object")
        return cls(
            verifier_id=value.get("verifier_id", ""),
            version=value.get("version", ""),
            rubric_hash=value.get("rubric_hash", ""),
        )


class VerifierRegistry:
    """Process-local allowlist mapping descriptors to deterministic callables."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str], Callable[[Mapping[str, Any]], Any]] = {}

    def register(self, descriptor: VerifierDescriptor,
                 verifier: Callable[[Mapping[str, Any]], Any]) -> None:
        if not isinstance(descriptor, VerifierDescriptor):
            raise TypeError("descriptor must be a VerifierDescriptor")
        if not callable(verifier):
            raise TypeError("verifier must be callable")
        self._entries[(descriptor.verifier_id, descriptor.version,
                       descriptor.rubric_hash)] = verifier

    def resolve(self, descriptor: VerifierDescriptor) -> Callable[[Mapping[str, Any]], Any] | None:
        if not isinstance(descriptor, VerifierDescriptor):
            return None
        return self._entries.get((descriptor.verifier_id, descriptor.version,
                                  descriptor.rubric_hash))
