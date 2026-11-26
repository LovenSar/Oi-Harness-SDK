"""Domain capabilities the core kernel asks for instead of importing them.

The kernel must not know which domain runs on top of it. Anything a domain
wants the kernel to read from the workspace arrives through these callables,
so the same kernel serves CTF, research, and any future adapter.

Every capability is optional. A missing capability means the core has nothing
domain-specific to contribute, which is the normal case for a generic run.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Protocol, Sequence

from .contracts import NullRetainedValuePolicy, RetainedValuePolicy


class LedgerWeightsProvider(Protocol):
    """Return external token weights keyed by durable note text."""

    def __call__(self, workspace: str) -> Mapping[str, int]: ...


class NoteSummaryProvider(Protocol):
    """Return a bounded, request-local view of persisted notes."""

    def __call__(self, workspace: str) -> str: ...


class WorldStateProvider(Protocol):
    """Return a bounded briefing about durable state discovered at runtime."""

    def __call__(self, workspace: str) -> str: ...


class ValueExtractor(Protocol):
    """Return the domain's high-value tokens found in one piece of text.

    A CTF adapter returns the flags it recognises; a build adapter would
    return commit ids.  The kernel scores each returned token above the
    URLs and addresses it recognises on its own.
    """

    def __call__(self, text: str) -> Sequence[str]: ...


class DomainCapabilities:
    """The set of domain hooks the kernel may consult while preparing context.

    Fields default to ``None``, which means "this domain contributes nothing
    here". The kernel treats a missing capability exactly like an empty
    result, so a generic adapter needs no capabilities at all.
    """

    __slots__ = ("ledger_weights", "note_summary", "world_state",
                 "value_extractor", "retained_values")

    def __init__(
        self,
        *,
        ledger_weights: LedgerWeightsProvider | None = None,
        note_summary: NoteSummaryProvider | None = None,
        world_state: WorldStateProvider | None = None,
        value_extractor: ValueExtractor | None = None,
        retained_values: RetainedValuePolicy | None = None,
    ) -> None:
        self.ledger_weights = ledger_weights
        self.note_summary = note_summary
        self.world_state = world_state
        self.value_extractor = value_extractor
        self.retained_values = retained_values

    def weights(self, workspace: str) -> dict[str, int]:
        """Read domain ledger weights, tolerating a missing or failing provider."""
        if self.ledger_weights is None:
            return {}
        try:
            value = self.ledger_weights(workspace)
        except Exception:
            return {}
        if not isinstance(value, Mapping):
            return {}
        return {str(key): int(count) for key, count in value.items()
                if isinstance(count, int) and not isinstance(count, bool)}

    def summary(self, workspace: str) -> str:
        """Read the persisted-note summary, tolerating a missing provider."""
        if self.note_summary is None:
            return ""
        try:
            value = self.note_summary(workspace)
        except Exception:
            return ""
        return value if isinstance(value, str) else ""

    def briefing(self, workspace: str) -> str:
        """Read the world-state briefing, tolerating a missing provider."""
        if self.world_state is None:
            return ""
        try:
            value = self.world_state(workspace)
        except Exception:
            return ""
        return value if isinstance(value, str) else ""

    def values(self, text: str) -> list[str]:
        """Read the domain's high-value tokens from one piece of text."""
        if self.value_extractor is None:
            return []
        try:
            found = self.value_extractor(text)
        except Exception:
            return []
        # A domain extractor is usually a generator; materialise it instead of
        # demanding a concrete container, and reject the shapes that would make
        # iteration meaningless (a bare string, bytes, or a mapping).
        if isinstance(found, (str, bytes, Mapping)):
            return []
        try:
            items = list(found)
        except TypeError:
            return []
        return [str(item) for item in items if str(item or "").strip()]

    def retained(self) -> RetainedValuePolicy:
        """Read the policy that keeps a domain value alive across compaction."""
        if self.retained_values is None:
            return NullRetainedValuePolicy()
        return self.retained_values


def default_capabilities() -> DomainCapabilities:
    """Return capabilities that contribute nothing."""
    return DomainCapabilities()


def capabilities_from_parts(
    *,
    ledger_weights: Callable[[str], Mapping[str, int]] | None = None,
    note_summary: Callable[[str], str] | None = None,
    world_state: Callable[[str], str] | None = None,
    value_extractor: Callable[[str], Sequence[str]] | None = None,
    retained_values: RetainedValuePolicy | None = None,
) -> DomainCapabilities:
    """Build capabilities from plain callables."""
    return DomainCapabilities(
        ledger_weights=ledger_weights,
        note_summary=note_summary,
        world_state=world_state,
        value_extractor=value_extractor,
        retained_values=retained_values,
    )


__all__ = [
    "DomainCapabilities",
    "LedgerWeightsProvider",
    "NoteSummaryProvider",
    "RetainedValuePolicy",
    "ValueExtractor",
    "WorldStateProvider",
    "capabilities_from_parts",
    "default_capabilities",
]
