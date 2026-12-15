"""Compatibility import. The implementation moved to ``oi_core.tasks.kernel``.

This module stays so existing imports keep working while the kernel owns the
code.  New code should import ``oi_core.tasks.kernel`` directly.
"""
from __future__ import annotations

from oi_core.tasks.kernel import (
    MAX_CONCURRENT_CHILDREN,
    MAX_NESTING_DEPTH,
    ChildRecord,
    ChildSpec,
    SubtaskKernel,
    SubtaskLimitError,
)

__all__ = [
    "MAX_CONCURRENT_CHILDREN", "MAX_NESTING_DEPTH", "ChildRecord", "ChildSpec",
    "SubtaskKernel", "SubtaskLimitError",
]
