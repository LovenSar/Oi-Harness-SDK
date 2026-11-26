"""Compatibility import. The kernel lives in the tasks package."""
from .tasks.kernel import (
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
