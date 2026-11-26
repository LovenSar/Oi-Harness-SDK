"""Compatibility import. The implementation moved to ``oi_core.tasks.subagent``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.tasks.subagent`` directly.
"""
from __future__ import annotations

from oi_core.tasks.subagent import (
    ChildBuilder,
    ChildRuntime,
    SubagentDispatcher,
    SubagentReceipt,
    SubagentRequest,
    answer_text,
)

__all__ = [
    "ChildBuilder",
    "ChildRuntime",
    "SubagentDispatcher",
    "SubagentReceipt",
    "SubagentRequest",
    "answer_text",
]
