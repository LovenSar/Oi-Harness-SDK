"""Compatibility import. The implementation moved to ``oi_core.observability.metrics``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.observability.metrics`` directly.
"""
from __future__ import annotations

from oi_core.observability.metrics import (
    _connect,
    _is_failure,
    _payload,
    _rows,
    alerts_enabled,
    behavior_ratios,
    cost_trend,
    detect_anomalies,
    emit_anomalies,
    error_rates,
    percentile,
    tool_latency,
)

__all__ = [
    "_connect",
    "_is_failure",
    "_payload",
    "_rows",
    "alerts_enabled",
    "behavior_ratios",
    "cost_trend",
    "detect_anomalies",
    "emit_anomalies",
    "error_rates",
    "percentile",
    "tool_latency",
]
