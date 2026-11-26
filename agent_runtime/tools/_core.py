"""Compatibility import. The implementation moved to ``oi_core.tools._core``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.tools._core`` directly.
"""
from __future__ import annotations

from oi_core.tools._core import (
    BROWSER_FIELDS,
    TOOL_SPECS,
    ToolEffect,
    ToolSpec,
    answer_text,
    format_catalog,
    normalized_commands,
    normalized_paths,
    read_only_tool_names,
    resolve_tool_spec,
    validate_tool_call,
)

__all__ = [
    "BROWSER_FIELDS",
    "TOOL_SPECS",
    "ToolEffect",
    "ToolSpec",
    "answer_text",
    "format_catalog",
    "normalized_commands",
    "normalized_paths",
    "read_only_tool_names",
    "resolve_tool_spec",
    "validate_tool_call",
]
