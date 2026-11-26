"""Compatibility import. The implementation moved to ``oi_core.scheduling.trigger``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.scheduling.trigger`` directly.
"""
from __future__ import annotations

from oi_core.scheduling.trigger import (
    claim_job,
    jitter_delay,
)

__all__ = [
    "claim_job",
    "jitter_delay",
]
