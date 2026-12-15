"""CTF adapter: the domain half of the runtime.

The kernel owns the turn loop, the request view, compaction, permissions, and
the event ledger.  This package owns everything that only makes sense for a
capture-the-flag task: what a flag looks like, how a found flag survives
compaction, and where the solver records what it learned.

Nothing here is imported by ``oi_core``.  The kernel asks for these
behaviours through ``DomainCapabilities``.
"""
from __future__ import annotations

from oi_core.capabilities import DomainCapabilities

from .verifier import (
    FLAG_BODY_SHAPE,
    FLAG_CANDIDATE_PREFIX,
    FLAG_PREFIX_RE,
    FLAG_SHAPE,
    FlagRetainedValuePolicy,
    MAX_FLAG_CANDIDATES,
    NOTES_REMINDER,
    PLACEHOLDER_VALUES,
    is_placeholder_flag,
    iter_flag_candidates,
    prompt_snapshot,
)

__all__ = [
    "FLAG_BODY_SHAPE",
    "FLAG_CANDIDATE_PREFIX",
    "FLAG_PREFIX_RE",
    "FLAG_SHAPE",
    "FlagRetainedValuePolicy",
    "MAX_FLAG_CANDIDATES",
    "NOTES_REMINDER",
    "PLACEHOLDER_VALUES",
    "ctf_capabilities",
    "is_placeholder_flag",
    "iter_flag_candidates",
    "prompt_snapshot",
]


def ctf_capabilities(
    *,
    ledger_weights=None,
    note_summary=None,
    world_state=None,
) -> DomainCapabilities:
    """Build the capabilities a CTF run hands to the kernel.

    ``ledger_weights`` and ``note_summary`` read the durable notes; the
    world-state briefing and the flag extractor are fixed for this domain.
    """
    return DomainCapabilities(
        ledger_weights=ledger_weights,
        note_summary=note_summary,
        world_state=world_state,
        value_extractor=iter_flag_candidates,
        retained_values=FlagRetainedValuePolicy(),
    )
