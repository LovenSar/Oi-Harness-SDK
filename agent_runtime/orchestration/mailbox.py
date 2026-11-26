"""Compatibility import. The implementation moved to ``oi_core.orchestration.mailbox``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.orchestration.mailbox`` directly.
"""
from __future__ import annotations

from oi_core.orchestration.mailbox import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    MAX_MESSAGE_CHARS,
    MAX_PAYLOAD_CHARS,
    MESSAGE_KINDS,
    MailboxError,
    MailboxStore,
    _ROUTER_ALIASES,
    _SCHEMA,
    _bounded_after,
    _bounded_limit,
    _encode_payload,
    _require_name,
    post_completion,
    route_worker_message,
    send_message,
)

__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "MAX_MESSAGE_CHARS",
    "MAX_PAYLOAD_CHARS",
    "MESSAGE_KINDS",
    "MailboxError",
    "MailboxStore",
    "_ROUTER_ALIASES",
    "_SCHEMA",
    "_bounded_after",
    "_bounded_limit",
    "_encode_payload",
    "_require_name",
    "post_completion",
    "route_worker_message",
    "send_message",
]
