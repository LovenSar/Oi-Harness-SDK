"""Compatibility import. The implementation moved to ``oi_core.file_versions``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.file_versions`` directly.
"""
from __future__ import annotations

from oi_core.file_versions import (
    FILE_VERSION_PREFIX,
    FileVersionError,
    FileVersionManager,
    _LOCK_TIMEOUT_SECONDS,
    resolve_workspace_path,
)

__all__ = [
    "FILE_VERSION_PREFIX",
    "FileVersionError",
    "FileVersionManager",
    "_LOCK_TIMEOUT_SECONDS",
    "resolve_workspace_path",
]
