"""Durable SQLite journal for sessions, runs, events, and tool effects."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any, Iterable, Mapping
from uuid import uuid4

from ..approval_storage import ApprovalStorageMixin
from ..domain_event_storage import DomainEventStorageMixin
from ..domain_approval_storage import DomainApprovalStorageMixin
from ..domain_receipt_storage import DomainReceiptStorageMixin
from ..observability.store_events import EventLogMixin
from ..resources.leases import SessionLeaseRegistry
from .archive import ArchiveMixin
from .checkpoints import (
    CHECKPOINT_SCHEMA_VERSION,
    CheckpointMixin,
    validate_checkpoint_state,
)
from .message_ledger import MessageLedgerMixin
from .recovery import RecoveryMixin
from .reset import SessionResetMixin
from .sqlite_util import open_sqlite
from ..reconciliation_storage import ReconciliationStorageMixin
from ..storage_common import RuntimeStoreError, encode_json as _json
from ..storage_inputs import SessionInputStorageMixin
from ..task_storage import TaskStorageMixin


SCHEMA_VERSION = 9


class SQLiteRuntimeStore(EventLogMixin, CheckpointMixin, MessageLedgerMixin,
                         ArchiveMixin, RecoveryMixin, SessionResetMixin,
                         DomainEventStorageMixin,
                         DomainApprovalStorageMixin, DomainReceiptStorageMixin,
                         ReconciliationStorageMixin, ApprovalStorageMixin,
                         SessionInputStorageMixin, TaskStorageMixin):
    """Single-user durable store; one connection is serialized across worker threads."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        try:
            self._db = open_sqlite(
                self.path,
                timeout=5.0,
                busy_timeout_ms=5000,
                wal=True,
                synchronous="FULL",
                foreign_keys=True,
                check_same_thread=False,
                isolation_level=None,
            )
            self._leases = SessionLeaseRegistry(str(self.path) + ".leases")
            mode = self._db.execute("PRAGMA journal_mode").fetchone()[0]
            if str(mode).lower() != "wal":
                raise RuntimeStoreError(f"SQLite WAL unavailable (journal_mode={mode})")
            self._initialize()
            if os.name != "nt":
                self.path.chmod(0o600)
        except RuntimeStoreError:
            self.close()
            raise
        except sqlite3.DatabaseError as exc:
            self.close()
            raise RuntimeStoreError(f"cannot open runtime journal: {exc}") from exc

    @classmethod
    def default_path(cls, app_name: str = "oi-core") -> Path:
        """Return a per-user data location outside the agent's working directory.

        A stale process can leave the WAL file unreadable on Windows, which
        makes the primary file impossible to open.  Keep the primary when it
        works; otherwise copy the readable main database once to a stable
        recovery file and use that instead of failing every launch.
        """
        data_dir = (os.environ.get("OI_DATA_DIR") or "").strip()
        if data_dir:
            primary = Path(data_dir).expanduser() / "runtime.sqlite3"
        else:
            if os.name == "nt":
                root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            else:
                root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
            primary = root / app_name / "runtime.sqlite3"
            if not primary.exists():
                legacy_app = (os.environ.get("OI_LEGACY_APP_DIR") or "").strip()
                if legacy_app:
                    legacy_primary = root / legacy_app / "runtime.sqlite3"
                    if legacy_primary.exists():
                        primary = legacy_primary
        if not primary.exists():
            return primary
        try:
            probe = sqlite3.connect(str(primary), timeout=1)
            try:
                probe.execute("PRAGMA journal_mode=WAL")
            finally:
                probe.close()
        except sqlite3.OperationalError as exc:
            if "unable to open database file" not in str(exc).lower():
                return primary
            recovered = primary.with_name("runtime_recovered.sqlite3")
            if not recovered.exists():
                try:
                    shutil.copy2(primary, recovered)
                except OSError:
                    return primary
            return recovered
        except sqlite3.Error:
            return primary
        return primary

    def _initialize(self) -> None:
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER NOT NULL)")
            versions = db.execute("SELECT version FROM schema_meta").fetchall()
            if len(versions) > 1:
                raise RuntimeStoreError("runtime journal has invalid schema metadata")
            if versions and versions[0][0] > SCHEMA_VERSION:
                raise RuntimeStoreError("runtime journal was created by a newer runtime")
            schema = (
                """CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    task_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    ended_at REAL,
                    outcome_json TEXT
                )""",
                """CREATE UNIQUE INDEX IF NOT EXISTS one_running_run_per_session
                    ON runs(session_id) WHERE status='running'""",
                """CREATE TABLE IF NOT EXISTS messages (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    ordinal INTEGER NOT NULL,
                    run_id TEXT REFERENCES runs(id),
                    source TEXT NOT NULL,
                    message_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(session_id, ordinal)
                )""",
                """CREATE TABLE IF NOT EXISTS events (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    sequence INTEGER NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    turn_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(session_id, sequence)
                )""",
                """CREATE TABLE IF NOT EXISTS tool_invocations (
                    run_id TEXT NOT NULL REFERENCES runs(id),
                    call_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    turn_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    domain TEXT NOT NULL DEFAULT '',
                    domain_operation_id TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    result_json TEXT,
                    started_at REAL,
                    completed_at REAL,
                    PRIMARY KEY(run_id, call_id)
                )""",
                """CREATE TABLE IF NOT EXISTS approval_requests (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    run_id TEXT NOT NULL,
                    call_id TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    arguments_sha256 TEXT NOT NULL,
                    workspace TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    required_capabilities_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('pending','approved','rejected','consumed','invalidated')),
                    approved_by TEXT,
                    resumed_run_id TEXT REFERENCES runs(id),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(run_id, call_id),
                    FOREIGN KEY(run_id, call_id)
                        REFERENCES tool_invocations(run_id, call_id)
                )""",
                """CREATE INDEX IF NOT EXISTS session_approval_requests
                    ON approval_requests(session_id, status, created_at)""",
                """CREATE TABLE IF NOT EXISTS checkpoints (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    version INTEGER NOT NULL,
                    run_id TEXT REFERENCES runs(id),
                    state_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(session_id, version)
                )""",
                """CREATE TABLE IF NOT EXISTS ui_events (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    sequence INTEGER NOT NULL,
                    event_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(session_id, sequence)
                )""",
                """CREATE TABLE IF NOT EXISTS session_inputs (
                    input_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    ordinal INTEGER NOT NULL,
                    kind TEXT NOT NULL CHECK(kind IN ('active','queue','steer')),
                    text TEXT NOT NULL,
                    request_json TEXT NOT NULL DEFAULT '{}',
                    run_id TEXT REFERENCES runs(id),
                    status TEXT NOT NULL CHECK(status IN ('pending','consumed')),
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(session_id, ordinal)
                )""",
                """CREATE INDEX IF NOT EXISTS pending_session_inputs
                    ON session_inputs(session_id, status, ordinal)""",
                """CREATE TABLE IF NOT EXISTS domain_events (
                    domain TEXT NOT NULL,
                    domain_run_id TEXT NOT NULL,
                    source_event_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(domain, domain_run_id, source_event_id)
                )""",
                """CREATE INDEX IF NOT EXISTS domain_events_by_run
                    ON domain_events(domain, domain_run_id, created_at)""",
                """CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    request_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    budget_json TEXT NOT NULL,
                    deadline REAL,
                    checkpoint_ref TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(session_id, request_id)
                )""",
                """CREATE INDEX IF NOT EXISTS tasks_by_session
                    ON tasks(session_id, created_at)""",
                # D3：结果已应用的物化标记（按 run）。惰性 IF NOT EXISTS 建表，
                # 不升 SCHEMA_VERSION：纯追加缓存，不改既有表列，旧库打开时幂等补建。
                """CREATE TABLE IF NOT EXISTS run_domain_results_applied (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    applied_count INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    applied_at REAL NOT NULL
                )""",
                # D1：冷数据归档表。列与原表对齐并加 archived_at；不加回 runs 的
                # 外键，避免归档后原 run 变动时归档行被外键连带约束。可按原表恢复。
                """CREATE TABLE IF NOT EXISTS messages_archive (
                    session_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    run_id TEXT,
                    source TEXT NOT NULL,
                    message_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    archived_at REAL NOT NULL,
                    PRIMARY KEY(session_id, ordinal)
                )""",
                """CREATE TABLE IF NOT EXISTS events_archive (
                    session_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    run_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    archived_at REAL NOT NULL,
                    PRIMARY KEY(session_id, sequence)
                )""",
                """CREATE TABLE IF NOT EXISTS tool_invocations_archive (
                    run_id TEXT NOT NULL,
                    call_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    turn_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    domain TEXT NOT NULL DEFAULT '',
                    domain_operation_id TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    result_json TEXT,
                    started_at REAL,
                    completed_at REAL,
                    archived_at REAL NOT NULL,
                    PRIMARY KEY(run_id, call_id)
                )""",
            )
            for statement in schema:
                db.execute(statement)
            if not versions:
                db.execute("INSERT INTO schema_meta(version) VALUES (?)", (SCHEMA_VERSION,))
            elif versions[0][0] < SCHEMA_VERSION:
                previous_version = versions[0][0]
                if previous_version not in {1, 2, 3, 4, 5, 6, 7, 8}:
                    raise RuntimeStoreError("runtime journal schema migration is unavailable")
                run_columns = {row["name"] for row in
                               db.execute("PRAGMA table_info(runs)").fetchall()}
                if "task_id" not in run_columns:
                    db.execute("ALTER TABLE runs ADD COLUMN task_id "
                               "TEXT NOT NULL DEFAULT ''")
                if previous_version == 4:
                    db.execute("ALTER TABLE approval_requests ADD COLUMN resumed_run_id "
                               "TEXT REFERENCES runs(id)")
                input_columns = {row["name"] for row in
                                 db.execute("PRAGMA table_info(session_inputs)").fetchall()}
                if "request_json" not in input_columns:
                    db.execute("ALTER TABLE session_inputs ADD COLUMN request_json "
                               "TEXT NOT NULL DEFAULT '{}'")
                if "run_id" not in input_columns:
                    db.execute("ALTER TABLE session_inputs ADD COLUMN run_id "
                               "TEXT REFERENCES runs(id)")
                invocation_columns = {row["name"] for row in
                                      db.execute("PRAGMA table_info(tool_invocations)").fetchall()}
                if "domain" not in invocation_columns:
                    db.execute("ALTER TABLE tool_invocations ADD COLUMN domain "
                               "TEXT NOT NULL DEFAULT ''")
                if "domain_operation_id" not in invocation_columns:
                    db.execute("ALTER TABLE tool_invocations ADD COLUMN domain_operation_id "
                               "TEXT NOT NULL DEFAULT ''")
                db.execute("UPDATE schema_meta SET version=?", (SCHEMA_VERSION,))
            db.execute("CREATE INDEX IF NOT EXISTS session_input_by_run ON session_inputs(run_id)")

    @contextmanager
    def _transaction(self):
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                yield self._db
                self._db.execute("COMMIT")
            except Exception as exc:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                if isinstance(exc, RuntimeStoreError):
                    raise
                if isinstance(exc, sqlite3.DatabaseError):
                    raise RuntimeStoreError(f"runtime journal transaction failed: {exc}") from exc
                raise

    def close(self) -> None:
        leases = getattr(self, "_leases", None)
        db = getattr(self, "_db", None)
        try:
            if leases is not None:
                leases.close()
        finally:
            if db is not None:
                try:
                    db.close()
                except sqlite3.DatabaseError:
                    pass
                self._db = None

    def __enter__(self) -> "SQLiteRuntimeStore":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def create_session(self, session_id: str, metadata: Mapping[str, Any],
                       initial_messages: Iterable[Mapping[str, Any]] = ()) -> None:
        now = time.time()
        encoded_meta = _json(dict(metadata))
        messages = [_json(dict(message)) for message in initial_messages]
        with self._transaction() as db:
            db.execute("INSERT INTO sessions VALUES (?, 'idle', ?, ?, ?)",
                       (session_id, encoded_meta, now, now))
            for ordinal, message_json in enumerate(messages):
                db.execute("INSERT INTO messages VALUES (?, ?, NULL, 'initial', ?, ?)",
                           (session_id, ordinal, message_json, now))

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        try:
            metadata = json.loads(row["metadata_json"])
        except (TypeError, ValueError) as exc:
            raise RuntimeStoreError(f"session {session_id} has corrupt metadata") from exc
        if not isinstance(metadata, dict):
            raise RuntimeStoreError(f"session {session_id} metadata is not an object")
        return {"id": row["id"], "status": row["status"],
                "metadata": metadata,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def try_acquire_run_lease(self, lease_key: str) -> bool:
        """Reserve a domain workflow scope across multiple runtime runs."""
        if not isinstance(lease_key, str) or not lease_key:
            return False
        return self._leases.try_acquire("domain-run:" + lease_key)

    def release_run_lease(self, lease_key: str) -> None:
        if isinstance(lease_key, str) and lease_key:
            self._leases.release("domain-run:" + lease_key)

