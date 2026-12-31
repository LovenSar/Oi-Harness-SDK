"""Secret-free descriptors for deterministic parent Goal verifiers.

Only an identity, version and rubric digest are persisted.  The callable stays
in a process-local, explicitly supplied registry and is never serialized.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence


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


@dataclass(frozen=True)
class _VerifierFactory:
    verifier_id: str
    version: str
    evidence_refs: tuple[str, ...]
    factory: Callable[[], Callable[[Mapping[str, Any]], Any]]


class VerifierFactoryRegistry:
    """Process-local factories for Rubric-bound verifiers created after planning.

    A descriptor includes the model-generated Rubric hash, so it cannot be
    registered before the advisor returns.  Factories declare which canonical
    evidence references they implement and build a deterministic callable only
    after that hash is known.  Ambiguous matches fail closed.
    """

    def __init__(self) -> None:
        self._entries: list[_VerifierFactory] = []

    def register(
        self,
        *,
        verifier_id: str,
        version: str,
        evidence_refs: Sequence[str],
        factory: Callable[[], Callable[[Mapping[str, Any]], Any]],
    ) -> None:
        for name, value in (("verifier_id", verifier_id), ("version", version)):
            if (not isinstance(value, str) or not value.strip()
                    or value != value.strip() or len(value) > 200):
                raise ValueError(f"{name} must be bounded non-empty text")
        if not callable(factory):
            raise TypeError("factory must be callable")
        if (isinstance(evidence_refs, (str, bytes))
                or not isinstance(evidence_refs, Sequence)):
            raise ValueError("evidence_refs must be a sequence")
        refs = tuple(evidence_refs)
        if (
            not refs
            or any(
                not isinstance(ref, str)
                or not ref.startswith("verifier:")
                or len(ref) <= len("verifier:")
                or len(ref) > 512
                for ref in refs
            )
            or len(set(refs)) != len(refs)
        ):
            raise ValueError(
                "evidence_refs must contain unique canonical verifier references"
            )
        normalized = tuple(sorted(refs))
        existing_refs = {
            ref
            for entry in self._entries
            for ref in entry.evidence_refs
        }
        if existing_refs.intersection(normalized):
            raise ValueError("evidence reference already has a verifier factory")
        if any(
            entry.verifier_id == verifier_id and entry.version == version
            for entry in self._entries
        ):
            raise ValueError("verifier factory identity is already registered")
        self._entries.append(_VerifierFactory(
            verifier_id=verifier_id,
            version=version,
            evidence_refs=normalized,
            factory=factory,
        ))

    def build(
        self,
        *,
        required_refs: Sequence[str],
        rubric_hash: str,
        expected_descriptor: VerifierDescriptor | None = None,
    ) -> tuple[VerifierDescriptor, Callable[[Mapping[str, Any]], Any]] | None:
        if (isinstance(required_refs, (str, bytes))
                or not isinstance(required_refs, Sequence)
                or not required_refs
                or any(not isinstance(ref, str) for ref in required_refs)):
            return None
        required = set(required_refs)
        matches = [
            entry for entry in self._entries
            if required.issubset(entry.evidence_refs)
        ]
        if len(matches) != 1:
            return None
        selected = matches[0]
        try:
            descriptor = VerifierDescriptor(
                selected.verifier_id, selected.version, rubric_hash)
        except ValueError:
            return None
        if (expected_descriptor is not None
                and descriptor != expected_descriptor):
            return None
        try:
            verifier = selected.factory()
        except Exception:
            return None
        if not callable(verifier):
            return None
        return descriptor, verifier
