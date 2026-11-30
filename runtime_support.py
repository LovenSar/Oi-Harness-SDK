"""Backwards-compatible facade re-exporting durable primitives from oi_core.storage.atomic."""
from __future__ import annotations

import os

from oi_core.storage.atomic import (
    StateLock,
    atomic_json,
    parse_env_file,
    read_artifact,
    redact,
    resolve_env_path,
    trial_records,
    valid_id,
)

__all__ = [
    "StateLock",
    "atomic_json",
    "os",
    "parse_env_file",
    "read_artifact",
    "redact",
    "resolve_env_path",
    "trial_records",
    "valid_id",
]
