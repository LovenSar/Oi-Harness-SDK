"""Compatibility import. The implementation moved to ``oi_core.orchestration.commander``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.orchestration.commander`` directly.
"""
from __future__ import annotations

from oi_core.orchestration.commander import (
    Advice,
    Commander,
    CommanderConfig,
    CommanderError,
    MAX_BRIEF_CHARS,
    MAX_CONTENT_CHARS,
    MAX_DECISIONS,
    MAX_REASONING_CHARS,
    MAX_REASON_CHARS,
    MAX_THOUGHT_CHARS,
    _brief_text,
    _first_json_object,
    parse_advice,
)

__all__ = [
    "Advice",
    "Commander",
    "CommanderConfig",
    "CommanderError",
    "MAX_BRIEF_CHARS",
    "MAX_CONTENT_CHARS",
    "MAX_DECISIONS",
    "MAX_REASONING_CHARS",
    "MAX_REASON_CHARS",
    "MAX_THOUGHT_CHARS",
    "_brief_text",
    "_first_json_object",
    "parse_advice",
]
