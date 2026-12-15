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
    """Write oversized text to an artifact and return a bounded preview.

    The body budget is ``limit`` minus the path header (and any status marker),
    so a spilled observation still honours the caller's output bound instead of
    appending a full ``limit`` slice on top of a ~150-character header. If the
    header alone does not fit, the header is returned and the caller must clamp
    it; otherwise the complete copy would become unreachable.
    """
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
    # Put the path first: a preview that stops mid-line hides the fact that a
    # complete copy exists, and the solver re-fetches the same URL instead.
    header = (f"[full output: {path} | {len(text)} chars"
              " — use read_file on this path for the rest]")
    _, status_marker = split_status_marker(text)
    body_budget = max(0, limit - len(header) - 1)
    preview = text[:body_budget].rstrip()
    if status_marker and not preview.endswith(status_marker):
        suffix = f"\n{status_marker}"
        if len(suffix) < body_budget:
            preview = f"{preview[:body_budget - len(suffix)].rstrip()}{suffix}"
        else:
            preview = suffix.strip()
    return f"{header}\n{preview}", path
