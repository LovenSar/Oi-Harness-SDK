"""Conversation sessions: one directory per session, switchable from the UI.

Layout::

    <base>/providers.json          # global provider layout (no keys)
    <base>/sessions/index.json     # session records + active id
    <base>/sessions/<id>/          # one session
        journal/runtime.db
        journal/events.jsonl
        ... tool files created by bash/read_file/write_file

Every session owns its journal and working directory, so switching a session
switches the conversation, the tool sandbox and the event stream together.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping
from uuid import uuid4

from .model import resolve_default_config
from .providers import ProviderStore, resolve_svip_config
from .verifier_registry import (
    VerifierDescriptor, VerifierFactoryRegistry, VerifierRegistry,
)

if TYPE_CHECKING:
    from .server import ChatSession


def _new_id() -> str:
    return time.strftime("s-%Y%m%d-%H%M%S-") + uuid4().hex[:6]


def _atomic_write_json(path: Path, payload: Any) -> None:
    try:
        from oi_core.storage.atomic import atomic_json
    except ImportError:
        atomic_json = None
    if atomic_json is not None:
        atomic_json(path, payload)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        from oi_core.storage.sqlite_util import open_sqlite
        connection = open_sqlite(uri, uri=True, timeout=5.0, read_only=True)
    except (ImportError, TypeError):
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
    connection.execute("PRAGMA busy_timeout=5000")
    return connection


class SessionManager:
    """Owns every open ChatSession plus the on-disk index.

    ``goal_verifier_*`` 与 ``engineer_batch_verifier_*`` 是宿主在进程内
    显式注入的确定性验证器能力，会原样转发给每个 ChatSession 做校验与
    绑定；未显式提供注册表时，各会话仍各自持有独立 VerifierRegistry。
    """

    def __init__(self, base_workspace: Path, *, providers: ProviderStore | None = None,
                 model: str | None = None, base_url: str | None = None,
                 context_window: int = 32000, compact_budget: int = 16000,
                 approval: bool = True,
                 reasoning_effort: str | None = None,
                 intent_arbitrator: Any | None = None,
                 goal_verifier: Any | None = None,
                 goal_verifier_descriptor: VerifierDescriptor | Mapping[str, Any] | None = None,
                 goal_verifier_registry: VerifierRegistry | Any | None = None,
                 goal_verifier_factories: VerifierFactoryRegistry | Any | None = None,
                 engineer_batch_verifier: Any | None = None,
                 engineer_batch_verifier_descriptor: VerifierDescriptor | Mapping[str, Any] | None = None,
                 engineer_batch_verifier_registry: VerifierRegistry | Any | None = None) -> None:
        self.base = Path(base_workspace).resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.sessions_dir = self.base / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.sessions_dir / "index.json"
        default_base, default_model = resolve_default_config()
        svip = resolve_svip_config()
        default_base = str(base_url or "").strip() or svip["base_url"] or default_base
        default_model = str(model or "").strip() or svip["model"] or default_model
        self.providers = providers or ProviderStore(
            self.base, default_base_url=default_base, default_model=default_model)
        self._model = model
        self._base_url = base_url
        self._reasoning_effort = reasoning_effort
        self._context_window = context_window
        self._compact_budget = compact_budget
        self._approval = bool(approval)
        self._intent_arbitrator = intent_arbitrator
        # 验证器 callable 与注册表只留在进程内，不写入会话索引或 Goal 快照。
        self._goal_verifier = goal_verifier
        self._goal_verifier_descriptor = goal_verifier_descriptor
        self._goal_verifier_registry = goal_verifier_registry
        self._goal_verifier_factories = goal_verifier_factories
        self._engineer_batch_verifier = engineer_batch_verifier
        self._engineer_batch_verifier_descriptor = engineer_batch_verifier_descriptor
        self._engineer_batch_verifier_registry = engineer_batch_verifier_registry
        self.records: list[dict[str, Any]] = []
        self._sessions: dict[str, ChatSession] = {}
        self._journal_counts: dict[str, tuple[int, int, str]] = {}
        self.active_id = ""
        self._lock = threading.RLock()
        self._load()

    # -- index --------------------------------------------------------
    def _load(self) -> None:
        with self._lock:
            if self.index_path.is_file():
                try:
                    data = json.loads(self.index_path.read_text(encoding="utf-8"))
                except Exception:
                    data = {}
                self.records = [record for record in data.get("sessions") or []
                                if isinstance(record, dict) and record.get("id")]
                self.active_id = str(data.get("active") or "")
            if not self.records:
                record = self._new_record("会话 1")
                self.records = [record]
                self.active_id = record["id"]
            if self.active_id not in {record["id"] for record in self.records}:
                self.active_id = self.records[0]["id"]
            self._save_index()
            self._instantiate(self.active_id)

    def _save_index(self) -> None:
        with self._lock:
            payload = {"active": self.active_id,
                       "sessions": [{"id": record["id"], "name": record["name"],
                                     "created": record["created"],
                                     "workspace": record["workspace"],
                                     "model": str(record.get("model") or "")}
                                    for record in self.records]}
            _atomic_write_json(self.index_path, payload)

    def _new_record(self, name: str) -> dict[str, Any]:
        session_id = _new_id()
        workspace = self.sessions_dir / session_id
        workspace.mkdir(parents=True, exist_ok=True)
        model = self._model or str(getattr(self.providers.active, "model", "") or "")
        return {"id": session_id, "name": name.strip() or session_id,
                "created": time.time(), "workspace": str(workspace),
                "model": model}

    def _next_name(self) -> str:
        highest = 0
        for record in self.records:
            match = re.fullmatch(r"会话\s+(\d+)", str(record.get("name") or ""))
            if match:
                highest = max(highest, int(match.group(1)))
        return f"会话 {highest + 1}"

    # -- sessions -----------------------------------------------------
    def _instantiate(self, session_id: str) -> ChatSession | None:
        with self._lock:
            if session_id in self._sessions:
                return self._sessions[session_id]
            record = self._record(session_id)
            if record is None:
                return None
            from .server import ChatSession

            record_model = str(record.get("model") or "").strip()
            session = ChatSession(
                Path(record["workspace"]), providers=self.providers, defer_catalog=True,
                model=record_model or self._model, base_url=self._base_url,
                context_window=self._context_window,
                compact_budget=self._compact_budget,
                approval=self._approval,
                reasoning_effort=self._reasoning_effort,
                intent_arbitrator=self._intent_arbitrator,
                goal_verifier=self._goal_verifier,
                goal_verifier_descriptor=self._goal_verifier_descriptor,
                goal_verifier_registry=self._goal_verifier_registry,
                goal_verifier_factories=self._goal_verifier_factories,
                engineer_batch_verifier=self._engineer_batch_verifier,
                engineer_batch_verifier_descriptor=(
                    self._engineer_batch_verifier_descriptor),
                engineer_batch_verifier_registry=(
                    self._engineer_batch_verifier_registry),
                session_id=record["id"],
                on_model_change=lambda model_id, sid=session_id:
                    self._persist_model(sid, model_id))
            adapter = getattr(session, "adapter", None)
            if record_model and adapter is not None and adapter.model != record_model:
                adapter.model = record_model
                session._refresh_model_limits()
            self._sessions[session_id] = session
            return session

    def _persist_model(self, session_id: str, model: str) -> None:
        with self._lock:
            record = self._record(session_id)
            if record is None:
                return
            record["model"] = str(model or "").strip()
            self._save_index()

    def _record(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            return next((record for record in self.records
                         if record["id"] == session_id), None)

    def _journal_message_count(self, record: dict[str, Any]) -> tuple[int, int, str]:
        """Total and visible message counts from a closed session's journal.

        Instantiation would open the full session and journal, so the
        sidebar preview reads the SQLite file read-only instead.  A session
        that is not open cannot run, so caching the number is safe.
        """
        path = Path(record["workspace"]) / "journal" / "runtime.db"
        if not path.is_file():
            return 0, 0, "idle"
        try:
            connection = _open_readonly_sqlite(path)
            try:
                status_row = connection.execute(
                    "select status from sessions where id = ?",
                    (record["id"],)).fetchone()
                rows = connection.execute(
                    "select message_json from messages where session_id = ?",
                    (record["id"],)).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            return 0, 0, "idle"
        status = str(status_row[0] or "idle") if status_row else "idle"
        total = len(rows)
        visible = 0
        for (raw,) in rows:
            try:
                message = json.loads(raw)
            except (TypeError, ValueError):
                visible += 1
                continue
            if not isinstance(message, dict) or message.get("role") != "system":
                visible += 1
        return total, visible, status

    @property
    def active(self) -> ChatSession:
        with self._lock:
            session = self._sessions.get(self.active_id)
            if session is None:
                session = self._instantiate(self.active_id)
            assert session is not None
            return session

    def create(self, name: str = "") -> ChatSession:
        with self._lock:
            record = self._new_record(name or self._next_name())
            self.records.append(record)
            self.active_id = record["id"]
            self._save_index()
            session = self._instantiate(record["id"])
            assert session is not None
            return session

    def select(self, session_id: str) -> ChatSession | None:
        with self._lock:
            if self._record(session_id) is None:
                return None
            self.active_id = session_id
            self._save_index()
            return self._instantiate(session_id)

    def rename(self, session_id: str, name: str) -> bool:
        with self._lock:
            record = self._record(session_id)
            if record is None or not name.strip():
                return False
            record["name"] = name.strip()
            self._save_index()
            return True

    def delete(self, session_id: str, expected_name: str = "") -> dict[str, Any]:
        """Remove a session from the index, moving its directory to trash.

        ``expected_name`` comes from the confirmation dialog; a mismatch means
        the browser paired a stale name with this id, so the delete is refused.
        """
        with self._lock:
            record = self._record(session_id)
            if record is None:
                return {"ok": False, "error": "session not found"}
            if expected_name and record.get("name") != expected_name:
                return {"ok": False, "error": "session name changed; refresh and retry"}
            session = self._sessions.get(session_id)
            if session is not None and getattr(session, "busy", False):
                return {"ok": False, "error": "session is running"}
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
                self._sessions.pop(session_id, None)
            workspace = Path(record["workspace"])
            if workspace.exists():
                trash = self.base / "trash"
                trash.mkdir(parents=True, exist_ok=True)
                target = trash / f"{session_id}-{time.strftime('%Y%m%d-%H%M%S')}"
                try:
                    shutil.move(str(workspace), str(target))
                except Exception as exc:
                    return {"ok": False, "error": f"move to trash failed: {exc}"}
            self.records = [item for item in self.records if item["id"] != session_id]
            if self.active_id == session_id:
                if self.records:
                    self.active_id = self.records[0]["id"]
                else:
                    record = self._new_record(self._next_name())
                    self.records = [record]
                    self.active_id = record["id"]
            self._save_index()
            return {"ok": True, "active": self.active_id}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            items = []
            for record in self.records:
                session = self._sessions.get(record["id"])
                if session is not None:
                    count = len(session.messages)
                    visible = sum(
                        1 for message in session.messages
                        if message.get("role") != "system")
                    status = session.status
                    busy = bool(session.busy)
                else:
                    if record["id"] not in self._journal_counts:
                        self._journal_counts[record["id"]] = self._journal_message_count(record)
                    count, visible, status = self._journal_counts[record["id"]]
                    busy = False
                items.append({
                    "id": record["id"], "name": record["name"],
                    "created": record["created"], "workspace": record["workspace"],
                    "model": str(record.get("model") or ""),
                    "journal": str(Path(record["workspace"]) / "journal"),
                    "status": status, "busy": busy, "messages": count,
                    "conversation_messages": visible,
                })
            return {"active": self.active_id, "sessions": items}

    def close_all(self) -> None:
        with self._lock:
            for session in list(self._sessions.values()):
                try:
                    session.close()
                except Exception:
                    pass
            self._sessions.clear()


class SingleSessionManager:
    """Adapter so ``serve(session)`` keeps working for tests and scripts."""

    def __init__(self, session: ChatSession) -> None:
        self._session = session
        self.active_id = getattr(session, "session_id", "default")

    @property
    def active(self) -> ChatSession:
        return self._session

    def snapshot(self) -> dict[str, Any]:
        return {"active": self.active_id,
                "sessions": [{"id": self.active_id, "name": "default",
                              "workspace": str(self._session.workspace),
                              "status": self._session.status,
                              "busy": self._session.busy,
                              "messages": len(self._session.messages),
                              "conversation_messages": sum(
                                  1 for message in self._session.messages
                                  if message.get("role") != "system")}]}

    def create(self, name: str = "") -> ChatSession:
        raise RuntimeError("this server runs a single fixed session")

    def select(self, session_id: str) -> ChatSession | None:
        return self._session if session_id == self.active_id else None

    def rename(self, session_id: str, name: str) -> bool:
        return False

    def delete(self, session_id: str, expected_name: str = "") -> dict[str, Any]:
        return {"ok": False, "error": "this server runs a single fixed session"}

    def close_all(self) -> None:
        self._session.close()


__all__ = ["SessionManager", "SingleSessionManager"]
