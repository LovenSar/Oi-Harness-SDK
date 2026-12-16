"""SQLite WAL board for CTF router state.

The board is the single source of truth for challenges, intents, facts,
leases, budgets, and the audit event log. Every state change is written in
one transaction and mirrored to ``events``.

Hard constraints enforced here:
- at most ``lease_limit`` active leases globally (default
  ``MAX_ACTIVE_LEASES``);
- at most one active lease per challenge;
- at most one active intent per ``(challenge_code, signature)``.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

from adapters.ctf.ctf_router.contracts import (
    BoardError, Budget, Challenge, CHALLENGE_OPEN, CHALLENGE_PARKED,
    CHALLENGE_SOLVED, CHALLENGE_STATUSES, DEFAULT_INPUT_TOKEN_BUDGET,
    DEFAULT_LEASE_TTL_SECONDS,
    DEFAULT_TOOL_CALL_BUDGET, DuplicateIntentError, FACT_STATUS_ACTIVE,
    FACT_STATUS_REVERIFY, FACT_STATUSES, Fact, Intent, INTENT_ACTIVE,
    INTENT_STATUSES, Lease, LEASE_ACTIVE, LEASE_COMPLETED, LEASE_RELEASED,
    LEASE_STATUSES, LeaseConflictError, LeaseLimitError, MAX_ACTIVE_LEASES,
    PLATFORM_AUTHORITY_KINDS, RouterError, TERMINAL_CHALLENGE_STATUSES,
    budget_seconds_for,
)
from oi_core.storage.sqlite_util import checkpoint_wal

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS challenges (
        code TEXT PRIMARY KEY,
        difficulty TEXT NOT NULL,
        points INTEGER NOT NULL,
        flag_count INTEGER NOT NULL,
        correct_flags INTEGER NOT NULL,
        status TEXT NOT NULL,
        container_status TEXT NOT NULL,
        container_addr_json TEXT,
        assigned_worker TEXT,
        lease_id TEXT,
        updated_at REAL NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        instance_id TEXT NOT NULL DEFAULT '',
        epoch INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS intents (
        intent_id TEXT PRIMARY KEY,
        challenge_code TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        hypothesis TEXT NOT NULL,
        technique TEXT NOT NULL,
        signature TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at REAL NOT NULL,
        last_progress_at REAL NOT NULL,
        evidence_refs_json TEXT NOT NULL,
        epoch INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS facts (
        fact_id TEXT PRIMARY KEY,
        challenge_code TEXT NOT NULL,
        kind TEXT NOT NULL,
        statement TEXT NOT NULL,
        evidence_ref TEXT NOT NULL,
        source_worker TEXT NOT NULL,
        confidence REAL NOT NULL,
        created_at REAL NOT NULL,
        epoch INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active'
    )""",
    """CREATE TABLE IF NOT EXISTS leases (
        lease_id TEXT PRIMARY KEY,
        challenge_code TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        acquired_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        status TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS budgets (
        challenge_code TEXT PRIMARY KEY,
        max_seconds INTEGER NOT NULL,
        max_tool_calls INTEGER NOT NULL,
        max_input_tokens INTEGER NOT NULL,
        used_seconds REAL NOT NULL,
        used_tool_calls INTEGER NOT NULL,
        used_input_tokens INTEGER NOT NULL,
        extensions INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS workers (
        worker_id TEXT PRIMARY KEY,
        slot INTEGER NOT NULL,
        status TEXT NOT NULL,
        current_challenge TEXT,
        last_heartbeat REAL NOT NULL,
        context_tokens INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS worker_time (
        worker_id TEXT PRIMARY KEY,
        work_seconds REAL NOT NULL,
        updated_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS flag_attempts (
        challenge_code TEXT NOT NULL,
        question_id TEXT NOT NULL,
        value TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        PRIMARY KEY(challenge_code, question_id, value)
    )""",
    """CREATE INDEX IF NOT EXISTS flag_attempts_by_challenge
        ON flag_attempts(challenge_code, status)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_lease_per_challenge
        ON leases(challenge_code) WHERE status='active'""",
    """CREATE UNIQUE INDEX IF NOT EXISTS one_active_intent_per_signature
        ON intents(challenge_code, signature) WHERE status='active'""",
    """CREATE INDEX IF NOT EXISTS facts_by_challenge
        ON facts(challenge_code, created_at)""",
    """CREATE INDEX IF NOT EXISTS events_by_kind ON events(kind, seq)""",
)


# Columns added after the first release, applied by ``_ensure_columns`` when an
# existing board file is opened. Keep this list in lock-step with ``_SCHEMA``.
_ADDED_COLUMNS = (
    ("challenges", "instance_id", "TEXT NOT NULL DEFAULT ''"),
    ("challenges", "epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("intents", "epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("facts", "epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("facts", "status", "TEXT NOT NULL DEFAULT 'active'"),
)


def _encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _decode(value: str | None, default: Any = None) -> Any:
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _require_text(value: Any, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{name} must be a non-empty string")
    return text


class RouterBoard:
    """Durable router state backed by one SQLite file in WAL mode."""

    def __init__(self, path: str | Path = "ctf_router.sqlite3", *,
                 lease_limit: int = MAX_ACTIVE_LEASES):
        lease_limit = int(lease_limit)
        if not 1 <= lease_limit <= MAX_ACTIVE_LEASES:
            raise ValueError(
                f"lease_limit must be between 1 and {MAX_ACTIVE_LEASES}")
        self.lease_limit = lease_limit
        raw_path = str(path)
        self.path: str | Path = (":memory:" if raw_path == ":memory:"
                                 else Path(path).expanduser().resolve())
        if self.path != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        target = str(self.path)
        self._lock = threading.RLock()
        self._closed = False
        try:
            self._db: sqlite3.Connection | None = sqlite3.connect(
                target, timeout=10, check_same_thread=False,
                isolation_level=None)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA busy_timeout=5000")
            mode = self._db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if raw_path != ":memory:" and str(mode).lower() != "wal":
                raise BoardError(f"SQLite WAL unavailable (journal_mode={mode})")
            self._db.execute("PRAGMA journal_size_limit=0")
            self._db.execute("PRAGMA synchronous=FULL")
            self._initialize()
        except RouterError:
            self.close()
            raise
        except sqlite3.DatabaseError as exc:
            self.close()
            raise BoardError(f"cannot open router board: {exc}") from exc

    # ------------------------------------------------------------------
    # connection and transaction helpers
    # ------------------------------------------------------------------
    def _initialize(self) -> None:
        with self._write() as db:
            for statement in _SCHEMA:
                db.execute(statement)
            self._ensure_columns(db)
        checkpoint_wal(self._db)

    def _ensure_columns(self, db: sqlite3.Connection) -> None:
        """Widen a pre-existing board file with columns added after release.

        ``CREATE TABLE IF NOT EXISTS`` leaves an old table untouched, so every
        later column must be declared here with its backfill default. This is
        the schema-compatibility path the Hypothesis migration test exercises.
        """
        for table, column, definition in _ADDED_COLUMNS:
            existing = {row["name"] for row in
                        db.execute(f"PRAGMA table_info({table})").fetchall()}
            if column not in existing:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                if (table, column) == ("facts", "status"):
                    # A board written before epochs existed cannot vouch for the
                    # environment its conclusions came from, so every legacy
                    # conclusion starts out stale and needs re-verification. A
                    # platform receipt keeps its authority.
                    keep = sorted(PLATFORM_AUTHORITY_KINDS)
                    placeholders = ",".join("?" for _ in keep)
                    db.execute(
                        "UPDATE facts SET status='stale' WHERE status='active'"
                        f" AND kind NOT IN ({placeholders})", tuple(keep))

    def _require_db(self) -> sqlite3.Connection:
        if self._closed or self._db is None:
            raise BoardError("router board is closed")
        return self._db

    @contextmanager
    def _write(self):
        with self._lock:
            db = self._require_db()
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.DatabaseError as exc:
                raise BoardError(f"router board transaction failed: {exc}") from exc
            try:
                yield db
            except RouterError:
                self._rollback(db)
                raise
            except sqlite3.DatabaseError as exc:
                self._rollback(db)
                raise BoardError(f"router board transaction failed: {exc}") from exc
            except BaseException:
                self._rollback(db)
                raise
            else:
                try:
                    db.execute("COMMIT")
                except sqlite3.DatabaseError as exc:
                    self._rollback(db)
                    raise BoardError(
                        f"router board commit failed: {exc}") from exc

    @staticmethod
    def _rollback(db: sqlite3.Connection) -> None:
        try:
            db.execute("ROLLBACK")
        except sqlite3.DatabaseError:
            pass

    @contextmanager
    def _read(self):
        with self._lock:
            yield self._require_db()

    def _insert_event(self, db: sqlite3.Connection, kind: str,
                      payload: Mapping[str, Any] | None, created_at: float) -> int:
        cursor = db.execute(
            "INSERT INTO events(kind, payload_json, created_at) VALUES(?,?,?)",
            (kind, _encode(dict(payload or {})), float(created_at)))
        return int(cursor.lastrowid)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            db = self._db
            if db is not None:
                checkpoint_wal(db)
            self._closed = True
            db, self._db = self._db, None
            if db is not None:
                db.close()

    # challenges
    def upsert_challenges(self, challenges: Iterable[Challenge | Mapping[str, Any]]) -> int:
        """Insert or refresh platform fields. Local scheduling state survives."""
        now = time.time()
        changed = 0
        with self._write() as db:
            for item in challenges:
                challenge = item if isinstance(item, Challenge) else Challenge(**item)
                existing = db.execute("SELECT * FROM challenges WHERE code=?",
                                      (challenge.code,)).fetchone()
                if existing is not None:
                    # A platform listing can lag behind an accepted receipt.
                    # Never erase a count that a submission already proved.
                    local_correct = int(existing["correct_flags"])
                    local_flags = int(existing["flag_count"])
                    if local_correct > challenge.correct_flags:
                        challenge = replace(challenge,
                                            correct_flags=local_correct)
                    if local_flags > challenge.flag_count:
                        challenge = replace(challenge, flag_count=local_flags)
                    # A new instance handle means a new environment: conclusions
                    # recorded against the old container no longer hold.
                    old_instance = str(existing["instance_id"] or "").strip()
                    new_instance = str(challenge.instance_id or "").strip()
                    if (old_instance and new_instance
                            and new_instance != old_instance):
                        self._bump_epoch(
                            db, challenge.code,
                            reason="platform_instance_changed", now=now,
                            instance_id=new_instance)
                        changed += 1
                if existing is not None and self._same_platform_fields(existing, challenge):
                    continue
                db.execute(
                    """INSERT INTO challenges(
                        code, difficulty, points, flag_count, correct_flags,
                        status, container_status, container_addr_json,
                        assigned_worker, lease_id, updated_at, description,
                        instance_id, epoch)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(code) DO UPDATE SET
                        difficulty=excluded.difficulty,
                        points=excluded.points,
                        flag_count=excluded.flag_count,
                        correct_flags=excluded.correct_flags,
                        container_status=excluded.container_status,
                        container_addr_json=excluded.container_addr_json,
                        description=excluded.description,
                        updated_at=excluded.updated_at""",
                    (challenge.code, challenge.difficulty, challenge.points,
                     challenge.flag_count, challenge.correct_flags,
                     challenge.status, challenge.container_status,
                     _encode(challenge.container_addr),
                     challenge.assigned_worker, challenge.lease_id, now,
                     challenge.description, str(challenge.instance_id or ""),
                     int(challenge.epoch)))
                changed += 1
                self._insert_event(
                    db, "challenge_upserted",
                    {"code": challenge.code, "created": existing is None}, now)
        return changed

    def _bump_epoch(self, db: sqlite3.Connection, code: str, *,
                    reason: str, now: float,
                    instance_id: str | None = None) -> int:
        """Advance the environment epoch and re-arm its conclusions.

        Runs inside the caller's write transaction so the epoch bump, the fact
        invalidation, and the triggering state change commit as one unit. Every
        conclusion fact of the old epoch becomes ``reverify``; total statements
        of an accepted flag keep their authority and are left untouched.
        Returns the new epoch.
        """
        row = db.execute(
            "SELECT epoch FROM challenges WHERE code=?", (code,)).fetchone()
        if row is None:
            raise BoardError(f"unknown challenge: {code!r}")
        epoch = int(row["epoch"] or 0) + 1
        if instance_id is None:
            db.execute(
                "UPDATE challenges SET epoch=?, updated_at=? WHERE code=?",
                (epoch, now, code))
        else:
            db.execute(
                "UPDATE challenges SET epoch=?, instance_id=?, updated_at=? "
                "WHERE code=?", (epoch, str(instance_id), now, code))
        invalidated = 0
        for fact in db.execute(
                "SELECT fact_id, kind FROM facts WHERE challenge_code=?",
                (code,)).fetchall():
            kind = str(fact["kind"] or "").strip().lower()
            if kind in PLATFORM_AUTHORITY_KINDS:
                continue
            db.execute("UPDATE facts SET status=? WHERE fact_id=?",
                       (FACT_STATUS_REVERIFY, fact["fact_id"]))
            invalidated += 1
        self._insert_event(db, "epoch_bumped", {
            "challenge_code": code, "epoch": epoch, "reason": reason,
            "invalidated_facts": invalidated,
            "instance_id": instance_id}, now)
        return epoch

    def reset_challenge_progress(self, code: str, *, reason: str = "replay",
                                 now: float | None = None) -> Challenge:
        """Reopen a challenge for a replay run, preserving evidence but aging it.

        The statements survive, yet the environment they describe does not:
        the epoch advances, every conclusion fact becomes ``reverify``, and
        attempts made in the old epoch stop blocking replacement workers. An
        accepted flag stays authoritative, because the platform is its witness.
        """
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = db.execute("SELECT * FROM challenges WHERE code=?",
                             (str(code),)).fetchone()
            if row is None:
                raise BoardError(f"unknown challenge: {code!r}")
            self._bump_epoch(db, str(code), reason=reason, now=current)
            lease = db.execute(
                "SELECT * FROM leases WHERE challenge_code=? AND status=?",
                (str(code), LEASE_ACTIVE)).fetchone()
            if lease is not None:
                db.execute("UPDATE leases SET status=? WHERE lease_id=?",
                           (LEASE_RELEASED, lease["lease_id"]))
                self._insert_event(db, "lease_released", {
                    "lease_id": lease["lease_id"], "challenge_code": str(code),
                    "worker_id": lease["worker_id"], "reason": reason,
                    "status": LEASE_RELEASED}, current)
            db.execute(
                """UPDATE challenges SET correct_flags=0, status=?,
                   lease_id=NULL, assigned_worker=NULL, updated_at=?
                   WHERE code=?""",
                (CHALLENGE_OPEN, current, str(code)))
            self._insert_event(db, "challenge_reset", {
                "code": str(code), "reason": reason}, current)
            row = db.execute("SELECT * FROM challenges WHERE code=?",
                             (str(code),)).fetchone()
        return self._row_to_challenge(row)

    @staticmethod
    def _same_platform_fields(row: sqlite3.Row, challenge: Challenge) -> bool:
        return (
            row["difficulty"] == challenge.difficulty
            and int(row["points"]) == challenge.points
            and int(row["flag_count"]) == challenge.flag_count
            and int(row["correct_flags"]) == challenge.correct_flags
            and row["container_status"] == challenge.container_status
            and _decode(row["container_addr_json"]) == challenge.container_addr
            and (row["description"] or "") == challenge.description
        )

    def reconcile_verified_flags(self) -> int:
        """Restore counts already proven by a platform receipt.

        A later challenge listing can omit ``my_solved_question_ids`` while
        the submission ledger still holds the accepted answer. The board
        keeps the receipt in ``flag_verified`` events, so replay the strongest
        count instead of treating a lagging listing as a downgrade.
        """
        restored = 0
        with self._write() as db:
            rows = db.execute(
                "SELECT payload_json FROM events WHERE kind='flag_verified'"
            ).fetchall()
            for row in rows:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                code = str(payload.get("challenge_code") or "").strip()
                if not code:
                    continue
                correct = int(payload.get("correct_flags") or 0)
                total = int(payload.get("flag_count") or 0)
                solved = bool(payload.get("solved"))
                current = db.execute(
                    "SELECT correct_flags, flag_count, status FROM challenges "
                    "WHERE code=?", (code,)).fetchone()
                if current is None:
                    continue
                next_correct = max(int(current["correct_flags"]), correct)
                next_total = max(int(current["flag_count"]), total)
                status = (CHALLENGE_SOLVED if solved
                          else current["status"])
                if (next_correct == int(current["correct_flags"])
                        and next_total == int(current["flag_count"])
                        and status == current["status"]):
                    continue
                db.execute(
                    "UPDATE challenges SET correct_flags=?, flag_count=?, "
                    "status=? WHERE code=?",
                    (next_correct, next_total, status, code))
                restored += 1
        return restored

    def record_flag_attempt(self, challenge_code: str, question_id: str,
                            value: str, status: str) -> None:
        """Remember one submitted value so a restart cannot replay it."""
        code = str(challenge_code or "").strip()
        qid = str(question_id or "flag").strip() or "flag"
        flag = str(value or "").strip()
        if not code or not flag:
            return
        with self._write() as db:
            db.execute(
                "INSERT INTO flag_attempts(challenge_code, question_id, value, "
                "status, created_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(challenge_code, question_id, value) DO UPDATE SET "
                "status=excluded.status, created_at=excluded.created_at",
                (code, qid, flag, str(status or "unknown")[:40], time.time()))

    def flag_attempt_status(self, challenge_code: str, question_id: str,
                            value: str) -> str:
        code = str(challenge_code or "").strip()
        qid = str(question_id or "flag").strip() or "flag"
        flag = str(value or "").strip()
        if not code or not flag:
            return ""
        with self._read() as db:
            row = db.execute(
                "SELECT status FROM flag_attempts WHERE challenge_code=? "
                "AND question_id=? AND value=?", (code, qid, flag)).fetchone()
        return str(row["status"] or "") if row is not None else ""

    def rejected_flag_count(self, challenge_code: str,
                            question_id: str = "") -> int:
        code = str(challenge_code or "").strip()
        if not code:
            return 0
        query = ("SELECT COUNT(*) AS n FROM flag_attempts WHERE "
                 "challenge_code=? AND status IN ('wrong','invalid')")
        values: list[Any] = [code]
        qid = str(question_id or "").strip()
        if qid:
            query += " AND question_id=?"
            values.append(qid)
        with self._read() as db:
            row = db.execute(query, tuple(values)).fetchone()
        return int(row["n"] or 0) if row is not None else 0

    def get_challenge(self, code: str) -> Challenge | None:
        with self._read() as db:
            row = db.execute("SELECT * FROM challenges WHERE code=?",
                             (str(code),)).fetchone()
        return self._row_to_challenge(row) if row is not None else None

    def list_challenges(self, status: str | None = None) -> list[Challenge]:
        query = "SELECT * FROM challenges"
        values: tuple[Any, ...] = ()
        if status is not None:
            query += " WHERE status=?"
            values = (status,)
        with self._read() as db:
            rows = db.execute(query + " ORDER BY code", values).fetchall()
        return [self._row_to_challenge(row) for row in rows]

    def set_challenge_status(self, code: str, status: str, *, reason: str = "",
                             now: float | None = None) -> Challenge:
        """Move a challenge to a new state; terminal states free its lease."""
        if status not in CHALLENGE_STATUSES:
            raise ValueError(f"unknown challenge status: {status!r}")
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = db.execute("SELECT * FROM challenges WHERE code=?",
                             (str(code),)).fetchone()
            if row is None:
                raise BoardError(f"unknown challenge: {code!r}")
            if row["status"] == status:
                return self._row_to_challenge(row)
            if status in TERMINAL_CHALLENGE_STATUSES or status == CHALLENGE_PARKED:
                lease = db.execute(
                    "SELECT * FROM leases WHERE challenge_code=? AND status=?",
                    (str(code), LEASE_ACTIVE)).fetchone()
                if lease is not None:
                    lease_status = (LEASE_COMPLETED if status == CHALLENGE_SOLVED
                                    else LEASE_RELEASED)
                    db.execute("UPDATE leases SET status=? WHERE lease_id=?",
                               (lease_status, lease["lease_id"]))
                    db.execute(
                        """UPDATE challenges SET lease_id=NULL,
                           assigned_worker=NULL WHERE code=?""", (str(code),))
                    self._insert_event(db, "lease_released", {
                        "lease_id": lease["lease_id"], "challenge_code": str(code),
                        "worker_id": lease["worker_id"], "reason": reason,
                        "status": lease_status}, current)
            db.execute("UPDATE challenges SET status=?, updated_at=? WHERE code=?",
                       (status, current, str(code)))
            self._insert_event(db, "challenge_status", {
                "code": str(code), "status": status, "reason": reason}, current)
            row = db.execute("SELECT * FROM challenges WHERE code=?",
                             (str(code),)).fetchone()
        return self._row_to_challenge(row)

    @staticmethod
    def _row_to_challenge(row: sqlite3.Row) -> Challenge:
        return Challenge(
            code=row["code"], difficulty=row["difficulty"],
            points=row["points"], flag_count=row["flag_count"],
            correct_flags=row["correct_flags"], container_status=row["container_status"],
            container_addr=_decode(row["container_addr_json"]),
            description=row["description"] or "", status=row["status"],
            assigned_worker=row["assigned_worker"], lease_id=row["lease_id"],
            instance_id=row["instance_id"] or "", epoch=row["epoch"])

    # intents
    def create_intent(self, intent: Intent, *, fork: bool = False,
                      fork_reason: str = "", now: float | None = None) -> Intent:
        """Create an active intent; duplicate signatures require a fork.

        A fork marks the conflicting active intent ``superseded`` and records
        the reason, preserving the one-active-intent-per-signature rule.
        """
        if not isinstance(intent, Intent):
            intent = Intent(**intent)
        _require_text(intent.signature, "intent signature")
        current = time.time() if now is None else float(now)
        intent_id = intent.intent_id or "intent-" + uuid4().hex
        started_at = intent.started_at or current
        last_progress_at = intent.last_progress_at or started_at
        with self._write() as db:
            stored = db.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
            if stored is not None:
                saved = self._row_to_intent(stored)
                if self._same_intent(saved, intent):
                    return saved
                raise BoardError(f"intent id {intent_id!r} already has different data")
            conflict = db.execute(
                """SELECT * FROM intents WHERE challenge_code=? AND signature=?
                   AND status=?""",
                (intent.challenge_code, intent.signature, INTENT_ACTIVE)
            ).fetchone()
            if conflict is not None and not fork:
                raise DuplicateIntentError(
                    intent.challenge_code, intent.signature, conflict["intent_id"])
            if conflict is not None:
                reason = str(fork_reason or "").strip()
                if not reason:
                    raise DuplicateIntentError(
                        intent.challenge_code, intent.signature, conflict["intent_id"])
                db.execute("UPDATE intents SET status=? WHERE intent_id=?",
                           ("superseded", conflict["intent_id"]))
                self._insert_event(
                    db, "intent_superseded",
                    {"intent_id": conflict["intent_id"],
                     "challenge_code": intent.challenge_code,
                     "signature": intent.signature,
                     "replaced_by": intent_id, "reason": reason}, current)
            db.execute(
                """INSERT INTO intents(
                    intent_id, challenge_code, worker_id, hypothesis, technique,
                    signature, status, started_at, last_progress_at,
                    evidence_refs_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (intent_id, intent.challenge_code, intent.worker_id,
                 intent.hypothesis, intent.technique, intent.signature,
                 intent.status, started_at, last_progress_at,
                 _encode(list(intent.evidence_refs))))
            self._insert_event(
                db, "intent_created",
                {"intent_id": intent_id, "challenge_code": intent.challenge_code,
                 "worker_id": intent.worker_id, "signature": intent.signature,
                 "fork": conflict is not None}, current)
            row = db.execute(
                "SELECT * FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
        return self._row_to_intent(row)

    @staticmethod
    def _same_intent(saved: Intent, requested: Intent) -> bool:
        return (
            saved.challenge_code == requested.challenge_code
            and saved.worker_id == requested.worker_id
            and saved.hypothesis == requested.hypothesis
            and saved.technique == requested.technique
            and saved.signature == requested.signature
            and saved.status == requested.status
            and tuple(saved.evidence_refs) == tuple(requested.evidence_refs)
        )

    def intents(self, challenge_code: str | None = None,
                status: str | None = None) -> list[Intent]:
        query = "SELECT * FROM intents"
        clauses: list[str] = []
        values: list[Any] = []
        if challenge_code is not None:
            clauses.append("challenge_code=?")
            values.append(str(challenge_code))
        if status is not None:
            clauses.append("status=?")
            values.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY started_at, intent_id"
        with self._read() as db:
            rows = db.execute(query, values).fetchall()
        return [self._row_to_intent(row) for row in rows]

    def active_intents(self, challenge_code: str | None = None) -> list[Intent]:
        return self.intents(challenge_code, INTENT_ACTIVE)

    @staticmethod
    def _row_to_intent(row: sqlite3.Row) -> Intent:
        return Intent(
            intent_id=row["intent_id"], challenge_code=row["challenge_code"],
            worker_id=row["worker_id"], hypothesis=row["hypothesis"],
            technique=row["technique"], signature=row["signature"],
            status=row["status"], started_at=row["started_at"],
            last_progress_at=row["last_progress_at"],
            evidence_refs=tuple(_decode(row["evidence_refs_json"], []) or ()),
            epoch=row["epoch"])

    def touch_intent(self, intent_id: str, *, progress: bool = False,
                     status: str | None = None, now: float | None = None) -> bool:
        """Record progress or a status change for one intent."""
        if status is not None and status not in INTENT_STATUSES:
            raise BoardError(f"unknown intent status: {status!r}")
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = db.execute("SELECT * FROM intents WHERE intent_id=?",
                             (intent_id,)).fetchone()
            if row is None:
                return False
            new_status = status or row["status"]
            last_progress = current if progress else row["last_progress_at"]
            db.execute("UPDATE intents SET status=?, last_progress_at=? "
                       "WHERE intent_id=?", (new_status, last_progress, intent_id))
            self._insert_event(db, "intent_updated", {
                "intent_id": intent_id, "challenge_code": row["challenge_code"],
                "progress": bool(progress), "status": new_status}, current)
        return True

    # facts
    def add_fact(self, fact: Fact | Mapping[str, Any]) -> Fact:
        if not isinstance(fact, Fact):
            fact = Fact(**fact)
        fact_id = fact.fact_id or "fact-" + uuid4().hex
        created_at = fact.created_at or time.time()
        # Evidence discipline: a conclusion must record what was observed and
        # where. A platform receipt is exempt because the platform is the
        # witness. Enforced at the only write gate so no caller can skip it.
        if fact.is_conclusion and not str(fact.evidence_ref or "").strip():
            raise BoardError(
                f"conclusion fact {fact_id!r} needs an evidence_ref; record "
                f"the observation, not a bare verdict")
        status = str(fact.status or FACT_STATUS_ACTIVE).strip().lower()
        if status not in FACT_STATUSES:
            raise BoardError(f"unknown fact status: {status!r}")
        with self._write() as db:
            stored = db.execute(
                "SELECT * FROM facts WHERE fact_id=?", (fact_id,)).fetchone()
            if stored is not None:
                saved = self._row_to_fact(stored)
                if self._same_fact(saved, fact):
                    return saved
                raise BoardError(f"fact id {fact_id!r} already has different data")
            # Facts always belong to the environment epoch they were written
            # in; the writer cannot claim an older one, which keeps the
            # "no active conclusion below the current epoch" invariant.
            challenge_row = db.execute(
                "SELECT epoch FROM challenges WHERE code=?",
                (fact.challenge_code,)).fetchone()
            epoch = (int(challenge_row["epoch"]) if challenge_row is not None
                     else int(fact.epoch))
            db.execute(
                """INSERT INTO facts(fact_id, challenge_code, kind, statement,
                    evidence_ref, source_worker, confidence, created_at,
                    epoch, status)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (fact_id, fact.challenge_code, fact.kind, fact.statement,
                 fact.evidence_ref, fact.source_worker, fact.confidence,
                 created_at, epoch, status))
            self._insert_event(
                db, "fact_added",
                {"fact_id": fact_id, "challenge_code": fact.challenge_code,
                 "kind": fact.kind, "epoch": epoch, "status": status},
                created_at)
            row = db.execute(
                "SELECT * FROM facts WHERE fact_id=?", (fact_id,)).fetchone()
        return self._row_to_fact(row)

    @staticmethod
    def _same_fact(saved: Fact, requested: Fact) -> bool:
        return (
            saved.challenge_code == requested.challenge_code
            and saved.kind == requested.kind
            and saved.statement == requested.statement
            and saved.evidence_ref == requested.evidence_ref
            and saved.source_worker == requested.source_worker
            and saved.confidence == requested.confidence)

    def facts(self, challenge_code: str | None = None,
              kinds: Sequence[str] | None = None) -> list[Fact]:
        query = "SELECT * FROM facts"
        clauses: list[str] = []
        values: list[Any] = []
        if challenge_code is not None:
            clauses.append("challenge_code=?")
            values.append(str(challenge_code))
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            values.extend(kinds)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at, fact_id"
        with self._read() as db:
            rows = db.execute(query, values).fetchall()
        return [self._row_to_fact(row) for row in rows]

    @staticmethod
    def _row_to_fact(row: sqlite3.Row) -> Fact:
        return Fact(
            fact_id=row["fact_id"], challenge_code=row["challenge_code"],
            kind=row["kind"], statement=row["statement"],
            evidence_ref=row["evidence_ref"], source_worker=row["source_worker"],
            confidence=row["confidence"], created_at=row["created_at"],
            epoch=row["epoch"], status=row["status"])

    def mark_fact_reverify(self, fact_id: str, *, reason: str = "",
                           actor: str = "reviewer",
                           now: float | None = None) -> bool:
        """Age one conclusion back to ``reverify`` without touching a receipt.

        A reviewer can only question an inference. A ``flag_correct`` fact is
        the platform's verdict, so a model decision must never demote it; the
        call raises instead of silently ignoring that attempt. Returns True
        when the row actually changed, False when it was already reverified.
        """
        fact_id = str(fact_id or "").strip()
        if not fact_id:
            raise BoardError("fact_id is required")
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = db.execute("SELECT * FROM facts WHERE fact_id=?",
                             (fact_id,)).fetchone()
            if row is None:
                raise BoardError(f"unknown fact: {fact_id!r}")
            kind = str(row["kind"])
            if kind in PLATFORM_AUTHORITY_KINDS:
                raise BoardError(
                    f"fact {fact_id!r} is a platform receipt; only the platform "
                    f"can change its standing")
            status = str(row["status"])
            if status == FACT_STATUS_REVERIFY:
                return False
            db.execute("UPDATE facts SET status=? WHERE fact_id=?",
                       (FACT_STATUS_REVERIFY, fact_id))
            self._insert_event(db, "fact_reverify", {
                "fact_id": fact_id, "challenge_code": row["challenge_code"],
                "kind": kind, "from_status": status,
                "reason": str(reason or "")[:300], "actor": str(actor or "")[:40],
                "epoch": int(row["epoch"])}, current)
        return True

    # leases
    def _expire_leases(self, db: sqlite3.Connection, now: float) -> None:
        rows = db.execute(
            "SELECT * FROM leases WHERE status=? AND expires_at<=?",
            (LEASE_ACTIVE, now)).fetchall()
        for row in rows:
            db.execute("UPDATE leases SET status=? WHERE lease_id=?",
                       ("expired", row["lease_id"]))
            db.execute(
                """UPDATE challenges SET lease_id=NULL, assigned_worker=NULL,
                    status=CASE WHEN status='leased' THEN 'open' ELSE status END
                   WHERE code=? AND lease_id=?""",
                (row["challenge_code"], row["lease_id"]))
            self._insert_event(
                db, "lease_expired",
                {"lease_id": row["lease_id"], "challenge_code": row["challenge_code"],
                 "worker_id": row["worker_id"]}, now)

    def acquire_lease(self, challenge_code: str, worker_id: str, *,
                      ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
                      lease_id: str | None = None,
                      now: float | None = None) -> Lease:
        """Acquire a lease, enforcing the global and per-challenge limits."""
        code = _require_text(challenge_code, "challenge_code")
        worker = _require_text(worker_id, "worker_id")
        current = time.time() if now is None else float(now)
        if ttl_seconds <= 0:
            raise BoardError("lease ttl must be positive")
        with self._write() as db:
            self._expire_leases(db, current)
            existing = db.execute(
                "SELECT * FROM leases WHERE challenge_code=? AND status=?",
                (code, LEASE_ACTIVE)).fetchone()
            if existing is not None:
                if existing["worker_id"] == worker:
                    return self._row_to_lease(existing)
                raise LeaseConflictError(
                    f"challenge {code!r} is already leased to "
                    f"{existing['worker_id']!r}")
            count = db.execute(
                "SELECT COUNT(*) FROM leases WHERE status=?",
                (LEASE_ACTIVE,)).fetchone()[0]
            if int(count) >= self.lease_limit:
                raise LeaseLimitError(
                    f"all {self.lease_limit} active container leases are in use")
            challenge = db.execute(
                "SELECT status FROM challenges WHERE code=?", (code,)).fetchone()
            if challenge is not None and challenge["status"] in TERMINAL_CHALLENGE_STATUSES:
                raise BoardError(
                    f"challenge {code!r} is {challenge['status']} and cannot be leased")
            lease = Lease(
                lease_id=lease_id or "lease-" + uuid4().hex,
                challenge_code=code, worker_id=worker,
                acquired_at=current, expires_at=current + float(ttl_seconds))
            db.execute(
                """INSERT INTO leases(lease_id, challenge_code, worker_id,
                    acquired_at, expires_at, status) VALUES(?,?,?,?,?,?)""",
                (lease.lease_id, lease.challenge_code, lease.worker_id,
                 lease.acquired_at, lease.expires_at, lease.status))
            db.execute(
                """UPDATE challenges SET lease_id=?, assigned_worker=?,
                    status=CASE WHEN status='open' THEN 'leased' ELSE status END
                   WHERE code=?""", (lease.lease_id, worker, code))
            self._insert_event(
                db, "lease_acquired",
                {"lease_id": lease.lease_id, "challenge_code": code,
                 "worker_id": worker, "expires_at": lease.expires_at}, current)
        return lease

    def release_lease(self, lease_id: str | Lease, *, reason: str = "released",
                      status: str = "released",
                      now: float | None = None) -> bool:
        """Release one active lease. Releasing twice is a no-op."""
        if status not in LEASE_STATUSES or status == LEASE_ACTIVE:
            raise BoardError(f"invalid release status: {status!r}")
        if isinstance(lease_id, Lease):
            lease_id = lease_id.lease_id
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = db.execute(
                "SELECT * FROM leases WHERE lease_id=?", (str(lease_id),)).fetchone()
            if row is None or row["status"] != LEASE_ACTIVE:
                return False
            db.execute("UPDATE leases SET status=? WHERE lease_id=?",
                       (status, lease_id))
            db.execute(
                """UPDATE challenges SET lease_id=NULL, assigned_worker=NULL,
                    status=CASE WHEN status='leased' THEN 'open' ELSE status END
                   WHERE code=? AND lease_id=?""",
                (row["challenge_code"], lease_id))
            self._insert_event(
                db, "lease_released",
                {"lease_id": lease_id, "challenge_code": row["challenge_code"],
                 "worker_id": row["worker_id"], "reason": reason,
                 "status": status}, current)
        return True

    def active_leases(self) -> list[Lease]:
        current = time.time()
        with self._write() as db:
            self._expire_leases(db, current)
            rows = db.execute(
                "SELECT * FROM leases WHERE status=? ORDER BY acquired_at, lease_id",
                (LEASE_ACTIVE,)).fetchall()
        return [self._row_to_lease(row) for row in rows]

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> Lease:
        return Lease(
            lease_id=row["lease_id"], challenge_code=row["challenge_code"],
            worker_id=row["worker_id"], acquired_at=row["acquired_at"],
            expires_at=row["expires_at"], status=row["status"])

    # budgets
    def _ensure_budget_row(self, db: sqlite3.Connection, challenge_code: str,
                           now: float) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM budgets WHERE challenge_code=?",
            (challenge_code,)).fetchone()
        if row is not None:
            return row
        challenge = db.execute(
            "SELECT difficulty, flag_count FROM challenges WHERE code=?",
            (challenge_code,)).fetchone()
        seconds = budget_seconds_for(
            challenge["difficulty"] if challenge is not None else "medium",
            challenge["flag_count"] if challenge is not None else 1)
        db.execute(
            """INSERT INTO budgets(challenge_code, max_seconds, max_tool_calls,
                max_input_tokens, used_seconds, used_tool_calls,
                used_input_tokens, extensions) VALUES(?,?,?,?,0,0,0,0)""",
            (challenge_code, int(seconds), DEFAULT_TOOL_CALL_BUDGET,
             DEFAULT_INPUT_TOKEN_BUDGET))
        self._insert_event(
            db, "budget_set",
            {"challenge_code": challenge_code, "max_seconds": int(seconds),
             "auto": True}, now)
        return db.execute("SELECT * FROM budgets WHERE challenge_code=?",
                          (challenge_code,)).fetchone()

    def set_budget(self, challenge_code: str, max_seconds: int | None = None, *,
                   max_tool_calls: int | None = None,
                   max_input_tokens: int | None = None,
                   extensions: int | None = None,
                   now: float | None = None) -> Budget:
        code = _require_text(challenge_code, "challenge_code")
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = self._ensure_budget_row(db, code, current)
            values = {
                name: int(requested) if requested is not None else int(row[name])
                for name, requested in (
                    ("max_seconds", max_seconds),
                    ("max_tool_calls", max_tool_calls),
                    ("max_input_tokens", max_input_tokens),
                    ("extensions", extensions))}
            if any(values[name] != int(row[name]) for name in values):
                db.execute(
                    """UPDATE budgets SET max_seconds=?, max_tool_calls=?,
                        max_input_tokens=?, extensions=? WHERE challenge_code=?""",
                    (values["max_seconds"], values["max_tool_calls"],
                     values["max_input_tokens"], values["extensions"], code))
                self._insert_event(
                    db, "budget_set",
                    {"challenge_code": code, **values, "auto": False}, current)
            row = db.execute("SELECT * FROM budgets WHERE challenge_code=?",
                             (code,)).fetchone()
        return self._row_to_budget(row)

    def get_budget(self, challenge_code: str) -> Budget | None:
        with self._read() as db:
            row = db.execute("SELECT * FROM budgets WHERE challenge_code=?",
                             (str(challenge_code),)).fetchone()
        return self._row_to_budget(row) if row is not None else None

    def record_usage(self, challenge_code: str, seconds: float = 0.0, *,
                     tool_calls: int = 0, input_tokens: int = 0,
                     usage_id: str | None = None,
                     now: float | None = None) -> Budget:
        """Add usage counters once per ``usage_id``.

        Without ``usage_id`` the update is a plain increment; callers that
        retry should pass a stable id.
        """
        code = _require_text(challenge_code, "challenge_code")
        current = time.time() if now is None else float(now)
        seconds = float(seconds)
        tool_calls = int(tool_calls)
        input_tokens = int(input_tokens)
        with self._write() as db:
            if usage_id is not None and self._usage_seen(db, str(usage_id)):
                row = self._ensure_budget_row(db, code, current)
                return self._row_to_budget(row)
            self._ensure_budget_row(db, code, current)
            db.execute(
                """UPDATE budgets SET used_seconds=used_seconds+?,
                    used_tool_calls=used_tool_calls+?,
                    used_input_tokens=used_input_tokens+? WHERE challenge_code=?""",
                (seconds, tool_calls, input_tokens, code))
            self._insert_event(db, "budget_usage", {
                "challenge_code": code, "seconds": seconds,
                "tool_calls": tool_calls, "input_tokens": input_tokens,
                "usage_id": usage_id}, current)
            row = db.execute("SELECT * FROM budgets WHERE challenge_code=?",
                             (code,)).fetchone()
        return self._row_to_budget(row)

    @staticmethod
    def _usage_seen(db: sqlite3.Connection, usage_id: str) -> bool:
        rows = db.execute(
            "SELECT payload_json FROM events WHERE kind='budget_usage'").fetchall()
        for row in rows:
            if _decode(row["payload_json"], {}).get("usage_id") == usage_id:
                return True
        return False

    def budget_totals(self) -> dict[str, float]:
        with self._read() as db:
            row = db.execute(
                """SELECT COALESCE(SUM(used_seconds), 0) AS used_seconds,
                          COALESCE(SUM(used_tool_calls), 0) AS used_tool_calls,
                          COALESCE(SUM(used_input_tokens), 0) AS used_input_tokens
                   FROM budgets""").fetchone()
        return {key: row[key] for key in row.keys()}

    @staticmethod
    def _row_to_budget(row: sqlite3.Row) -> Budget:
        return Budget(
            challenge_code=row["challenge_code"], max_seconds=int(row["max_seconds"]),
            max_tool_calls=int(row["max_tool_calls"]),
            max_input_tokens=int(row["max_input_tokens"]),
            used_seconds=float(row["used_seconds"]),
            used_tool_calls=int(row["used_tool_calls"]),
            used_input_tokens=int(row["used_input_tokens"]),
            extensions=int(row["extensions"]))

    # events
    def emit_event(self, kind: str, payload: Mapping[str, Any] | None = None, *,
                   created_at: float | None = None) -> int:
        name = _require_text(kind, "event kind")
        current = time.time() if created_at is None else float(created_at)
        with self._write() as db:
            return self._insert_event(db, name, payload, current)

    def events(self, *, since: int = 0, kind: str | None = None,
               limit: int | None = None) -> list[dict[str, Any]]:
        query = "SELECT seq, kind, payload_json, created_at FROM events WHERE seq>?"
        values: list[Any] = [int(since)]
        if kind is not None:
            query += " AND kind=?"
            values.append(kind)
        query += " ORDER BY seq"
        if limit is not None:
            query += " LIMIT ?"
            values.append(int(limit))
        with self._read() as db:
            rows = db.execute(query, values).fetchall()
        return [{"seq": int(row["seq"]), "kind": row["kind"],
                 "payload": _decode(row["payload_json"], {}),
                 "created_at": float(row["created_at"])} for row in rows]

    # worker work time
    def set_worker_work_seconds(self, worker_id: str, seconds: float) -> None:
        """Persist one worker's accumulated active time across router restarts."""
        name = _require_text(worker_id, "worker id")
        value = max(0.0, float(seconds))
        with self._write() as db:
            db.execute(
                "INSERT OR REPLACE INTO worker_time"
                "(worker_id, work_seconds, updated_at) VALUES (?,?,?)",
                (name, value, time.time()))

    def worker_work_seconds(self) -> dict[str, float]:
        with self._read() as db:
            rows = db.execute(
                "SELECT worker_id, work_seconds FROM worker_time").fetchall()
        return {str(row["worker_id"]): float(row["work_seconds"])
                for row in rows}


# Name used by the implementation document.
CTFRouterBoard = RouterBoard
