"""Compatibility import. The implementation moved to ``oi_core.observability.probes``.

The CTF benchmark probes live in ``adapters.ctf.probes`` and are
re-exported here so existing imports keep working.
"""
from __future__ import annotations

from oi_core.observability.probes import (
    CACHE_METRIC_FIELDS,
    JSON_START_RE,
    message_shape,
    safe_metrics,
    text_chars,
)

from adapters.ctf.probes import (
    BENCHMARK_CLI_ACTIONS,
    BENCHMARK_CLI_RE,
    BENCHMARK_PATH_RE,
    CHALLENGE_ID_RE,
    JSON_START_RE,
    _json_object,
    _score_of,
    benchmark_command_action,
    ctf_action_probe,
)

__all__ = [
    "CACHE_METRIC_FIELDS",
    "JSON_START_RE",
    "message_shape",
    "safe_metrics",
    "text_chars",
    "BENCHMARK_CLI_ACTIONS",
    "BENCHMARK_CLI_RE",
    "BENCHMARK_PATH_RE",
    "CHALLENGE_ID_RE",
    "JSON_START_RE",
    "_json_object",
    "_score_of",
    "benchmark_command_action",
    "ctf_action_probe",
]
