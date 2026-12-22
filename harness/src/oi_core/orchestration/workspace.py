"""D9：文件级协作空间（命名空间 + 路径安全 + 产物所有权与交接）。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping

_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MANIFEST_FILE = ".shared_workspace.json"


@dataclass(frozen=True)
class SharedArtifact:
    namespace: str
    path: str
    owner: str
    revision: int
    sha256: str
    size: int
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace, "path": self.path, "owner": self.owner,
            "revision": self.revision, "sha256": self.sha256,
            "size": self.size, "updated_at": self.updated_at,
        }


class SharedWorkspaceError(RuntimeError):
    """Invalid namespace/path or ownership operation."""


def _safe_namespace(namespace: str) -> str:
    text = str(namespace or "").strip()
    if not _NAMESPACE_RE.match(text):
        raise SharedWorkspaceError("invalid namespace name")
    return text


def _safe_relative(path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw or raw.startswith("/") or ":" in raw:
        raise SharedWorkspaceError("artifact path must be relative")
    pure = PurePosixPath(raw)
    parts = pure.parts
    if not parts or any(part in {"", ".", ".."} or not _SEGMENT_RE.match(part)
                       for part in parts):
        raise SharedWorkspaceError("artifact path contains unsafe segments")
    return pure.as_posix()


class SharedWorkspace:
    """Cross-agent artifact tree: per-namespace paths with owner handoff manifest."""

    def __init__(self, root: str | Path, *,
                 clock: Callable[[], float] = time.time) -> None:
        self.root = Path(root)
        self._lock = threading.RLock()
        self._clock = clock

    def _manifest_path(self) -> Path:
        return self.root / MANIFEST_FILE

    def _load_manifest(self) -> dict[str, dict[str, dict[str, Any]]]:
        path = self._manifest_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, Mapping):
            return {}
        namespaces = raw.get("namespaces")
        if not isinstance(namespaces, Mapping):
            return {}
        result: dict[str, dict[str, dict[str, Any]]] = {}
        for namespace, entries in namespaces.items():
            if not isinstance(namespace, str) or not isinstance(entries, Mapping):
                continue
            clean: dict[str, dict[str, Any]] = {}
            for rel, meta in entries.items():
                if isinstance(rel, str) and isinstance(meta, Mapping):
                    clean[rel] = dict(meta)
            result[namespace] = clean
        return result

    def _save_manifest(self, manifest: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._manifest_path()
        text = json.dumps(dict(manifest), ensure_ascii=False, indent=1,
                          allow_nan=False)
        fd, temp_name = tempfile.mkstemp(prefix=".manifest-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def _artifact_path(self, namespace: str, rel: str) -> Path:
        base = (self.root / "namespaces" / namespace).resolve()
        target = (base / rel).resolve()
        if base != target and base not in target.parents:
            raise SharedWorkspaceError("artifact path escapes namespace root")
        return target

    def publish(self, namespace: str, path: str, content: str, *,
                author: str) -> SharedArtifact:
        ns = _safe_namespace(namespace)
        rel = _safe_relative(path)
        actor = str(author or "").strip()
        if not actor:
            raise SharedWorkspaceError("author must be non-empty")
        data = str(content if content is not None else "").encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        now = float(self._clock())
        with self._lock:
            manifest = self._load_manifest()
            entries = manifest.setdefault(ns, {})
            previous = entries.get(rel) or {}
            revision = int(previous.get("revision") or 0) + 1
            if previous and previous.get("owner") and previous["owner"] != actor:
                raise SharedWorkspaceError(
                    f"artifact owned by {previous['owner']}; handoff required")
            target = self._artifact_path(ns, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".artifact-", dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, target)
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
            history = list(previous.get("history") or [])
            history.append({"action": "publish", "actor": actor,
                            "revision": revision, "sha256": digest, "at": now})
            entries[rel] = {
                "owner": actor, "revision": revision, "sha256": digest,
                "size": len(data), "updated_at": now, "history": history[-20:],
            }
            manifest[ns] = entries
            self._save_manifest({"version": 1, "namespaces": manifest})
            return SharedArtifact(ns, rel, actor, revision, digest, len(data), now)

    def read(self, namespace: str, path: str) -> str:
        ns = _safe_namespace(namespace)
        rel = _safe_relative(path)
        with self._lock:
            target = self._artifact_path(ns, rel)
            if not target.is_file():
                return ""
            try:
                return target.read_text(encoding="utf-8")
            except OSError:
                return ""

    def handoff(self, namespace: str, path: str, *, actor: str,
                to_agent: str, from_agent: str | None = None) -> SharedArtifact:
        ns = _safe_namespace(namespace)
        rel = _safe_relative(path)
        new_owner = str(to_agent or "").strip()
        changer = str(actor or "").strip()
        if not new_owner or not changer:
            raise SharedWorkspaceError("handoff requires actor and to_agent")
        now = float(self._clock())
        with self._lock:
            manifest = self._load_manifest()
            entry = (manifest.get(ns) or {}).get(rel)
            if entry is None:
                raise SharedWorkspaceError("artifact does not exist")
            owner = str(entry.get("owner") or "")
            expected = str(from_agent) if from_agent is not None else owner
            if owner != expected:
                raise SharedWorkspaceError(
                    f"artifact owned by {owner}, expected {expected}")
            entry = dict(entry)
            entry["owner"] = new_owner
            history = list(entry.get("history") or [])
            history.append({"action": "handoff", "actor": changer,
                            "to": new_owner, "at": now,
                            "revision": entry.get("revision", 1)})
            entry["history"] = history[-20:]
            manifest[ns][rel] = entry
            self._save_manifest({"version": 1, "namespaces": manifest})
            return SharedArtifact(
                ns, rel, new_owner, int(entry.get("revision") or 1),
                str(entry.get("sha256") or ""), int(entry.get("size") or 0),
                float(entry.get("updated_at") or 0.0))

    def list_artifacts(self, namespace: str | None = None) -> tuple[SharedArtifact, ...]:
        if namespace is not None:
            namespace = _safe_namespace(namespace)
        with self._lock:
            manifest = self._load_manifest()
        rows: list[SharedArtifact] = []
        for ns in sorted(manifest):
            if namespace is not None and ns != namespace:
                continue
            for rel in sorted(manifest[ns]):
                meta = manifest[ns][rel]
                rows.append(SharedArtifact(
                    ns, rel, str(meta.get("owner") or ""),
                    int(meta.get("revision") or 0),
                    str(meta.get("sha256") or ""),
                    int(meta.get("size") or 0),
                    float(meta.get("updated_at") or 0.0)))
        return tuple(rows)


__all__ = [
    "MANIFEST_FILE", "SharedArtifact", "SharedWorkspace",
    "SharedWorkspaceError",
]