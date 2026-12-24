"""Stable probe payloads for one-run diagnosis.

The runtime event ledger is the canonical source.  This module only shapes
payloads so the engine, domain adapters, and the trajectory projection agree
on field names.  Probe payloads must stay small, JSON-serializable, and free
of duplicated tool output.

Vocabulary:
  model_started       one model request is about to be sent
  model_completed     one model response was accepted
  context_compacted   the request view was folded or old tool results cleared
  tool_started        one tool call entered execution
  tool_completed      one tool call returned a result
  run_summary         terminal counters for one run
  guard_observation   progress counters after one tool call
  guard_reflection    the harness asked the model to step back
  guard_stop          the harness stopped the run for a concrete reason

Domain-specific probes live with their adapter and are registered by the
domain, not imported here.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Mapping, Sequence

JSON_START_RE = re.compile(r"[\[{]")
CACHE_METRIC_FIELDS = frozenset({
    "cache_read_tokens", "cache_miss_tokens", "cache_hit_rate",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
    "cached_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
    "prompt_tokens_details", "input_tokens_details",
})


def safe_metrics(value: Any, *, depth: int = 0) -> dict[str, Any]:
    """Keep probe metrics JSON-serializable and bounded."""
    if not isinstance(value, Mapping) or depth > 2:
        return {}
    result: dict[str, Any] = {}
    items = list(value.items())
    # Cache accounting must survive the key cap even when a provider adds many
    # other metrics; the stable sort keeps the original order within each group.
    items.sort(key=lambda item: 0 if str(item[0]) in CACHE_METRIC_FIELDS else 1)
    for key, item in items[:40]:
        name = str(key)[:64]
        if item is None or type(item) in (str, int, bool):
            result[name] = item[:500] if isinstance(item, str) else item
        elif type(item) is float:
            if math.isfinite(item):
                result[name] = item
        elif isinstance(item, list) and depth < 2:
            entries: list[Any] = []
            for entry in item[:20]:
                if entry is None or type(entry) in (str, int, bool):
                    entries.append(entry[:500] if isinstance(entry, str) else entry)
                elif type(entry) is float:
                    if math.isfinite(entry):
                        entries.append(entry)
                elif isinstance(entry, Mapping):
                    entries.append(safe_metrics(entry, depth=depth + 1))
            result[name] = entries
        elif isinstance(item, Mapping) and depth < 2:
            result[name] = safe_metrics(item, depth=depth + 1)
    return result


def text_chars(value: Any) -> int:
    """Count model-visible characters without flattening structured content."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        return sum(text_chars(item) for item in value)
    if isinstance(value, Mapping):
        return sum(text_chars(item) for item in value.values())
    return 0


def message_shape(messages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Summarize the request view without copying message bodies."""
    counts: dict[str, int] = {}
    chars = 0
    tool_results = 0
    tool_result_chars = 0
    systems = []
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "?")
        counts[role] = counts.get(role, 0) + 1
        content_chars = text_chars(message.get("content"))
        chars += content_chars
        if message.get("tool_call_id") or message.get("type") == "function_call_output":
            tool_results += 1
            if message.get("type") == "function_call_output" and "content" not in message:
                tool_result_chars += text_chars(message.get("output"))
            else:
                tool_result_chars += content_chars
        if role == "system":
            systems.append(str(message.get("content") or ""))
    system_digest = ""
    if systems:
        # Preserve existing single-message hashes. Frame multiple system messages.
        raw = systems[0] if len(systems) == 1 else repr(systems)
        system_digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()
    return {
        "message_count": len(messages),
        "message_chars": chars,
        "role_counts": dict(sorted(counts.items())),
        "tool_result_count": tool_results,
        "tool_result_chars": tool_result_chars,
        "system_sha256": system_digest,
    }


__all__ = [
    "CACHE_METRIC_FIELDS",
    "JSON_START_RE",
    "message_shape",
    "safe_metrics",
    "text_chars",
]
