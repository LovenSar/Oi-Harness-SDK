"""Keep long observations on disk so the message window stays bounded."""
from __future__ import annotations

import re
import os
import tempfile
from uuid import uuid4
from pathlib import Path

from ..tools.shell_status import split_status_marker


def spill_output(text: str, root: Path, tool: str, turn: int, limit: int = 5000,
                 artifact_id: str = "") -> tuple[str, Path | None]:
    text = str(text or "")
    if len(text) <= limit:
        return text, None
    safe_tool = re.sub(r"[^A-Za-z0-9_.-]+", "_", tool or "tool")[:40]
    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", artifact_id)[:48]
    if not safe_id:
        safe_id = uuid4().hex[:12]
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{turn:03d}-{safe_tool}-{safe_id}.txt"
    fd, temporary = tempfile.mkstemp(prefix=".spill-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    preview = text[:limit].rstrip()
    _, status_marker = split_status_marker(text)
    if status_marker and not preview.endswith(status_marker):
        preview = f"{preview}\n{status_marker}".strip()
    # Put the path first: a preview that stops mid-line hides the fact that a
    # complete copy exists, and the solver re-fetches the same URL instead.
    header = (f"[full output: {path} | {len(text)} chars"
              " — use read_file on this path for the rest]")
    return f"{header}\n{preview}", path
