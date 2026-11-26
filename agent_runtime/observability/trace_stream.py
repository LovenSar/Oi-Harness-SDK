"""Compatibility import. The implementation moved to ``oi_core.observability.trace_stream``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.observability.trace_stream`` directly.
"""
from __future__ import annotations

from oi_core.observability.trace_stream import (
    CONTEXT_KINDS,
    DEFAULT_LIMIT,
    ERROR_KINDS,
    MAX_LIMIT,
    ROUTER_LANE,
    ROUTER_ROW_KIND,
    RUNTIME_LANE,
    RUNTIME_TYPE,
    _bounded_after,
    _bounded_limit,
    _connect,
    _decode,
    _preview,
    _router_event,
    _router_summary,
    _runtime_event,
    _runtime_summary,
    _runtime_type,
    _seconds,
    _turn_numbers,
    events_for_trace,
    router_trace_page,
    router_trace_rows,
    runtime_trace_page,
    runtime_trace_rows,
    runtime_trace_tree,
)

__all__ = [
    "CONTEXT_KINDS",
    "DEFAULT_LIMIT",
    "ERROR_KINDS",
    "MAX_LIMIT",
    "ROUTER_LANE",
    "ROUTER_ROW_KIND",
    "RUNTIME_LANE",
    "RUNTIME_TYPE",
    "_bounded_after",
    "_bounded_limit",
    "_connect",
    "_decode",
    "_preview",
    "_router_event",
    "_router_summary",
    "_runtime_event",
    "_runtime_summary",
    "_runtime_type",
    "_seconds",
    "_turn_numbers",
    "events_for_trace",
    "router_trace_page",
    "router_trace_rows",
    "runtime_trace_page",
    "runtime_trace_rows",
    "runtime_trace_tree",
]
