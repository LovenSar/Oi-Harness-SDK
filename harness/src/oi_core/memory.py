"""分层记忆：用户 / 项目 / 会话三层统一入口，带保存原则、过期与双封顶索引。

职责：为内核提供不依赖领域的持久记忆面板。
- 作用域固定三层，读取按 user -> project -> session 覆盖，同 key 后者胜。
- 保存前过保存原则（空内容、可由工作区重算的派生行、显式凭据一律拒收）。
- 每条可带 TTL；读取、清理与渲染均以注入的时钟为准，便于测试与恢复。
- 索引渲染同时受行数和字节数双封顶，超出时留下截断标记。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .note_memory import NOTE_TYPES, is_derivable, safe_name

MEMORY_SCOPES = ("user", "project", "session")
INDEX_MAX_LINES = 200
INDEX_MAX_BYTES = 25 * 1024
DEFAULT_PROMPT_CHARS = 4000
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$")
_SECRET_RE = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{12,}|Bearer\s+[A-Za-z0-9._-]{8,}|"
    r"(?:password|passwd|api[_-]?key|secret|token)\s*[:=]\s*\S{4,})",
    re.IGNORECASE)


class MemoryRejected(ValueError):
    """A memory write violated scope, key, or save-principle rules."""


@dataclass(frozen=True)
class MemoryEntry:
    scope: str
    key: str
    content: str
    kind: str = "project"
    tags: tuple[str, ...] = ()
    created_at: float = 0.0
    expires_at: float | None = None
    source: str = ""

    def __post_init__(self) -> None:
        if self.scope not in MEMORY_SCOPES:
            raise ValueError("scope must be user, project, or session")
        if not isinstance(self.key, str) or not _KEY_RE.match(self.key):
            raise ValueError("memory key must be a short identifier")
        if not isinstance(self.content, str) or not self.content.strip():
            raise ValueError("memory content must be non-empty")
        normalized_kind = str(self.kind or "project").lower()
        if normalized_kind not in NOTE_TYPES:
            raise ValueError("memory kind must be user, feedback, project, or reference")
        if not isinstance(self.tags, tuple) or any(
                not isinstance(tag, str) or not tag.strip() for tag in self.tags):
            raise ValueError("tags must be a tuple of non-empty strings")
        if self.expires_at is not None:
            if type(self.expires_at) not in (int, float) or self.expires_at < 0:
                raise ValueError("expires_at must be a non-negative timestamp or None")
        object.__setattr__(self, "kind", normalized_kind)

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and self.expires_at <= float(now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope, "key": self.key, "content": self.content,
            "kind": self.kind, "tags": list(self.tags),
            "created_at": self.created_at, "expires_at": self.expires_at,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "MemoryEntry":
        if not isinstance(value, Mapping):
            raise ValueError("memory entry must be an object")
        tags = value.get("tags") or ()
        if not isinstance(tags, (list, tuple)):
            raise ValueError("tags must be a list")
        expires = value.get("expires_at")
        created = value.get("created_at", 0.0)
        if type(created) not in (int, float):
            raise ValueError("created_at must be a number")
        return cls(
            scope=str(value.get("scope") or ""),
            key=str(value.get("key") or ""),
            content=str(value.get("content") or ""),
            kind=str(value.get("kind") or "project"),
            tags=tuple(str(tag) for tag in tags),
            created_at=float(created),
            expires_at=float(expires) if expires is not None else None,
            source=str(value.get("source") or ""),
        )


def check_save_principle(content: str, *, kind: str = "project") -> str | None:
    """Return a rejection reason, or None when the line may be saved."""
    text = " ".join(str(content or "").split())
    if not text:
        return "empty"
    if len(text) > 2000:
        return "too_long"
    if _SECRET_RE.search(text):
        return "credential_like"
    if is_derivable(text):
        return "derivable"
    if kind not in NOTE_TYPES:
        return "unknown_kind"
    return None


def render_memory_index(entries: Iterable[MemoryEntry], *,
                        max_lines: int = INDEX_MAX_LINES,
                        max_bytes: int = INDEX_MAX_BYTES) -> str:
    """Render a deterministic index capped by BOTH line count and UTF-8 bytes."""
    if type(max_lines) is not int or max_lines < 1:
        raise ValueError("max_lines must be a positive integer")
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    rows = [f"- [{entry.kind}] {entry.scope}:{entry.key} -- "
            f"{' '.join(entry.content.split())[:120]}"
            for entry in sorted(entries, key=lambda e: (e.scope, e.key))]
    warnings: list[str] = []
    if len(rows) > max_lines:
        rows = rows[:max_lines]
        warnings.append("truncated: line limit")
    def assemble() -> str:
        return "\n".join(rows + warnings) + ("\n" if rows or warnings else "")
    if len(assemble().encode("utf-8")) > max_bytes:
        warnings.append("truncated: byte limit")
        while rows and len(assemble().encode("utf-8")) > max_bytes:
            rows.pop()
    rendered = assemble()
    data = rendered.encode("utf-8")
    if len(data) > max_bytes:
        # Even the warning lines may exceed a tiny caller-supplied cap.
        cut = max_bytes
        while cut > 0:
            try:
                return data[:cut].decode("utf-8")
            except UnicodeDecodeError:
                cut -= 1
        return ""
    return rendered


class MemoryStore:
    """File-backed layered memory panel for one workspace/root and session."""

    def __init__(self, root: str | Path, *, session_id: str = "default",
                 clock: Callable[[], float] = time.time,
                 max_entries_per_scope: int = 200,
                 max_prompt_chars: int = DEFAULT_PROMPT_CHARS) -> None:
        if not str(root or "").strip():
            raise ValueError("memory root must be non-empty")
        if type(max_entries_per_scope) is not int or max_entries_per_scope < 1:
            raise ValueError("max_entries_per_scope must be positive")
        if type(max_prompt_chars) is not int or max_prompt_chars < 64:
            raise ValueError("max_prompt_chars must be at least 64")
        self.root = Path(root)
        self.session_id = safe_name(session_id or "default")
        self._clock = clock
        self.max_entries_per_scope = max_entries_per_scope
        self.max_prompt_chars = max_prompt_chars
        self._lock = threading.RLock()

    def _path(self, scope: str) -> Path:
        if scope == "session":
            return self.root / "sessions" / f"{self.session_id}.json"
        if scope == "user":
            return self.root / "user.json"
        return self.root / "project.json"

    def _load(self, scope: str) -> dict[str, MemoryEntry]:
        path = self._path(scope)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        rows = raw.get("entries") if isinstance(raw, Mapping) else None
        if not isinstance(rows, list):
            return {}
        result: dict[str, MemoryEntry] = {}
        for row in rows:
            try:
                entry = MemoryEntry.from_dict(row)
            except ValueError:
                continue
            if entry.scope == scope:
                result[entry.key] = entry
        return result

    def _save(self, scope: str, entries: Mapping[str, MemoryEntry]) -> None:
        path = self._path(scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "scope": scope,
                   "entries": [entries[key].to_dict() for key in sorted(entries)]}
        text = json.dumps(payload, ensure_ascii=False, indent=1, allow_nan=False)
        fd, temp_name = tempfile.mkstemp(prefix=f".{scope}-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def now(self) -> float:
        return float(self._clock())

    def remember(self, scope: str, key: str, content: str, *,
                 kind: str = "project", tags: Iterable[str] = (),
                 ttl_seconds: float | None = None,
                 source: str = "") -> MemoryEntry:
        if scope not in MEMORY_SCOPES:
            raise MemoryRejected("unsupported scope")
        normalized_kind = str(kind or "project").lower()
        reason = check_save_principle(content, kind=normalized_kind)
        if reason is not None:
            raise MemoryRejected(reason)
        if ttl_seconds is not None:
            if type(ttl_seconds) not in (int, float) or ttl_seconds <= 0:
                raise MemoryRejected("ttl_seconds must be positive")
        clean_tags = tuple(dict.fromkeys(
            str(tag).strip()[:40] for tag in tags if str(tag).strip()))
        with self._lock:
            current = self.now()
            entries = self._load(scope)
            expires = None if ttl_seconds is None else current + float(ttl_seconds)
            old = entries.get(key)
            created = old.created_at if old is not None else current
            entry = MemoryEntry(scope, key, " ".join(str(content).split()),
                                normalized_kind, clean_tags, created, expires,
                                str(source or ""))
            entries[key] = entry
            entries = {k: v for k, v in entries.items() if not v.is_expired(current)}
            if len(entries) > self.max_entries_per_scope:
                keep = sorted(entries.values(),
                              key=lambda item: (-item.created_at, item.key))[
                    : self.max_entries_per_scope]
                entries = {item.key: item for item in keep}
            self._save(scope, entries)
            return entry

    def forget(self, scope: str, key: str) -> bool:
        if scope not in MEMORY_SCOPES:
            raise ValueError("unsupported scope")
        with self._lock:
            entries = self._load(scope)
            if key not in entries:
                return False
            del entries[key]
            self._save(scope, entries)
            return True

    def prune_expired(self) -> int:
        removed = 0
        with self._lock:
            current = self.now()
            for scope in MEMORY_SCOPES:
                entries = self._load(scope)
                alive = {k: v for k, v in entries.items() if not v.is_expired(current)}
                if len(alive) != len(entries):
                    removed += len(entries) - len(alive)
                    self._save(scope, alive)
        return removed

    def entries(self, scope: str | None = None, *, include_expired: bool = False
                ) -> tuple[MemoryEntry, ...]:
        if scope is not None and scope not in MEMORY_SCOPES:
            raise ValueError("unsupported scope")
        current = self.now()
        scopes = MEMORY_SCOPES if scope is None else (scope,)
        rows: list[MemoryEntry] = []
        with self._lock:
            for name in scopes:
                for entry in self._load(name).values():
                    if include_expired or not entry.is_expired(current):
                        rows.append(entry)
        return tuple(sorted(rows, key=lambda e: (e.scope, e.key)))

    def recall(self, *, now: float | None = None) -> dict[str, MemoryEntry]:
        """Merged view: user then project then session; later scope overrides key."""
        current = self.now() if now is None else float(now)
        merged: dict[str, MemoryEntry] = {}
        with self._lock:
            for scope in MEMORY_SCOPES:
                for key, entry in self._load(scope).items():
                    if not entry.is_expired(current):
                        merged[key] = entry
        return merged

    def render_prompt(self, *, max_chars: int | None = None,
                      now: float | None = None) -> str:
        limit = self.max_prompt_chars if max_chars is None else int(max_chars)
        if limit < 64:
            raise ValueError("max_chars must be at least 64")
        merged = self.recall(now=now)
        if not merged:
            return ""
        blocks: list[str] = []
        for scope in MEMORY_SCOPES:
            rows = [entry for entry in merged.values() if entry.scope == scope]
            if not rows:
                continue
            lines = [f"[{scope.upper()} MEMORY]"]
            for entry in sorted(rows, key=lambda e: e.key):
                lines.append(f"- [{entry.kind}] {entry.key}: {entry.content}")
            blocks.append("\n".join(lines))
        text = "\n\n".join(blocks)
        if len(text) <= limit:
            return text
        marker = "\n- [... memory truncated to fit budget]"
        keep = max(0, limit - len(marker))
        return text[:keep] + marker

    def render_index(self, *, max_lines: int = INDEX_MAX_LINES,
                     max_bytes: int = INDEX_MAX_BYTES) -> str:
        return render_memory_index(self.entries(), max_lines=max_lines,
                                   max_bytes=max_bytes)


__all__ = [
    "DEFAULT_PROMPT_CHARS", "INDEX_MAX_BYTES", "INDEX_MAX_LINES",
    "MEMORY_SCOPES", "MemoryEntry", "MemoryRejected", "MemoryStore",
    "check_save_principle", "render_memory_index",
]