"""Compatibility import. The implementation moved to ``oi_core.storage.checkpoints``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.storage.checkpoints`` directly.
"""
from __future__ import annotations

from oi_core.storage.checkpoints import (
    CHECKPOINT_SCHEMA_VERSION,
    CheckpointMixin,
    _CHECKPOINT_LIST_FIELDS,
    validate_checkpoint_state,
)

__all__ = [
    "CHECKPOINT_SCHEMA_VERSION",
    "CheckpointMixin",
    "_CHECKPOINT_LIST_FIELDS",
    "validate_checkpoint_state",
]
