"""Compatibility import. The implementation moved to ``oi_core.extensions.mcp_naming``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.extensions.mcp_naming`` directly.
"""
from __future__ import annotations

from oi_core.extensions.mcp_naming import (
    QualifiedToolIndex,
    _CONTROL_RE,
    _state_name,
    dispatch_tool,
    parse_qualified,
    project_tool_list,
    qualify_tool,
    routes_for_server,
    sanitize_tool_name,
)

__all__ = [
    "QualifiedToolIndex",
    "_CONTROL_RE",
    "_state_name",
    "dispatch_tool",
    "parse_qualified",
    "project_tool_list",
    "qualify_tool",
    "routes_for_server",
    "sanitize_tool_name",
]
