"""Shared serialization and failure types for runtime journal modules."""
from __future__ import annotations

import json
from pathlib import Path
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


def bounded_limit(value: Any, *, default: int = 100, maximum: int = 1000) -> int:
    """Clamp a page-size input into ``[1, maximum]``, falling back to ``default``."""
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(maximum, limit))


def bounded_after(value: Any) -> int:
    """Clamp a cursor input to a non-negative integer."""
    try:
        after = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, after)


def safe_int(value: Any, default: int) -> int:
    """Parse ``value`` as an int, rejecting booleans and invalid inputs."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def safe_float(value: Any, default: float) -> float:
    """Parse ``value`` as a float, rejecting booleans and invalid inputs."""
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def read_json_file(
    path: Path,
    *,
    dict_only: bool = False,
    max_bytes: int | None = None,
) -> Any:
    """Read JSON from ``path`` with optional size cap and dict-only fallback."""
    fallback: Any = {} if dict_only else None
    try:
        if max_bytes is not None and (not path.is_file() or path.stat().st_size > max_bytes):
            return fallback
        value = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return fallback
    if dict_only:
        return value if isinstance(value, dict) else {}
    return value
