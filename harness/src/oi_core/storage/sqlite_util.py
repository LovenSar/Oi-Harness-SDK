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
                conn.execute("PRAGMA journal_size_limit=0")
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


def checkpoint_wal(connection: sqlite3.Connection, *, timeout: float = 0.0) -> bool:
    """Try to truncate a connection's WAL without disrupting its caller."""
    original_busy_timeout: int | None = None
    checkpointed = False
    restored = True
    try:
        row = connection.execute("PRAGMA busy_timeout").fetchone()
        if row is None:
            return False
        original_busy_timeout = int(row[0])
        timeout_ms = max(0, int(float(timeout) * 1000))
        connection.execute(f"PRAGMA busy_timeout={timeout_ms}")
        result = connection.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        checkpointed = result is not None and int(result[0]) == 0
    except (sqlite3.Error, OSError, OverflowError, RuntimeError,
            TypeError, ValueError):
        checkpointed = False
    finally:
        if original_busy_timeout is not None:
            try:
                connection.execute(
                    f"PRAGMA busy_timeout={original_busy_timeout}")
            except (sqlite3.Error, OSError, OverflowError, RuntimeError,
                    TypeError, ValueError):
                restored = False
    return checkpointed and restored


def checkpoint_sqlite(path: str | Path, *, timeout: float = 0.1) -> bool:
    """Try to checkpoint an existing database without creating or deleting files."""
    try:
        candidate = Path(path).expanduser()
        if candidate.is_symlink():
            return False
        database = candidate.resolve(strict=True)
        if not database.is_file():
            return False
        with database.open("rb") as source:
            if source.read(16) != b"SQLite format 3\x00":
                return False
        connection = sqlite3.connect(
            database.as_uri() + "?mode=rw", uri=True,
            timeout=max(0.0, float(timeout)))
    except (sqlite3.Error, OSError, OverflowError, RuntimeError,
            TypeError, ValueError):
        return False
    try:
        return checkpoint_wal(connection, timeout=timeout)
    finally:
        try:
            connection.close()
        except (sqlite3.Error, OSError):
            pass


__all__ = ["checkpoint_sqlite", "checkpoint_wal", "open_sqlite"]
