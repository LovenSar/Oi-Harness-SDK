"""Compatibility import. The usage meter moved to the kernel as ``oi_core.usage``."""
from __future__ import annotations

from oi_core.usage import (
    CACHE_MISS_FIELDS,
    CACHE_READ_DETAIL_FIELDS,
    CACHE_READ_FIELDS,
    UsageMeter,
    begin_model_usage,
    begin_usage_attempt,
    cache_hit_rate,
    default_meter,
    end_model_usage,
    finish_usage_attempt,
    merge_model_timing,
    model_usage_snapshot,
    record_usage,
    reset_usage_totals,
    usage_cache_read,
    usage_count,
    usage_summary,
    usage_totals,
)

__all__ = [
    "CACHE_MISS_FIELDS", "CACHE_READ_DETAIL_FIELDS", "CACHE_READ_FIELDS",
    "UsageMeter", "begin_model_usage", "begin_usage_attempt", "cache_hit_rate",
    "default_meter", "end_model_usage", "finish_usage_attempt",
    "merge_model_timing", "model_usage_snapshot", "record_usage",
    "reset_usage_totals", "usage_cache_read", "usage_count", "usage_summary",
    "usage_totals",
]
