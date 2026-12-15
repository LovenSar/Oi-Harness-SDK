"""Session-scoped scratchpad. Instructions stay in the mailbox.

Documents are JSON objects written with ``atomic_json``. A single append that
exceeds the cap is spilled through ``resources.spill`` and the stored text
keeps the bounded preview.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from ..storage.atomic import atomic_json

from ..resources.spill import spill_output

MAX_CHARS = 64 * 1024


def _session_name(session_id: str) -> str:
    text = "".join(
        char if char.isalnum() or char in "-_." else "_"
        for char in str(session_id or "session"))
    return text.strip("._") or "session"


def _segment(name: str) -> str:
    text = str(name or "")
    path = Path(text)
    if (not text or text in {".", ".."} or path.name != text
            or path.is_absolute() or "/" in text or "\\" in text):
        raise ValueError("scratchpad name must be a single path segment")
    return text


class Scratchpad:
    """Persistent read/append/list space for one session workspace."""

    def __init__(self, workspace: str | Path, session_id: str) -> None:
        self.root = Path(workspace) / "scratchpad" / _session_name(session_id)
        self._lock = threading.Lock()

    def _file(self, name: str) -> Path:
        return self.root / _segment(name)

    def _ensure_dir(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                self.root.chmod(0o700)
            except OSError:
                pass

    def read(self, name: str) -> str:
        path = self._file(name)
        if not path.is_file():
            return ""
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        if not isinstance(payload, dict):
            return ""
        return str(payload.get("text") or "")[:MAX_CHARS]

    def append(self, name: str, text: str) -> None:
        path = self._file(name)
        chunk = str(text or "")
        if len(chunk) > MAX_CHARS:
            preview, _spilled = spill_output(
                chunk, self.root / "spill", "scratch", 0, limit=MAX_CHARS)
            chunk = preview[:MAX_CHARS]
        with self._lock:
            self._ensure_dir()
            combined = (self.read(name) if path.is_file() else "") + chunk
            if len(combined) > MAX_CHARS:
                combined = combined[:MAX_CHARS]
            atomic_json(path, {"text": combined})

    def list(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(path.name for path in self.root.iterdir() if path.is_file())
