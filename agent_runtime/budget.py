"""Compatibility import. The implementation moved to ``oi_core.budget``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.budget`` directly.
"""
from __future__ import annotations

from oi_core.budget import (
    BudgetCheckpointError,
    CheckpointedRequestBudget,
    RequestAttemptBudget,
    budget_warn_level,
    estimate_request_tokens,
)

__all__ = [
    "BudgetCheckpointError",
    "CheckpointedRequestBudget",
    "RequestAttemptBudget",
    "budget_warn_level",
    "estimate_request_tokens",
]
