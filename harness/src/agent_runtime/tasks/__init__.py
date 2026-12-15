"""Compatibility import. The implementation moved to ``oi_core.tasks``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.tasks`` directly.
"""
from __future__ import annotations

from oi_core.tasks import (
    ChildRecord,
    ChildSpec,
    ChildRuntime,
    ParentResources,
    SealedJournal,
    SubagentDispatcher,
    SubagentFuture,
    SubagentReceipt,
    SubagentRequest,
    SubtaskKernel,
    SubtaskLimitError,
)

__all__ = [
    "ChildRecord",
    "ChildSpec",
    "ChildRuntime",
    "ParentResources",
    "SealedJournal",
    "SubagentDispatcher",
    "SubagentFuture",
    "SubagentReceipt",
    "SubagentRequest",
    "SubtaskKernel",
    "SubtaskLimitError",
]
