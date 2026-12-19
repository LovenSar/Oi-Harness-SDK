"""CTF adapter: the domain half of the runtime.

The kernel owns the turn loop, the request view, compaction, permissions, and
the event ledger.  This package owns everything that only makes sense for a
capture-the-flag task: what a flag looks like, how a found flag survives
compaction, and where the solver records what it learned.

Nothing here is imported by ``oi_core``.  The kernel asks for these
behaviours through ``DomainCapabilities``.
"""
from __future__ import annotations

import os

# 必须在 import oi_core 之前转发兼容环境变量：oi_core 包在导入时就会把
# 窗口比例、微压缩阈值等配置固化成模块常量，晚转发的环境变量不会再生效。
_CHAMPION_TO_OI_ENV = (
    ("CHAMPION_BUDGET_WARN_THRESHOLDS", "OI_BUDGET_WARN_THRESHOLDS"),
    ("CHAMPION_CONTEXT_WINDOW_WARNING_RATIO", "OI_CONTEXT_WINDOW_WARNING_RATIO"),
    ("CHAMPION_CONTEXT_WINDOW_BLOCKING_RATIO", "OI_CONTEXT_WINDOW_BLOCKING_RATIO"),
    ("CHAMPION_CONTEXT_WINDOW_DANGER_RATIO", "OI_CONTEXT_WINDOW_DANGER_RATIO"),
    ("CHAMPION_CONTEXT_WINDOW_TOKENS", "OI_CONTEXT_WINDOW_TOKENS"),
    ("CHAMPION_MICRO_COMPACT_MIN_CHARS", "OI_MICRO_COMPACT_MIN_CHARS"),
    ("CHAMPION_MICRO_COMPACT_KEEP_RECENT", "OI_MICRO_COMPACT_KEEP_RECENT"),
    ("CHAMPION_MICRO_COMPACT_IDLE_SECS", "OI_MICRO_COMPACT_IDLE_SECS"),
    ("CHAMPION_ANOMALY_ALERTS", "OI_ANOMALY_ALERTS"),
    ("CHAMPION_PLAN_MODE", "OI_PLAN_MODE"),
    ("CHAMPION_PLAN_SKIP", "OI_PLAN_SKIP"),
    ("CHAMPION_PLAN_AUTO_APPROVE", "OI_PLAN_AUTO_APPROVE"),
    ("CHAMPION_PERMISSION_MODE", "OI_PERMISSION_MODE"),
    ("CHAMPION_AUTO_GATE_OPEN", "OI_AUTO_GATE_OPEN"),
    ("CTF_REPLAN_MAX", "OI_REPLAN_MAX"),
    ("CTF_REPLAN_MIN_GAP", "OI_REPLAN_MIN_GAP"),
    ("CTF_REPLAN_STAGNATION_TURNS", "OI_REPLAN_STAGNATION_TURNS"),
    ("CTF_REPLAN_FAILURE_COUNT", "OI_REPLAN_FAILURE_COUNT"),
)


def _forward_champion_oi_env() -> None:
    """Forward legacy CTF/CHAMPION_* env knobs to domain-neutral OI_* keys."""
    os.environ.setdefault("OI_LEGACY_APP_DIR", "TPCTF-Agent")
    for src, dst in _CHAMPION_TO_OI_ENV:
        if src in os.environ and dst not in os.environ:
            os.environ[dst] = os.environ[src]


_forward_champion_oi_env()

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
