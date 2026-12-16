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
import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import unquote_to_bytes
from uuid import uuid4

from adapters.ctf.router_archiver import redact_case_text
from adapters.ctf.ctf_router.contracts import (
    BoardError, Budget, Challenge, CHALLENGE_OPEN, CHALLENGE_PARKED,
    CHALLENGE_SOLVED, CHALLENGE_STATUSES, DEFAULT_INPUT_TOKEN_BUDGET,
    DEFAULT_LEASE_TTL_SECONDS,
    DEFAULT_TOOL_CALL_BUDGET, DuplicateIntentError, FACT_STATUS_ACTIVE,
    FACT_STATUS_REVERIFY, FACT_STATUSES, Fact, Intent, INTENT_ACTIVE,
    INTENT_STATUSES, Lease, LEASE_ACTIVE, LEASE_COMPLETED, LEASE_RELEASED,
    LEASE_STATUSES, LeaseConflictError, LeaseLimitError, MAX_ACTIVE_LEASES,
    FLAG_CORRECT_KIND,
    PLATFORM_AUTHORITY_KINDS, RouterError, TERMINAL_CHALLENGE_STATUSES,
    budget_seconds_for,
)
from oi_core.observability.trace_reader import clean_text
from oi_core.storage.atomic import redact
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
    """CREATE TABLE IF NOT EXISTS flag_submissions (
        submission_id TEXT PRIMARY KEY,
        challenge_code TEXT NOT NULL,
        question_id TEXT NOT NULL,
        value TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL UNIQUE,
        evidence_ref TEXT NOT NULL DEFAULT '',
        source_worker TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        result_status TEXT NOT NULL DEFAULT '',
        error_category TEXT NOT NULL DEFAULT '',
        receipt_json TEXT NOT NULL DEFAULT '{}',
        claim_token TEXT,
        claim_owner TEXT NOT NULL DEFAULT '',
        claim_at REAL,
        lease_expires_at REAL,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        baseline_correct_flags INTEGER NOT NULL DEFAULT 0,
        baseline_question_state TEXT NOT NULL DEFAULT 'unknown',
        reconcile_checks INTEGER NOT NULL DEFAULT 0,
        last_reconcile_question_state TEXT NOT NULL DEFAULT 'unknown',
        reconcile_started_at REAL,
        last_reconcile_at REAL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_attempt_at REAL,
        next_retry_at REAL,
        finished_at REAL
    )""",
    """CREATE TABLE IF NOT EXISTS flag_submission_attempts (
        attempt_id TEXT PRIMARY KEY,
        submission_id TEXT NOT NULL,
        attempt_number INTEGER NOT NULL,
        action TEXT NOT NULL,
        request_fingerprint TEXT NOT NULL,
        status TEXT NOT NULL,
        baseline_correct_flags INTEGER NOT NULL DEFAULT 0,
        baseline_question_state TEXT NOT NULL DEFAULT 'unknown',
        error_category TEXT NOT NULL DEFAULT '',
        receipt_json TEXT NOT NULL DEFAULT '{}',
        started_at REAL NOT NULL,
        finished_at REAL,
        retry_after REAL,
        next_retry_at REAL
    )""",
    """CREATE INDEX IF NOT EXISTS flag_submissions_due
        ON flag_submissions(status, next_retry_at, created_at)""",
    """CREATE INDEX IF NOT EXISTS flag_submissions_by_challenge
        ON flag_submissions(challenge_code, status)""",
    """CREATE INDEX IF NOT EXISTS flag_submission_attempts_by_submission
        ON flag_submission_attempts(submission_id, attempt_number, started_at)""",
    """CREATE TABLE IF NOT EXISTS router_process_leases (
        lease_key TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        pid INTEGER NOT NULL,
        process_token TEXT NOT NULL,
        heartbeat_at REAL NOT NULL,
        expires_at REAL NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS submission_instance_owners (
        lease_id TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL,
        pid INTEGER NOT NULL,
        process_token TEXT NOT NULL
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
    ("flag_submissions", "baseline_question_state",
     "TEXT NOT NULL DEFAULT 'unknown'"),
    ("flag_submissions", "reconcile_checks", "INTEGER NOT NULL DEFAULT 0"),
    ("flag_submissions", "last_reconcile_question_state",
     "TEXT NOT NULL DEFAULT 'unknown'"),
    ("flag_submissions", "reconcile_started_at", "REAL"),
    ("flag_submissions", "last_reconcile_at", "REAL"),
    ("flag_submission_attempts", "baseline_correct_flags",
     "INTEGER NOT NULL DEFAULT 0"),
    ("flag_submission_attempts", "baseline_question_state",
     "TEXT NOT NULL DEFAULT 'unknown'"),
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


def _stable_flag_fact_id(challenge_code: str, question_id: str) -> str:
    digest = hashlib.sha256(question_id.encode("utf-8", "replace")).hexdigest()[:10]
    return f"flag:{challenge_code}:{digest}"


_BASIC_CREDENTIALS_RE = re.compile(
    r"(?i)\bBasic\s+[A-Za-z0-9+/=_-]+")
_URL_AUTHORITY_RE = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]*://)([^@\s?#]+)@([^/\s?#]+)")


def _registered_event_secrets(secrets: Iterable[str]) -> tuple[str, ...]:
    values = {str(secret) for secret in secrets
              if isinstance(secret, str) and secret}
    values.update(
        value for name, value in os.environ.items()
        if value and (name.endswith(("_TOKEN", "_API_KEY"))
                      or name == "LLM_KEY"))
    return tuple(sorted(values, key=len, reverse=True))


def _event_secret_variants(secrets: Iterable[str]) -> tuple[str, ...]:
    variants: set[str] = set()
    for secret in secrets:
        variants.add(secret)
        encoded = secret.encode("utf-8", "replace")
        for altchars in (None, b"-_"):
            value = base64.b64encode(encoded, altchars=altchars).decode("ascii")
            variants.add(value)
            variants.add(value.rstrip("="))
    return tuple(sorted((value for value in variants if value),
                        key=len, reverse=True))


def _is_base64_userinfo(value: str) -> bool:
    if not value:
        return False
    try:
        encoded = unquote_to_bytes(value).decode("ascii")
    except UnicodeDecodeError:
        return False
    if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", encoded):
        return False
    padded = encoded + "=" * (-len(encoded) % 4)
    for altchars in (None, b"-_"):
        try:
            decoded = base64.b64decode(
                padded.encode("ascii"), altchars=altchars, validate=True)
            text = decoded.decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if ":" in text and not any(ord(char) < 0x20 for char in text):
            return True
    return False


def _redact_event_text(value: str, secrets: tuple[str, ...],
                       variants: tuple[str, ...]) -> str:
    redacted = redact(value, secrets)
    text = redacted if isinstance(redacted, str) else str(redacted)
    for variant in variants:
        text = text.replace(variant, "[REDACTED]")
    text = _BASIC_CREDENTIALS_RE.sub("Basic [REDACTED]", text)

    def redact_url_userinfo(match: re.Match[str]) -> str:
        userinfo = match.group(2)
        if _is_base64_userinfo(userinfo):
            return f"{match.group(1)}[REDACTED]@{match.group(3)}"
        return match.group(0)

    text = _URL_AUTHORITY_RE.sub(redact_url_userinfo, text)
    limit = max(2000, min(len(text), 100_000))
    return redact_case_text(clean_text(text, limit=limit))


def redact_event_payload(value: Any, *, secrets: Iterable[str] = ()) -> Any:
    """Recursively redact event text while keeping ordinary JSON structure."""
    if isinstance(secrets, str):
        secrets = (secrets,)
    registered = _registered_event_secrets(secrets)
    variants = _event_secret_variants(registered)

    def clean(item: Any) -> Any:
        if isinstance(item, Mapping):
            result: dict[Any, Any] = {}
            for key, nested in item.items():
                if isinstance(key, str):
                    safe_key: Any = _redact_event_text(key, registered, variants)
                elif key is None or isinstance(key, (bool, int, float)):
                    safe_key = key
                else:
                    safe_key = _redact_event_text(str(key), registered, variants)
                result[safe_key] = clean(nested)
            return result
        if isinstance(item, (list, tuple)):
            return [clean(nested) for nested in item]
        if isinstance(item, str):
            return _redact_event_text(item, registered, variants)
        if item is None or isinstance(item, (bool, int, float)):
            return item
        return _redact_event_text(str(item), registered, variants)

    return clean(value)


def _is_single_flag_challenge(db: sqlite3.Connection,
                              challenge_code: str) -> bool:
    row = db.execute("SELECT flag_count FROM challenges WHERE code=?",
                     (str(challenge_code),)).fetchone()
    return row is None or int(row["flag_count"] or 0) <= 1


def _safe_receipt(value: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep only standard, non-text receipt scalars in the durable audit log."""
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, Any] = {}
    for key in ("status", "accepted", "duplicate", "correct_flags", "flag_count"):
        item = value.get(key)
        if key == "status":
            if str(item or "") in {"correct", "duplicate", "wrong", "invalid",
                                    "accepted", "retryable", "unknown"}:
                result[key] = str(item)
        elif key in {"accepted", "duplicate"}:
            if isinstance(item, bool):
                result[key] = item
        elif isinstance(item, int) and not isinstance(item, bool):
            result[key] = max(0, min(item, 1_000_000))
    return result


class RouterBoard:
    """Durable router state backed by one SQLite file in WAL mode."""

    def __init__(self, path: str | Path = "ctf_router.sqlite3", *,
                 lease_limit: int = MAX_ACTIVE_LEASES,
                 redaction_secrets: Iterable[str] = ()):
        lease_limit = int(lease_limit)
        if not 1 <= lease_limit <= MAX_ACTIVE_LEASES:
            raise ValueError(
                f"lease_limit must be between 1 and {MAX_ACTIVE_LEASES}")
        self.lease_limit = lease_limit
        if isinstance(redaction_secrets, str):
            redaction_secrets = (redaction_secrets,)
        self._redaction_secrets = tuple(
            secret for secret in redaction_secrets
            if isinstance(secret, str) and secret)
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
            self._ensure_flag_submission_indexes(db)
        checkpoint_wal(self._db)

    @staticmethod
    def _ensure_flag_submission_indexes(db: sqlite3.Connection) -> None:
        """Replace the old challenge-wide guard with one guard per question."""
        old = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='one_uncertain_flag_submission_per_challenge'").fetchone()
        if old is not None:
            db.execute("DROP INDEX one_uncertain_flag_submission_per_challenge")
        current = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='one_uncertain_flag_submission_per_question'").fetchone()
        if current is not None:
            columns = [str(row[2]) for row in db.execute(
                "PRAGMA index_info(one_uncertain_flag_submission_per_question)")]
            details = next((row for row in db.execute(
                "PRAGMA index_list(flag_submissions)")
                if row["name"] == "one_uncertain_flag_submission_per_question"),
                None)
            normalized_sql = re.sub(r"[\s\"`]+", "", str(current["sql"] or "").lower())
            if (columns != ["challenge_code", "question_id"]
                    or details is None or int(details["unique"]) != 1
                    or int(details["partial"]) != 1
                    or "wherestatusin('in_flight','unknown')" not in normalized_sql):
                db.execute("DROP INDEX one_uncertain_flag_submission_per_question")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "one_uncertain_flag_submission_per_question "
            "ON flag_submissions(challenge_code, question_id) "
            "WHERE status IN ('in_flight','unknown')")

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
        safe_payload = redact_event_payload(
            payload or {}, secrets=self._redaction_secrets)
        cursor = db.execute(
            "INSERT INTO events(kind, payload_json, created_at) VALUES(?,?,?)",
            (kind, _encode(dict(safe_payload)), float(created_at)))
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
            if _is_single_flag_challenge(db, code):
                submissions = db.execute(
                    "SELECT status, result_status, updated_at FROM flag_submissions "
                    "WHERE challenge_code=? AND value=? ORDER BY updated_at DESC",
                    (code, flag)).fetchall()
                attempts = db.execute(
                    "SELECT status, created_at FROM flag_attempts "
                    "WHERE challenge_code=? AND value=? ORDER BY created_at DESC",
                    (code, flag)).fetchall()
                accepted_states = {"accepted", "duplicate", "correct"}
                terminal_states = {
                    "wrong", "invalid", "auth_error", "task_finished",
                    "protocol_error", "configuration_error", "exhausted",
                    "unattributed", "error",
                }
                candidates: list[tuple[int, float, str]] = []
                for item in submissions:
                    status = str(item["status"] or "")
                    result_status = str(item["result_status"] or "")
                    effective = ((result_status or status)
                                 if status == "accepted" else status)
                    rank = (2 if effective in accepted_states else
                            1 if effective in terminal_states else
                            0 if effective else -1)
                    candidates.append((
                        rank, float(item["updated_at"] or 0), effective))
                for item in attempts:
                    status = str(item["status"] or "")
                    rank = (2 if status in accepted_states else
                            1 if status in terminal_states else
                            0 if status else -1)
                    candidates.append((
                        rank, float(item["created_at"] or 0), status))
                if candidates:
                    return max(candidates,
                               key=lambda item: (item[0], item[1]))[2]
                return ""
            submission = db.execute(
                "SELECT status, result_status FROM flag_submissions "
                "WHERE challenge_code=? AND question_id=? AND value=?",
                (code, qid, flag)).fetchone()
            if submission is not None:
                return (str(submission["result_status"] or "")
                        if submission["status"] == "accepted"
                        else str(submission["status"] or ""))
            row = db.execute(
                "SELECT status FROM flag_attempts WHERE challenge_code=? "
                "AND question_id=? AND value=?", (code, qid, flag)).fetchone()
        return str(row["status"] or "") if row is not None else ""

    # durable flag submission ledger
    def create_flag_submission(self, challenge_code: str, question_id: str,
                               value: str, request_fingerprint: str, *,
                               evidence_ref: str = "", source_worker: str = "",
                               baseline_correct_flags: int = 0,
                               status: str = "ready", now: float | None = None
                               ) -> dict[str, Any]:
        code = _require_text(challenge_code, "challenge_code")
        qid = _require_text(question_id or "flag", "question_id")
        flag = _require_text(value, "value")
        fingerprint = _require_text(request_fingerprint, "request_fingerprint")
        current = time.time() if now is None else float(now)
        with self._write() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO flag_submissions(submission_id, "
                "challenge_code, question_id, value, request_fingerprint, "
                "evidence_ref, source_worker, status, baseline_correct_flags, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, code, qid, flag, fingerprint,
                 str(evidence_ref or "")[:500], str(source_worker or "")[:120],
                 str(status or "ready"), max(0, int(baseline_correct_flags)),
                 current, current))
            row = db.execute(
                "SELECT * FROM flag_submissions WHERE request_fingerprint=?",
                (fingerprint,)).fetchone()
            if row is None:
                raise BoardError("flag submission could not be recorded")
            if row["status"] == "recorded" and str(status or "ready") == "ready":
                db.execute(
                    "UPDATE flag_submissions SET status='ready', result_status='', "
                    "error_category='', updated_at=? WHERE submission_id=? "
                    "AND status='recorded'", (current, row["submission_id"]))
                db.execute(
                    "UPDATE flag_attempts SET status='pending' WHERE challenge_code=? "
                    "AND question_id=? AND value=? AND status='recorded'",
                    (code, qid, flag))
                row = db.execute(
                    "SELECT * FROM flag_submissions WHERE submission_id=?",
                    (row["submission_id"],)).fetchone()
            if inserted.rowcount > 0:
                self._insert_event(db, "flag_submission_candidate", {
                    "submission_id": row["submission_id"],
                    "challenge_code": code, "question_id": qid,
                    "request_fingerprint": fingerprint,
                    "status": str(status or "ready"),
                    "source_worker": str(source_worker or "")[:120]}, current)
                db.execute(
                    "INSERT INTO flag_attempts(challenge_code, question_id, value, "
                    "status, created_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(challenge_code, question_id, value) DO NOTHING",
                    (code, qid, flag,
                     "recorded" if status == "recorded" else "pending", current))
            if str(row["status"] or "") in {"recorded", "ready", "retryable", "unknown"}:
                resolved = self._precheck_stable_flag_fact(db, row, current)
                if resolved is not None:
                    return resolved
                row = db.execute(
                    "SELECT * FROM flag_submissions WHERE submission_id=?",
                    (row["submission_id"],)).fetchone()
            return self._submission_dict(row)

    def flag_submission(self, submission_id: str) -> dict[str, Any] | None:
        with self._read() as db:
            row = db.execute("SELECT * FROM flag_submissions WHERE submission_id=?",
                             (str(submission_id),)).fetchone()
        return self._submission_dict(row) if row is not None else None

    def flag_submission_for_fingerprint(
            self, request_fingerprint: str) -> dict[str, Any] | None:
        with self._read() as db:
            row = db.execute(
                "SELECT * FROM flag_submissions WHERE request_fingerprint=?",
                (str(request_fingerprint),)).fetchone()
        return self._submission_dict(row) if row is not None else None

    def _precheck_stable_flag_fact(
            self, db: sqlite3.Connection, row: sqlite3.Row | Mapping[str, Any],
            now: float, *, attempt_id: str = "") -> dict[str, Any] | None:
        """Resolve a queued submission against its stable flag fact scope."""
        code = str(row["challenge_code"])
        if _is_single_flag_challenge(db, code):
            facts = db.execute(
                "SELECT * FROM facts WHERE challenge_code=? AND kind=? "
                "AND status=? ORDER BY fact_id",
                (code, FLAG_CORRECT_KIND, FACT_STATUS_ACTIVE)).fetchall()
        else:
            fact_id = _stable_flag_fact_id(code, str(row["question_id"]))
            fact = db.execute("SELECT * FROM facts WHERE fact_id=?",
                              (fact_id,)).fetchone()
            facts = [fact] if fact is not None else []
        if not facts:
            return None
        duplicate = all(
            fact["challenge_code"] == code
            and fact["kind"] == FLAG_CORRECT_KIND
            and fact["statement"] == row["value"]
            for fact in facts)
        status = "accepted" if duplicate else "invalid"
        result_status = "duplicate" if duplicate else "invalid"
        error_category = "" if duplicate else "stable_fact_conflict"
        receipt = _safe_receipt({
            "status": result_status, "accepted": duplicate,
            "duplicate": duplicate})
        receipt_json = _encode(receipt)
        current = float(now)
        if not attempt_id:
            active_attempt = db.execute(
                "SELECT attempt_id FROM flag_submission_attempts "
                "WHERE submission_id=? AND status='in_flight' "
                "ORDER BY started_at DESC LIMIT 1",
                (row["submission_id"],)).fetchone()
            if active_attempt is not None:
                attempt_id = str(active_attempt["attempt_id"])
        db.execute(
            "UPDATE flag_submissions SET status=?, result_status=?, "
            "error_category=?, receipt_json=?, claim_token=NULL, claim_owner='', "
            "lease_expires_at=NULL, next_retry_at=NULL, finished_at=?, updated_at=? "
            "WHERE submission_id=?",
            (status, result_status, error_category, receipt_json,
             current, current, row["submission_id"]))
        db.execute(
            "INSERT INTO flag_attempts(challenge_code, question_id, value, status, "
            "created_at) VALUES(?,?,?,?,?) ON CONFLICT(challenge_code, question_id, "
            "value) DO UPDATE SET status=excluded.status, created_at=excluded.created_at",
            (row["challenge_code"], row["question_id"], row["value"],
             "duplicate" if duplicate else "invalid", current))
        if attempt_id:
            db.execute(
                "UPDATE flag_submission_attempts SET status=?, error_category=?, "
                "receipt_json=?, finished_at=? WHERE attempt_id=? "
                "AND submission_id=? AND status='in_flight'",
                (status, error_category, receipt_json, current, attempt_id,
                 row["submission_id"]))
        self._insert_event(
            db,
            "flag_submission_stable_fact_duplicate" if duplicate else
            "flag_submission_stable_fact_conflict",
            {"submission_id": row["submission_id"],
             "challenge_code": row["challenge_code"],
             "question_id": row["question_id"],
             "request_fingerprint": row["request_fingerprint"],
             "status": status, "result_status": result_status,
             "error_category": error_category}, current)
        updated = db.execute(
            "SELECT * FROM flag_submissions WHERE submission_id=?",
            (row["submission_id"],)).fetchone()
        return self._submission_dict(updated)

    def pending_flag_submissions(
            self, challenge_codes: Iterable[str] | None = None, *,
            now: float | None = None) -> list[dict[str, Any]]:
        query = ("SELECT s.* FROM flag_submissions AS s "
                 "JOIN challenges AS c ON c.code=s.challenge_code "
                 "WHERE s.status IN ('recorded','ready','retryable','unknown','in_flight') "
                 "AND c.status NOT IN ('solved','closed')")
        values: list[Any] = []
        codes = sorted({str(code) for code in (challenge_codes or ()) if str(code)})
        if challenge_codes is not None:
            if not codes:
                return []
            query += " AND s.challenge_code IN (" + ",".join("?" for _ in codes) + ")"
            values.extend(codes)
        query += " ORDER BY s.created_at, s.submission_id"
        current = time.time() if now is None else float(now)
        actionable = []
        with self._write() as db:
            rows = db.execute(query, values).fetchall()
            for row in rows:
                if str(row["status"] or "") in {
                        "recorded", "ready", "retryable", "unknown"}:
                    resolved = self._precheck_stable_flag_fact(db, row, current)
                    if resolved is not None:
                        continue
                refreshed = db.execute(
                    "SELECT * FROM flag_submissions WHERE submission_id=?",
                    (row["submission_id"],)).fetchone()
                if refreshed is not None and refreshed["status"] in {
                        "recorded", "ready", "retryable", "unknown", "in_flight"}:
                    actionable.append(self._submission_dict(refreshed))
        return actionable

    def flag_submission_attempts(self, submission_id: str) -> list[dict[str, Any]]:
        with self._read() as db:
            rows = db.execute(
                "SELECT * FROM flag_submission_attempts WHERE submission_id=? "
                "ORDER BY started_at, attempt_id", (str(submission_id),)).fetchall()
        return [dict(row) for row in rows]

    def update_flag_submission_baseline(
            self, submission_id: str, claim_token: str, attempt_id: str, *,
            question_state: str, correct_flags: int, now: float) -> bool:
        state = str(question_state or "unknown")
        if state not in {"present", "absent", "unknown"}:
            state = "unknown"
        current = float(now)
        with self._write() as db:
            row = db.execute(
                "SELECT status, claim_token FROM flag_submissions "
                "WHERE submission_id=?", (str(submission_id),)).fetchone()
            attempt = db.execute(
                "SELECT status FROM flag_submission_attempts WHERE attempt_id=? "
                "AND submission_id=?", (str(attempt_id), str(submission_id))).fetchone()
            if (row is None or row["status"] != "in_flight"
                    or row["claim_token"] != str(claim_token)
                    or attempt is None or attempt["status"] != "in_flight"):
                return False
            count = max(0, int(correct_flags))
            db.execute(
                "UPDATE flag_submissions SET baseline_question_state=?, "
                "baseline_correct_flags=?, updated_at=? WHERE submission_id=?",
                (state, count, current, str(submission_id)))
            db.execute(
                "UPDATE flag_submission_attempts SET baseline_question_state=?, "
                "baseline_correct_flags=? WHERE attempt_id=? AND submission_id=?",
                (state, count, str(attempt_id), str(submission_id)))
            return True

    def claim_flag_submission(self, submission_id: str, owner: str, *,
                              now: float, lease_seconds: float,
                              max_attempts: int, unknown_wait: float,
                              activate_recorded: bool = False
                              ) -> dict[str, Any]:
        """Atomically claim a request or reconciliation action across Routers."""
        sid = str(submission_id)
        current = float(now)
        with self._write() as db:
            row = db.execute("SELECT * FROM flag_submissions WHERE submission_id=?",
                             (sid,)).fetchone()
            if row is None:
                return {"claimed": False, "reason": "missing"}
            status = str(row["status"] or "")
            expiry = float(row["lease_expires_at"] or 0.0)
            if status == "in_flight" and expiry > current:
                return {"claimed": False, "reason": "in_flight",
                        "submission": self._submission_dict(row)}
            if (status == "in_flight"
                    or (status == "unknown" and row["claim_token"])):
                if row["claim_token"] and expiry > current:
                    return {"claimed": False, "reason": "in_flight",
                            "submission": self._submission_dict(row)}
                next_retry = current + max(0.0, float(unknown_wait))
                db.execute(
                    "UPDATE flag_submissions SET status='unknown', "
                    "result_status='unknown', error_category='interrupted', "
                    "claim_token=NULL, claim_owner='', lease_expires_at=NULL, "
                    "next_retry_at=?, updated_at=? WHERE submission_id=?",
                    (next_retry, current, sid))
                db.execute(
                    "UPDATE flag_submission_attempts SET status='unknown', "
                    "error_category='interrupted', finished_at=? "
                    "WHERE attempt_id=(SELECT attempt_id FROM flag_submission_attempts "
                    "WHERE submission_id=? AND status='in_flight' "
                    "ORDER BY attempt_number DESC, started_at DESC LIMIT 1)",
                    (current, sid))
                self._insert_event(db, "flag_submission_recovered_unknown", {
                    "submission_id": sid, "challenge_code": row["challenge_code"],
                    "question_id": row["question_id"],
                    "request_fingerprint": row["request_fingerprint"],
                    "expired_action": ("submit" if status == "in_flight"
                                       else "reconcile"),
                    "next_retry_at": next_retry,
                    "selection_basis": "expired_claim_requires_reconcile"}, current)
                row = db.execute("SELECT * FROM flag_submissions WHERE submission_id=?",
                                 (sid,)).fetchone()
                status = "unknown"
            if status in {"recorded", "ready", "retryable", "unknown"}:
                resolved = self._precheck_stable_flag_fact(db, row, current)
                if resolved is not None:
                    return {"claimed": False, "reason": "stable_fact",
                            "submission": resolved}
                row = db.execute(
                    "SELECT * FROM flag_submissions WHERE submission_id=?",
                    (sid,)).fetchone()
                status = str(row["status"] or "")
            challenge = db.execute(
                "SELECT status, flag_count FROM challenges WHERE code=?",
                (row["challenge_code"],)).fetchone()
            if (challenge is None
                    or challenge["status"] in TERMINAL_CHALLENGE_STATUSES):
                raise BoardError(
                    "terminal or missing challenge cannot accept a flag submission")
            if status == "recorded":
                if not activate_recorded:
                    return {"claimed": False, "reason": "not_actionable",
                            "submission": self._submission_dict(row)}
                db.execute(
                    "UPDATE flag_submissions SET status='ready', result_status='', "
                    "error_category='', updated_at=? WHERE submission_id=? "
                    "AND status='recorded'", (current, sid))
                db.execute(
                    "UPDATE flag_attempts SET status='pending' WHERE challenge_code=? "
                    "AND question_id=? AND value=? AND status='recorded'",
                    (row["challenge_code"], row["question_id"], row["value"]))
                row = db.execute(
                    "SELECT * FROM flag_submissions WHERE submission_id=?",
                    (sid,)).fetchone()
                status = "ready"
            if status in {"accepted", "wrong", "invalid", "recorded", "auth_error",
                          "task_finished", "protocol_error", "configuration_error",
                          "exhausted", "unattributed"}:
                return {"claimed": False, "reason": "terminal",
                        "submission": self._submission_dict(row)}
            if expiry > current and row["claim_token"]:
                return {"claimed": False, "reason": "claimed",
                        "submission": self._submission_dict(row)}
            next_retry = row["next_retry_at"]
            if next_retry is not None and float(next_retry) > current:
                return {"claimed": False, "reason": "backoff",
                        "submission": self._submission_dict(row)}
            if status == "unknown":
                action = "reconcile"
            elif status in {"ready", "retryable"}:
                action = "submit"
                if int(row["attempt_count"] or 0) >= int(max_attempts):
                    db.execute(
                        "UPDATE flag_submissions SET status='exhausted', "
                        "result_status='retryable', error_category='max_attempts', "
                        "finished_at=?, updated_at=? WHERE submission_id=?",
                        (current, current, sid))
                    self._insert_event(db, "flag_submission_exhausted", {
                        "submission_id": sid, "challenge_code": row["challenge_code"],
                        "question_id": row["question_id"],
                        "request_fingerprint": row["request_fingerprint"],
                        "attempt_count": int(row["attempt_count"] or 0),
                        "selection_basis": "maximum_attempts_reached"}, current)
                    row = db.execute(
                        "SELECT * FROM flag_submissions WHERE submission_id=?",
                        (sid,)).fetchone()
                    return {"claimed": False, "reason": "exhausted",
                            "submission": self._submission_dict(row)}
            else:
                return {"claimed": False, "reason": "not_actionable",
                        "submission": self._submission_dict(row)}
            other_query = (
                "SELECT submission_id FROM flag_submissions "
                "WHERE challenge_code=? AND submission_id<>? "
                "AND status IN ('in_flight','unknown')")
            other_values: list[Any] = [row["challenge_code"], sid]
            if int(challenge["flag_count"] or 0) > 1:
                other_query += " AND question_id=?"
                other_values.append(row["question_id"])
            other = db.execute(other_query + " LIMIT 1",
                               tuple(other_values)).fetchone()
            if other is not None:
                return {"claimed": False, "reason": "challenge_uncertain",
                        "blocking_submission_id": other["submission_id"],
                        "submission": self._submission_dict(row)}
            token = uuid4().hex
            previous_attempt = db.execute(
                "SELECT MAX(attempt_number) FROM flag_submission_attempts "
                "WHERE submission_id=?", (sid,)).fetchone()[0]
            attempt_number = int(previous_attempt or 0) + 1
            attempt_count = int(row["attempt_count"] or 0) + (1 if action == "submit" else 0)
            attempt_id = uuid4().hex
            claimed_status = "in_flight" if action == "submit" else "unknown"
            baseline = int(row["baseline_correct_flags"] or 0)
            if action == "submit":
                challenge = db.execute(
                    "SELECT correct_flags FROM challenges WHERE code=?",
                    (row["challenge_code"],)).fetchone()
                if challenge is not None:
                    baseline = max(0, int(challenge["correct_flags"] or 0))
            db.execute(
                "UPDATE flag_submissions SET status=?, claim_token=?, "
                "claim_owner=?, claim_at=?, lease_expires_at=?, "
                "attempt_count=?, last_attempt_at=?, updated_at=?, "
                "baseline_correct_flags=? "
                ", baseline_question_state=CASE WHEN ?='submit' THEN 'unknown' "
                "ELSE baseline_question_state END, "
                "reconcile_checks=CASE WHEN ?='submit' THEN 0 ELSE reconcile_checks END, "
                "reconcile_started_at=CASE WHEN ?='submit' THEN NULL ELSE reconcile_started_at END, "
                "last_reconcile_at=CASE WHEN ?='submit' THEN NULL ELSE last_reconcile_at END "
                "WHERE submission_id=?",
                (claimed_status, token, str(owner or "router")[:120], current,
                 current + max(1.0, float(lease_seconds)), attempt_count,
                 current, current, baseline, action, action, action, action, sid))
            db.execute(
                "INSERT INTO flag_submission_attempts(attempt_id, submission_id, "
                "attempt_number, action, request_fingerprint, status, started_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (attempt_id, sid, attempt_number, action,
                 row["request_fingerprint"], "in_flight", current))
            self._insert_event(db, "flag_submission_attempt_started", {
                "submission_id": sid, "attempt_id": attempt_id,
                "challenge_code": row["challenge_code"],
                "question_id": row["question_id"], "action": action,
                "attempt_number": attempt_number,
                "claim_owner": str(owner or "router")[:120],
                "request_fingerprint": row["request_fingerprint"],
                "selection_basis": ("due_retry" if status == "retryable"
                                    else "unknown_requires_reconcile"
                                    if status == "unknown" else "new_candidate")}, current)
            updated = db.execute("SELECT * FROM flag_submissions WHERE submission_id=?",
                                 (sid,)).fetchone()
            return {"claimed": True, "action": action, "claim_token": token,
                    "attempt_id": attempt_id, "attempt_number": attempt_number,
                    "submission": self._submission_dict(updated)}

    def finish_flag_submission(self, submission_id: str, claim_token: str,
                               attempt_id: str, *, status: str,
                               result_status: str, error_category: str = "",
                               receipt: Mapping[str, Any] | None = None,
                               retry_after: float | None = None,
                               next_retry_at: float | None = None,
                               reconcile_question_state: str = "unknown",
                               reconcile_checks: int = 0,
                               reconcile_started_at: float | None = None,
                               last_reconcile_at: float | None = None,
                               now: float | None = None) -> dict[str, Any] | None:
        """Persist a normalized outcome and accepted fact atomically."""
        sid, token, aid = str(submission_id), str(claim_token), str(attempt_id)
        current = time.time() if now is None else float(now)
        status = str(status or "unknown")
        result_status = str(result_status or status)
        error_category = str(error_category or "")[:80]
        safe_receipt = _safe_receipt(receipt)
        receipt_json = _encode(safe_receipt)
        terminal = status in {
            "accepted", "wrong", "invalid", "recorded", "auth_error",
            "task_finished", "protocol_error", "configuration_error", "exhausted",
            "unattributed",
        }
        with self._write() as db:
            row = db.execute("SELECT * FROM flag_submissions WHERE submission_id=?",
                             (sid,)).fetchone()
            if row is None or row["claim_token"] != token:
                return None
            if row["status"] not in {"in_flight", "unknown"}:
                return None
            attempt = db.execute(
                "SELECT status FROM flag_submission_attempts WHERE attempt_id=? "
                "AND submission_id=?", (aid, sid)).fetchone()
            if attempt is None or attempt["status"] != "in_flight":
                return None
            if status in {"accepted", "duplicate"}:
                resolved = self._precheck_stable_flag_fact(
                    db, row, current, attempt_id=aid)
                if resolved is not None:
                    return resolved
                status = "accepted"
                result_status = "duplicate" if result_status == "duplicate" else "correct"
                challenge = db.execute(
                    "SELECT * FROM challenges WHERE code=?",
                    (row["challenge_code"],)).fetchone()
                if challenge is None:
                    raise BoardError("accepted flag references an unknown challenge")
                qid = str(row["question_id"])
                single_flag = int(challenge["flag_count"] or 0) <= 1
                fact_question_id = "flag" if single_flag else qid
                fact_id = _stable_flag_fact_id(
                    str(row["challenge_code"]), fact_question_id)
                fact = db.execute("SELECT * FROM facts WHERE fact_id=?",
                                  (fact_id,)).fetchone()
                is_new_fact = (fact is None or
                               (single_flag
                                and fact["status"] != FACT_STATUS_ACTIVE))
                if fact is None:
                    epoch = int(challenge["epoch"] or 0)
                    db.execute(
                        "INSERT INTO facts(fact_id, challenge_code, kind, statement, "
                        "evidence_ref, source_worker, confidence, created_at, epoch, status) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (fact_id, row["challenge_code"], FLAG_CORRECT_KIND,
                         row["value"], "submission:" + sid, row["source_worker"],
                         1.0, current, epoch, FACT_STATUS_ACTIVE))
                    self._insert_event(db, "fact_added", {
                        "fact_id": fact_id, "challenge_code": row["challenge_code"],
                        "kind": FLAG_CORRECT_KIND, "epoch": epoch,
                        "status": FACT_STATUS_ACTIVE}, current)
                elif single_flag and fact["status"] != FACT_STATUS_ACTIVE:
                    epoch = int(challenge["epoch"] or 0)
                    db.execute(
                        "UPDATE facts SET statement=?, evidence_ref=?, "
                        "source_worker=?, confidence=1.0, created_at=?, epoch=?, "
                        "status=? WHERE fact_id=?",
                        (row["value"], "submission:" + sid, row["source_worker"],
                         current, epoch, FACT_STATUS_ACTIVE, fact_id))
                    self._insert_event(db, "fact_added", {
                        "fact_id": fact_id, "challenge_code": row["challenge_code"],
                        "kind": FLAG_CORRECT_KIND, "epoch": epoch,
                        "status": FACT_STATUS_ACTIVE}, current)
                elif (fact["challenge_code"] != row["challenge_code"]
                      or fact["kind"] != FLAG_CORRECT_KIND
                      or fact["statement"] != row["value"]):
                    raise BoardError("accepted flag conflicts with the stable question fact")
                old_correct = int(challenge["correct_flags"] or 0)
                confirmed_facts = int(db.execute(
                    "SELECT COUNT(*) FROM facts WHERE challenge_code=? "
                    "AND kind=? AND status=?",
                    (row["challenge_code"], FLAG_CORRECT_KIND,
                     FACT_STATUS_ACTIVE)).fetchone()[0])
                count = max(old_correct, confirmed_facts,
                            int(row["baseline_correct_flags"] or 0))
                if is_new_fact:
                    count = max(count, int(row["baseline_correct_flags"] or 0) + 1)
                count = min(max(1, int(challenge["flag_count"] or 1)), count)
                solved = count >= max(1, int(challenge["flag_count"] or 1))
                challenge_status = CHALLENGE_SOLVED if solved else challenge["status"]
                db.execute(
                    "UPDATE challenges SET correct_flags=?, status=?, updated_at=? "
                    "WHERE code=?", (count, challenge_status, current,
                                     row["challenge_code"]))
                legacy_status = result_status
                db.execute(
                    "INSERT INTO flag_attempts(challenge_code, question_id, value, "
                    "status, created_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(challenge_code, question_id, value) DO UPDATE SET "
                    "status=excluded.status, created_at=excluded.created_at",
                    (row["challenge_code"], qid, row["value"], legacy_status, current))
                self._insert_event(db, "flag_verified", {
                    "submission_id": sid, "challenge_code": row["challenge_code"],
                    "question_id": qid,
                    "request_fingerprint": row["request_fingerprint"],
                    "status": result_status, "correct_flags": count,
                    "flag_count": int(challenge["flag_count"] or 1),
                    "solved": solved, "receipt": safe_receipt}, current)
            elif status in {"wrong", "invalid"}:
                db.execute(
                    "INSERT INTO flag_attempts(challenge_code, question_id, value, "
                    "status, created_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(challenge_code, question_id, value) DO UPDATE SET "
                    "status=excluded.status, created_at=excluded.created_at",
                    (row["challenge_code"], row["question_id"], row["value"],
                     status, current))
            elif status == "unattributed":
                db.execute(
                    "INSERT INTO flag_attempts(challenge_code, question_id, value, "
                    "status, created_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(challenge_code, question_id, value) DO UPDATE SET "
                    "status=excluded.status, created_at=excluded.created_at",
                    (row["challenge_code"], row["question_id"], row["value"],
                     status, current))
            elif status not in {"retryable", "unknown"}:
                db.execute(
                    "INSERT INTO flag_attempts(challenge_code, question_id, value, "
                    "status, created_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(challenge_code, question_id, value) DO UPDATE SET "
                    "status=excluded.status, created_at=excluded.created_at",
                    (row["challenge_code"], row["question_id"], row["value"],
                     "error", current))
            attempt_count = int(row["attempt_count"] or 0)
            if (status in {"retryable", "unattributed"}
                    and error_category in {"submission_instance_unavailable",
                                           "question_previously_solved",
                                           "command_start_failed",
                                           "terminal_challenge"}):
                attempt_count = max(0, attempt_count - 1)
            reconcile_state = str(reconcile_question_state or "unknown")
            if reconcile_state not in {"present", "absent", "unknown"}:
                reconcile_state = "unknown"
            db.execute(
                "UPDATE flag_submissions SET status=?, result_status=?, "
                "error_category=?, receipt_json=?, claim_token=NULL, claim_owner='', "
                "lease_expires_at=NULL, attempt_count=?, updated_at=?, "
                "next_retry_at=?, finished_at=?, reconcile_checks=?, "
                "last_reconcile_question_state=?, reconcile_started_at=?, "
                "last_reconcile_at=? "
                "WHERE submission_id=?",
                (status, result_status[:40], error_category, receipt_json,
                 attempt_count, current, next_retry_at,
                 current if terminal else None, max(0, int(reconcile_checks)),
                 reconcile_state, reconcile_started_at, last_reconcile_at, sid))
            db.execute(
                "UPDATE flag_submission_attempts SET status=?, error_category=?, "
                "receipt_json=?, finished_at=?, retry_after=?, next_retry_at=? "
                "WHERE attempt_id=? AND submission_id=?",
                (status, error_category, receipt_json, current, retry_after,
                 next_retry_at, aid, sid))
            self._insert_event(db, "flag_submission_state", {
                "submission_id": sid, "attempt_id": aid,
                "challenge_code": row["challenge_code"],
                "question_id": row["question_id"],
                "request_fingerprint": row["request_fingerprint"],
                "status": status, "result_status": result_status[:40],
                "error_category": error_category, "receipt": safe_receipt,
                "retry_after": retry_after, "next_retry_at": next_retry_at,
                "finished_at": current if terminal else None}, current)
            updated = db.execute("SELECT * FROM flag_submissions WHERE submission_id=?",
                                 (sid,)).fetchone()
            return self._submission_dict(updated)

    @staticmethod
    def _submission_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["receipt"] = _decode(result.pop("receipt_json", "{}"), {})
        return result

    def rejected_flag_count(self, challenge_code: str,
                            question_id: str = "") -> int:
        code = str(challenge_code or "").strip()
        if not code:
            return 0
        with self._read() as db:
            query = ("SELECT COUNT(*) AS n FROM flag_attempts WHERE "
                     "challenge_code=? AND status IN ('wrong','invalid')")
            values: list[Any] = [code]
            qid = str(question_id or "").strip()
            if not _is_single_flag_challenge(db, code) and qid:
                query += " AND question_id=?"
                values.append(qid)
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
                keep_submission_lease = (
                    status in TERMINAL_CHALLENGE_STATUSES
                    and lease is not None
                    and str(lease["worker_id"] or "").startswith("submission:"))
                if lease is not None and not keep_submission_lease:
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
            "SELECT * FROM leases WHERE status=? AND expires_at<=? "
            "AND worker_id NOT LIKE 'submission:%'",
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
                      process_owner_id: str = "",
                      process_pid: int | None = None,
                      process_token: str = "",
                      now: float | None = None) -> Lease:
        """Acquire a lease, enforcing the global and per-challenge limits."""
        code = _require_text(challenge_code, "challenge_code")
        worker = _require_text(worker_id, "worker_id")
        owner = str(process_owner_id or "").strip()
        token = str(process_token or "").strip()
        pid = int(process_pid) if process_pid is not None else None
        if (owner or token or pid is not None) and not (owner and token and pid):
            raise BoardError("submission lease process ownership is incomplete")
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
                    if owner:
                        stored_owner = db.execute(
                            "SELECT owner_id, pid, process_token "
                            "FROM submission_instance_owners WHERE lease_id=?",
                            (existing["lease_id"],)).fetchone()
                        if stored_owner is None:
                            db.execute(
                                "INSERT INTO submission_instance_owners "
                                "(lease_id, owner_id, pid, process_token) "
                                "VALUES(?,?,?,?)",
                                (existing["lease_id"], owner, pid, token))
                        elif (stored_owner["owner_id"] != owner
                              or int(stored_owner["pid"]) != pid
                              or stored_owner["process_token"] != token):
                            raise BoardError(
                                "submission lease belongs to another process")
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
            if owner:
                db.execute(
                    "INSERT INTO submission_instance_owners "
                    "(lease_id, owner_id, pid, process_token) VALUES(?,?,?,?)",
                    (lease.lease_id, owner, pid, token))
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
            db.execute("DELETE FROM submission_instance_owners WHERE lease_id=?",
                       (str(lease_id),))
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

    def renew_lease(self, lease_id: str | Lease, *, ttl_seconds: float,
                    now: float | None = None) -> bool:
        if isinstance(lease_id, Lease):
            lease_id = lease_id.lease_id
        if float(ttl_seconds) <= 0:
            raise BoardError("lease ttl must be positive")
        current = time.time() if now is None else float(now)
        with self._write() as db:
            row = db.execute(
                "SELECT * FROM leases WHERE lease_id=? AND status=?",
                (str(lease_id), LEASE_ACTIVE)).fetchone()
            if row is None:
                return False
            expires_at = current + float(ttl_seconds)
            db.execute("UPDATE leases SET expires_at=? WHERE lease_id=?",
                       (expires_at, str(lease_id)))
            self._insert_event(db, "lease_renewed", {
                "lease_id": str(lease_id), "challenge_code": row["challenge_code"],
                "worker_id": row["worker_id"], "expires_at": expires_at}, current)
        return True

    def submission_instance_owner(self, lease_id: str | Lease) -> dict[str, Any] | None:
        if isinstance(lease_id, Lease):
            lease_id = lease_id.lease_id
        with self._read() as db:
            row = db.execute(
                "SELECT * FROM submission_instance_owners WHERE lease_id=?",
                (str(lease_id),)).fetchone()
        return dict(row) if row is not None else None

    def router_process_lease(self) -> dict[str, Any] | None:
        with self._read() as db:
            row = db.execute(
                "SELECT * FROM router_process_leases WHERE lease_key='router'").fetchone()
        return dict(row) if row is not None else None

    def claim_router_process_lease(
            self, owner_id: str, pid: int, process_token: str, *, now: float,
            lease_seconds: float, expected_owner_id: str | None = None) -> bool:
        owner = _require_text(owner_id, "owner_id")
        token = _require_text(process_token, "process_token")
        process_id = int(pid)
        current = float(now)
        expires_at = current + max(1.0, float(lease_seconds))
        with self._write() as db:
            row = db.execute(
                "SELECT * FROM router_process_leases WHERE lease_key='router'").fetchone()
            if row is not None:
                if (row["owner_id"] == owner and int(row["pid"]) == process_id
                        and row["process_token"] == token):
                    db.execute(
                        "UPDATE router_process_leases SET heartbeat_at=?, expires_at=? "
                        "WHERE lease_key='router' AND owner_id=?",
                        (current, expires_at, owner))
                    return True
                if expected_owner_id is None or row["owner_id"] != str(expected_owner_id):
                    return False
                updated = db.execute(
                    "UPDATE router_process_leases SET owner_id=?, pid=?, "
                    "process_token=?, heartbeat_at=?, expires_at=? "
                    "WHERE lease_key='router' AND owner_id=?",
                    (owner, process_id, token, current, expires_at,
                     str(expected_owner_id)))
                return updated.rowcount == 1
            if expected_owner_id is not None:
                return False
            db.execute(
                "INSERT INTO router_process_leases(lease_key, owner_id, pid, "
                "process_token, heartbeat_at, expires_at) VALUES('router',?,?,?,?,?)",
                (owner, process_id, token, current, expires_at))
            self._insert_event(db, "router_process_lease_acquired", {
                "owner_id": owner, "pid": process_id, "expires_at": expires_at}, current)
            return True

    def renew_router_process_lease(self, owner_id: str, pid: int,
                                   process_token: str, *, now: float,
                                   lease_seconds: float) -> None:
        owner = _require_text(owner_id, "owner_id")
        current = float(now)
        with self._write() as db:
            updated = db.execute(
                "UPDATE router_process_leases SET heartbeat_at=?, expires_at=? "
                "WHERE lease_key='router' AND owner_id=? AND pid=? "
                "AND process_token=?",
                (current, current + max(1.0, float(lease_seconds)), owner,
                 int(pid), _require_text(process_token, "process_token")))
            if updated.rowcount != 1:
                raise BoardError("router process lease ownership was lost")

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
