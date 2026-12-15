"""Shared SQLite connection factory with consistent WAL, timeout, and PRAGMA setup."""
from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

_VALID_SYNCHRONOUS = frozenset({"OFF", "NORMAL", "FULL", "EXTRA", "0", "1", "2", "3"})


def open_sqlite(
    path: str | Path,
    *,
    timeout: float = 5.0,
    busy_timeout_ms: int = 5000,
    wal: bool = True,
    synchronous: str = "FULL",
    foreign_keys: bool = True,
    check_same_thread: bool = False,
    isolation_level: str | None = "",
    row_factory: Any = sqlite3.Row,
    uri: bool = False,
    read_only: bool = False,
) -> sqlite3.Connection:
    """Open a SQLite connection configured with standard concurrency and durability PRAGMAs."""
    raw = str(path)
    use_uri = uri
    target = raw
    if read_only and not uri and raw != ":memory:":
        if raw.startswith("file:"):
            use_uri = True
        else:
            target = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
            use_uri = True

    conn = sqlite3.connect(
        target,
        timeout=timeout,
        check_same_thread=check_same_thread,
        isolation_level=isolation_level,
        uri=use_uri,
    )
    try:
        conn.row_factory = row_factory
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        if not read_only:
            if wal:
                conn.execute("PRAGMA journal_mode=WAL")
            if synchronous:
                sync_mode = str(synchronous).strip().upper()
                if sync_mode not in _VALID_SYNCHRONOUS:
                    raise ValueError(f"unsupported SQLite synchronous mode: {synchronous!r}")
                conn.execute(f"PRAGMA synchronous={sync_mode}")
            if foreign_keys:
                conn.execute("PRAGMA foreign_keys=ON")
    except Exception:
        conn.close()
        raise
    return conn


__all__ = ["open_sqlite"]
