"""Shared serialization and failure types for runtime journal modules."""
from __future__ import annotations

import json
from typing import Any


class RuntimeStoreError(RuntimeError):
    """The runtime journal could not safely read or commit state."""


class RequestIdConflict(RuntimeStoreError):
    """An idempotency key was reused for a different accepted input."""


class DomainEventConflict(RuntimeStoreError):
    """A domain event identity was reused for a different durable fact."""


def encode_json(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                          sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RuntimeStoreError(f"runtime state is not JSON serializable: {exc}") from exc
