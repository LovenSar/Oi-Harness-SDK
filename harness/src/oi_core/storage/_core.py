"""Durable SQLite journal for sessions, runs, events, and tool effects."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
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
from .engineer_batches import EngineerBatchStorageMixin
from .message_ledger import MessageLedgerMixin
from .recovery import RecoveryMixin
from .reset import SessionResetMixin
from .sqlite_util import checkpoint_wal, open_sqlite
from ..reconciliation_storage import ReconciliationStorageMixin
from ..storage_common import RuntimeStoreError, encode_json as _json
from ..storage_inputs import SessionInputStorageMixin
from ..task_storage import TaskStorageMixin


SCHEMA_VERSION = 12


class SQLiteRuntimeStore(EventLogMixin, CheckpointMixin, MessageLedgerMixin,
                         ArchiveMixin, RecoveryMixin, SessionResetMixin,
                         DomainEventStorageMixin,
                         DomainApprovalStorageMixin, DomainReceiptStorageMixin,
                         ReconciliationStorageMixin, ApprovalStorageMixin,
                         SessionInputStorageMixin, TaskStorageMixin,
                         EngineerBatchStorageMixin):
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
                # WAL 下 NORMAL 不会在一次提交里强制 fsync，避免宿主机高 IO
                # 时每轮 tool_batch/checkpoint/事件落盘各卡 1-2 秒；进程
                # 被杀或崩溃仍保留已提交数据，只有断电/内核崩溃可能丢最后一笔。
                synchronous="NORMAL",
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
                    # WAL mode stores committed pages in sidecars.  Copy the
                    # matching set together, otherwise a fallback database can
                    # silently lose the newest schema or rows.
                    with tempfile.TemporaryDirectory(
                            dir=str(primary.parent), prefix=".runtime-recovered-") as temp_dir:
                        temp_root = Path(temp_dir) / recovered.name
                        shutil.copy2(primary, temp_root)
                        copied_sidecars: list[tuple[Path, Path]] = []
                        for suffix in ("-wal", "-shm"):
                            source = Path(str(primary) + suffix)
                            if not source.is_file():
                                continue
                            temp_sidecar = Path(str(temp_root) + suffix)
                            shutil.copy2(source, temp_sidecar)
                            copied_sidecars.append((temp_sidecar, Path(str(recovered) + suffix)))
                        os.replace(temp_root, recovered)
                        for temp_sidecar, target in copied_sidecars:
                            os.replace(temp_sidecar, target)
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
                    run_id TEXT REFERENCES runs(id),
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
                    arguments_parse_status TEXT CHECK(arguments_parse_status IS NULL OR
                        arguments_parse_status IN ('success','error')),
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
                    approved_arguments_json TEXT,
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
                """CREATE TABLE IF NOT EXISTS goal_snapshots (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
                    generation INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    state_json TEXT NOT NULL,
                    state_sha256 TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )""",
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
                    arguments_parse_status TEXT CHECK(arguments_parse_status IS NULL OR
                        arguments_parse_status IN ('success','error')),
                    domain TEXT NOT NULL DEFAULT '',
                    domain_operation_id TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL,
                    result_json TEXT,
                    started_at REAL,
                    completed_at REAL,
                    archived_at REAL NOT NULL,
                    PRIMARY KEY(run_id, call_id)
                )""",
                # Web Goal engineer batch ledger.  This is an append-only table
                # addition: do not raise SCHEMA_VERSION or alter existing
                # columns/semantics when an older runtime opens the database.
                """CREATE TABLE IF NOT EXISTS engineer_batches (
                    batch_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    goal_id TEXT NOT NULL,
                    parent_run_id TEXT NOT NULL,
                    proposal_id TEXT NOT NULL,
                    bundle_set_hash TEXT NOT NULL,
                    task_ids_json TEXT NOT NULL,
                     runtime_config_json TEXT NOT NULL DEFAULT '{}',
                    children_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('starting','running','completed','failed','recovery_required')),
                    outcome_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    recovery_reason TEXT NOT NULL DEFAULT ''
                )""",
                """CREATE INDEX IF NOT EXISTS engineer_batches_by_session
                    ON engineer_batches(session_id, created_at, batch_id)""",
                # Child-owned terminal evidence is a small, append-once marker.
                # Keep it separate from the parent-owned EngineerReceipt so a
                # child can durably record its terminal state before IPC returns.
                # Do not raise SCHEMA_VERSION: older journals must open and
                # create this additive table idempotently.
                """CREATE TABLE IF NOT EXISTS engineer_terminal_markers (
                    session_id TEXT NOT NULL REFERENCES sessions(id),
                    batch_id TEXT NOT NULL,
                    child_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    envelope_hash TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN
                        ('completed','failed','cancelled','timed_out','killed')),
                    run_id TEXT NOT NULL,
                    evidence_refs_json TEXT NOT NULL,
                    needs_reconciliation INTEGER NOT NULL CHECK(
                        needs_reconciliation IN (0,1)),
                    reason_code TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(batch_id, child_id)
                )""",
                """CREATE INDEX IF NOT EXISTS engineer_terminal_markers_by_session
                    ON engineer_terminal_markers(session_id, batch_id, child_id)""",
            )
            for statement in schema:
                db.execute(statement)
            engineer_batch_columns = {
                row["name"] for row in
                db.execute("PRAGMA table_info(engineer_batches)").fetchall()
            }
            if "runtime_config_json" not in engineer_batch_columns:
                db.execute(
                    "ALTER TABLE engineer_batches ADD COLUMN "
                    "runtime_config_json TEXT NOT NULL DEFAULT '{}'"
                )
            if not versions:
                db.execute("INSERT INTO schema_meta(version) VALUES (?)", (SCHEMA_VERSION,))
            elif versions[0][0] < SCHEMA_VERSION:
                previous_version = versions[0][0]
                if previous_version not in {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11}:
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
                if "arguments_parse_status" not in invocation_columns:
                    db.execute("ALTER TABLE tool_invocations ADD COLUMN arguments_parse_status "
                               "TEXT CHECK(arguments_parse_status IS NULL OR "
                               "arguments_parse_status IN ('success','error'))")
                archive_invocation_columns = {row["name"] for row in
                    db.execute("PRAGMA table_info(tool_invocations_archive)").fetchall()}
                if "arguments_parse_status" not in archive_invocation_columns:
                    db.execute("ALTER TABLE tool_invocations_archive ADD COLUMN "
                               "arguments_parse_status TEXT CHECK(arguments_parse_status IS NULL OR "
                               "arguments_parse_status IN ('success','error'))")
                approval_columns = {row["name"] for row in
                                    db.execute("PRAGMA table_info(approval_requests)").fetchall()}
                if "approved_arguments_json" not in approval_columns:
                    db.execute("ALTER TABLE approval_requests ADD COLUMN "
                               "approved_arguments_json TEXT")
                event_columns = db.execute("PRAGMA table_info(events)").fetchall()
                run_id_column = next(
                    (row for row in event_columns if row["name"] == "run_id"), None)
                if run_id_column is not None and run_id_column["notnull"]:
                    db.execute("""CREATE TABLE events_nullable_v10 (
                        session_id TEXT NOT NULL REFERENCES sessions(id),
                        sequence INTEGER NOT NULL,
                        event_id TEXT NOT NULL UNIQUE,
                        run_id TEXT REFERENCES runs(id),
                        turn_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        PRIMARY KEY(session_id, sequence)
                    )""")
                    db.execute("""INSERT INTO events_nullable_v10
                        (session_id,sequence,event_id,run_id,turn_id,kind,payload_json,created_at)
                        SELECT session_id,sequence,event_id,run_id,turn_id,kind,payload_json,
                               created_at FROM events""")
                    db.execute("DROP TABLE events")
                    db.execute("ALTER TABLE events_nullable_v10 RENAME TO events")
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
        """Release the SQLite journal and the lease registry.

        关闭连接前必须先拿到 ``self._lock``：所有读写路径都在同一把锁内访问
        ``self._db``，若不持锁就 ``db.close()``，并发线程可能正在 ``execute`` 中
        使用该连接，释放连接会直接触发进程级访问冲突（Windows 上表现为
        0xC0000005 access violation），而非可捕获的 Python 异常。
        """
        with self._lock:
            leases = getattr(self, "_leases", None)
            db = getattr(self, "_db", None)
            try:
                if leases is not None:
                    leases.close()
            finally:
                if db is not None:
                    try:
                        checkpoint_wal(db)
                    finally:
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

    def fork_session(self, source_session_id: str, new_session_id: str, *,
                     up_to_ordinal: int | None = None,
                     metadata_updates: Mapping[str, Any] | None = None
                     ) -> dict[str, Any]:
        """Create a new idle session from a prefix of another conversation.

        ``up_to_ordinal`` is exclusive: messages with ``ordinal < it`` are
        copied and renumbered from 0; ``None`` copies the whole conversation.
        Runs, events, tool invocations and pending inputs are not copied, so
        the fork starts clean and its first run gets a fresh run id. The
        source session is never mutated, which keeps the ledger append-only.
        """
        if not isinstance(source_session_id, str) or not source_session_id.strip():
            raise ValueError("source_session_id must be non-empty text")
        if not isinstance(new_session_id, str) or not new_session_id.strip():
            raise ValueError("new_session_id must be non-empty text")
        if source_session_id == new_session_id:
            raise ValueError("a fork needs a different session id")
        if up_to_ordinal is not None and (
                type(up_to_ordinal) is not int or up_to_ordinal < 0):
            raise ValueError("up_to_ordinal must be a non-negative integer or None")
        now = time.time()
        with self._transaction() as db:
            source = db.execute("SELECT * FROM sessions WHERE id=?",
                                (source_session_id,)).fetchone()
            if source is None:
                raise RuntimeStoreError(
                    f"session {source_session_id} does not exist")
            if source["status"] != "idle":
                raise RuntimeStoreError(
                    "cannot fork a session unless it is idle")
            if db.execute("SELECT 1 FROM sessions WHERE id=?",
                          (new_session_id,)).fetchone() is not None:
                raise RuntimeStoreError(f"session {new_session_id} already exists")
            try:
                metadata = json.loads(source["metadata_json"])
            except (TypeError, ValueError) as exc:
                raise RuntimeStoreError(
                    f"session {source_session_id} has corrupt metadata") from exc
            if not isinstance(metadata, dict):
                raise RuntimeStoreError(
                    f"session {source_session_id} metadata is not an object")
            # Preserve the domain metadata exactly by default. Some adapters
            # validate it against the task identity on resume; fork provenance
            # is returned separately instead of injected into that contract.
            metadata = dict(metadata)
            if metadata_updates:
                metadata.update(dict(metadata_updates))
            all_rows = db.execute(
                "SELECT ordinal, run_id, source, message_json, created_at FROM messages "
                "WHERE session_id=? ORDER BY ordinal",
                (source_session_id,)).fetchall()
            rows = all_rows
            if up_to_ordinal is not None:
                rows = [row for row in all_rows if row["ordinal"] < up_to_ordinal]
            messages = []
            pending_tool_ids: set[str] = set()
            for row in rows:
                try:
                    message = json.loads(row["message_json"])
                except (TypeError, ValueError) as exc:
                    raise RuntimeStoreError(
                        f"session {source_session_id} has corrupt message data") from exc
                if isinstance(message, dict):
                    role = message.get("role")
                    content = message.get("content")
                    if role == "assistant":
                        for call in message.get("tool_calls") or ():
                            if isinstance(call, Mapping) and call.get("id"):
                                pending_tool_ids.add(str(call["id"]))
                        if isinstance(content, list):
                            for block in content:
                                if (isinstance(block, Mapping)
                                        and block.get("type") == "tool_use"
                                        and block.get("id")):
                                    pending_tool_ids.add(str(block["id"]))
                    elif role == "tool" and message.get("tool_call_id"):
                        pending_tool_ids.discard(str(message["tool_call_id"]))
                    elif role == "user" and isinstance(content, list):
                        for block in content:
                            if (isinstance(block, Mapping)
                                    and block.get("type") == "tool_result"
                                    and block.get("tool_use_id")):
                                pending_tool_ids.discard(str(block["tool_use_id"]))
                messages.append(message)
            if pending_tool_ids:
                raise RuntimeStoreError(
                    "fork boundary contains unresolved tool calls")
            if up_to_ordinal is not None:
                prefix_model_runs = {row["run_id"] for row in rows
                                     if row["run_id"] and row["source"] == "model"}
                suffix_tool_runs = {row["run_id"] for row in all_rows
                                    if row["run_id"] and row["source"] == "tool_result"
                                    and row["ordinal"] >= up_to_ordinal}
                archived_tool_runs = {row[0] for row in db.execute(
                    "SELECT DISTINCT run_id FROM messages_archive "
                    "WHERE session_id=? AND run_id IS NOT NULL "
                    "AND source='tool_result' AND ordinal>=?",
                    (source_session_id, up_to_ordinal)).fetchall()}
                if prefix_model_runs & (suffix_tool_runs | archived_tool_runs):
                    raise RuntimeStoreError(
                        "fork boundary splits a model/tool-result run")
            ordinal_map = {row["ordinal"]: ordinal
                           for ordinal, row in enumerate(rows)}
            db.execute("INSERT INTO sessions VALUES (?, 'idle', ?, ?, ?)",
                       (new_session_id, _json(metadata), now, now))
            for ordinal, (row, message) in enumerate(zip(rows, messages)):
                message_json = row["message_json"]
                scope = message.get("_summary_scope") if isinstance(message, dict) else None
                if isinstance(scope, dict) and type(scope.get("end")) is int:
                    # Summary scopes refer to the source session's DB ordinals.
                    # Forked messages are renumbered densely, so translate the
                    # folded boundary or resume would discard later messages.
                    source_end = min(scope["end"], row["ordinal"] - 1)
                    mapped = [new_ordinal for old_ordinal, new_ordinal
                              in ordinal_map.items()
                              if old_ordinal <= source_end]
                    target_end = max(mapped, default=-1)
                    source_start = scope.get("start")
                    mapped_start = [new_ordinal for old_ordinal, new_ordinal
                                    in ordinal_map.items()
                                    if type(source_start) is int
                                    and source_start <= old_ordinal <= source_end]
                    scope["start"] = min(mapped_start, default=target_end)
                    scope["end"] = target_end
                    message_json = _json(message)
                db.execute(
                    "INSERT INTO messages VALUES (?, ?, NULL, ?, ?, ?)",
                    (new_session_id, ordinal, row["source"],
                     message_json, row["created_at"]))
        return {"session_id": new_session_id,
                "source_session_id": source_session_id,
                "message_count": len(rows),
                "up_to_ordinal": up_to_ordinal,
                "created_at": now}

    def rewind_session(self, session_id: str, up_to_ordinal: int, *,
                       new_session_id: str | None = None) -> dict[str, Any]:
        """Rewind non-destructively: fork the conversation prefix.

        The original session keeps every message. Callers switch to the
        returned session id to continue from the earlier point.
        """
        if new_session_id is None:
            new_session_id = f"{session_id}-rewind-{uuid4().hex}"
        return self.fork_session(session_id, new_session_id,
                                 up_to_ordinal=up_to_ordinal)

    def try_acquire_run_lease(self, lease_key: str) -> bool:
        """Reserve a domain workflow scope across multiple runtime runs."""
        if not isinstance(lease_key, str) or not lease_key:
            return False
        return self._leases.try_acquire("domain-run:" + lease_key)

    def release_run_lease(self, lease_key: str) -> None:
        if isinstance(lease_key, str) and lease_key:
            self._leases.release("domain-run:" + lease_key)

