"""Compatibility import. The implementation moved to ``oi_core.tools.shell_status``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.tools.shell_status`` directly.
"""
from __future__ import annotations

from oi_core.tools.shell_status import (
    ABNORMAL_STATUS,
    EXIT_MARKER,
    TRAILING_STATUS,
    is_abnormal_termination,
    parse_exit_code,
    shell_exit_code,
    split_status_marker,
)

__all__ = [
    "ABNORMAL_STATUS",
    "EXIT_MARKER",
    "TRAILING_STATUS",
    "is_abnormal_termination",
    "parse_exit_code",
    "shell_exit_code",
    "split_status_marker",
]
