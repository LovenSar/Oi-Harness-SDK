"""Unified transport primitives: pooled ``httpx``, ``orjson`` codec, and SSE."""
from __future__ import annotations

from .http import (
    HTTP_TIMING,
    MAX_ERROR_BODY_BYTES,
    MAX_HTTP_BODY_BYTES,
    RETRYABLE_STATUS_CODES,
    RequestCancelledError,
    classify_http_status,
    close_pooled_clients,
    current_timing,
    get_client,
    http_request_timeout,
    jittered_backoff,
    openai_chat_base,
    parse_retry_after,
    proxy_for_url,
    read_bounded_bytes,
    request_bytes,
    sleep_with_cancel,
    stream_request,
)
from .json_codec import dumps, dumps_bytes, loads
from .sse import iter_sse_events, iter_sse_json

__all__ = [
    "HTTP_TIMING",
    "MAX_ERROR_BODY_BYTES",
    "MAX_HTTP_BODY_BYTES",
    "RETRYABLE_STATUS_CODES",
    "RequestCancelledError",
    "classify_http_status",
    "close_pooled_clients",
    "current_timing",
    "dumps",
    "dumps_bytes",
    "get_client",
    "http_request_timeout",
    "iter_sse_events",
    "iter_sse_json",
    "jittered_backoff",
    "loads",
    "openai_chat_base",
    "parse_retry_after",
    "proxy_for_url",
    "read_bounded_bytes",
    "request_bytes",
    "sleep_with_cancel",
    "stream_request",
]
