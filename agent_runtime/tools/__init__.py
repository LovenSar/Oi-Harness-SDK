"""Compatibility import. The implementation moved to ``oi_core.tools``.

This package stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.tools`` directly.
"""
from __future__ import annotations

from oi_core.tools import (
    TOOL_SPECS,
    ToolEffect,
    ToolSpec,
    format_catalog,
    normalized_commands,
    read_only_tool_names,
    is_abnormal_termination,
    parse_exit_code,
    shell_exit_code,
    split_status_marker,
    validate_tool_call,
)

__all__ = [
    "TOOL_SPECS",
    "ToolEffect",
    "ToolSpec",
    "format_catalog",
    "normalized_commands",
    "read_only_tool_names",
    "is_abnormal_termination",
    "parse_exit_code",
    "shell_exit_code",
    "split_status_marker",
    "validate_tool_call",
]
