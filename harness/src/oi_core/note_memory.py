"""Persistent notes and weighted evidence for the active task.

The model still owns ``notes.md``. This module gives the runtime a bounded,
read-only view of that file (plus per-task notes) and keeps the original
prompt there so a later supplement can be added without rewriting the whole
task. It also provides a deterministic line score for context compaction.

The score is deliberately external to the conversation: a tool ledger records
the target, credential, and error signals that matter, and the compactor uses
those signals instead of keeping only the newest lines.

A domain may add its own high-value tokens — a CTF flag, a build id.  The
kernel scores URLs, addresses, secrets, and errors on its own and asks the
domain only for the values it recognises.
"""
from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol

NOTES_FILE = "notes.md"
NOTES_DIR = "notes"
LEDGER_FILE = "ledger.md"
ORIGINAL_MARK = "[ORIGINAL PROMPT]"
SUPPLEMENT_MARK = "[PROMPT SUPPLEMENT]"
MAX_NOTE_SUMMARY_CHARS = 3000
MAX_LEDGER_BYTES = 2_000_000
INDEX_FILE = "MEMORY.md"
INDEX_MAX_LINES = 200
INDEX_MAX_BYTES = 25 * 1024
HOOK_MAX_CHARS = 150
_INDEX_LINE_RE = re.compile(
    r"^- \[(?P<title>[^\]]+)\]\((?P<name>[^)]+)\) -- (?P<hook>.*)$")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
_SECRET_RE = re.compile(
    r"\b(?:password|passwd|pwd|token|secret|api[_-]?key|cookie|session)\b",
    re.IGNORECASE)
_ERROR_RE = re.compile(
    r"\b(?:error|exception|denied|forbidden|unauthorized|timeout|failed|"
    r"invalid|not found|404|500|502|503)\b", re.IGNORECASE)
_COMPLETED_RE = re.compile(
    r"\b(?:confirmed|complete(?:d)?|solved|success|working|valid)\b",
    re.IGNORECASE)
NOTE_TYPES = frozenset({"user", "feedback", "project", "reference"})
_TYPE_RE = re.compile(
    r"^(?:\[(user|feedback|project|reference)\]|(user|feedback|project|reference)\s*:)\s*",
    re.IGNORECASE)
_PATH_TOKEN_RE = re.compile(
    r"^(?:[A-Za-z]:[\\/])?(?:(?:\.{1,2}|\w[\w.-]*)[\\/])+[\w.-]*$"
    r"|^(?:[\\/][\w.-]+)+$")
_COMMAND_LOG_RE = re.compile(
    r"^\d{2}:\d{2}:\d{2}\s+\|"
    r"|^(?:\$ |# )"
    r"|\bcmd="
    r"|^(?:curl|wget|bash|sh|python|cat|ls|id|nc)\b",
    re.IGNORECASE)
_VERSION_ONLY_RE = re.compile(r"^(?:version\s+)?v?\d+\.\d+(?:\.\d+)?$", re.IGNORECASE)
_RELATIVE_DAY_RE = re.compile(r"\b(\d+)\s+days?\s+ago\b", re.IGNORECASE)
_YESTERDAY_RE = re.compile(r"\byesterday\b", re.IGNORECASE)
_TODAY_RE = re.compile(r"\btoday\b", re.IGNORECASE)


def classify_note(line: str) -> str | None:
    """Return a closed note type, or None when the line has no type tag."""
    text = str(line or "").strip()
    if not text or text.startswith("#"):
        return None
    match = _TYPE_RE.match(text)
    if match is None:
        return None
    found = match.group(1) or match.group(2)
    return found.lower() if found else None


def is_derivable(line: str) -> bool:
    """True when the line can be rebuilt from the live workspace or a tool log."""
    text = " ".join(str(line or "").split())
    if not text:
        return False
    if _COMMAND_LOG_RE.search(text) or _VERSION_ONLY_RE.match(text):
        return True
    tokens = text.split()
    return bool(tokens) and all(_PATH_TOKEN_RE.match(token) for token in tokens)


def normalize_note_dates(line: str, *, today: date) -> str:
    """Rewrite relative dates as ``YYYY-MM-DD`` using the injected calendar day."""
    text = _RELATIVE_DAY_RE.sub(
        lambda match: (today - timedelta(days=int(match.group(1)))).isoformat(),
        str(line or ""))
    text = _YESTERDAY_RE.sub((today - timedelta(days=1)).isoformat(), text)
    return _TODAY_RE.sub(today.isoformat(), text)


def safe_name(value: str) -> str:
    text = "".join(character if character.isalnum() or character in "-_."
                   else "_" for character in str(value or "task"))
    return text.strip("._") or "task"


def note_files(workspace: str | Path) -> list[Path]:
    if not str(workspace or "").strip():
        return []
    root = Path(workspace)
    files = []
    if (root / NOTES_FILE).is_file():
        files.append(root / NOTES_FILE)
    directory = root / NOTES_DIR
    if directory.is_dir():
        files.extend(path for path in sorted(directory.glob("*.md"))
                     if not path.name.endswith(".prompt.md")
                     and path.name != INDEX_FILE)
    return files


def _index_path(workspace: str | Path) -> Path:
    return Path(workspace) / NOTES_DIR / INDEX_FILE


def _render_index(entries: list[str], warnings: list[str]) -> str:
    rows = list(entries) + list(warnings)
    if not rows:
        return ""
    return "\n".join(rows) + "\n"


def load_memory_index(workspace: str | Path) -> dict[str, str] | None:
    """Return hook text by note file name. None means missing or corrupt."""
    path = _index_path(workspace)
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    hooks: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("truncated:"):
            continue
        match = _INDEX_LINE_RE.match(line)
        if match is None:
            return None
        name = match.group("name")
        if name != Path(name).name or ".." in name:
            return None
        target = path.parent / name
        if not target.is_file():
            continue
        hooks[name] = match.group("hook")[:HOOK_MAX_CHARS]
    return hooks


def rebuild_memory_index(workspace: str | Path) -> Path:
    """Rewrite MEMORY.md from note files. Hooks are capped and the file is dual-capped."""
    directory = Path(workspace) / NOTES_DIR
    directory.mkdir(parents=True, exist_ok=True)
    entries: list[str] = []
    for note in note_files(workspace):
        if note.parent != directory or not note.is_file():
            continue
        title = note.stem
        hook = ""
        for raw in _read(note).splitlines():
            line = raw.strip()
            if line.startswith("# "):
                title = line[2:].strip()[:80] or title
                continue
            if not line or line.startswith("#") or is_derivable(line):
                continue
            hook = line
            break
        entries.append(f"- [{title}]({note.name}) -- {hook[:HOOK_MAX_CHARS]}")
    warnings: list[str] = []
    if len(entries) > INDEX_MAX_LINES:
        entries = entries[:INDEX_MAX_LINES]
        warnings.append("truncated: line limit")
    if len(_render_index(entries, warnings).encode("utf-8")) > INDEX_MAX_BYTES:
        warnings.append("truncated: byte limit")
        while entries and len(_render_index(entries, warnings).encode("utf-8")) > INDEX_MAX_BYTES:
            entries.pop()
    target = directory / INDEX_FILE
    target.write_text(_render_index(entries, warnings), encoding="utf-8")
    return target


def _read(path: Path, limit: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[:limit]
    except OSError:
        return ""


def ensure_original_prompt(workspace: str | Path, prompt: str,
                           task_id: str = "") -> Path:
    """Save the first prompt and append only genuinely new supplements.

    Completed notes are never rewritten. A changed prompt is appended as a
    supplement, so the model sees the original task and later additions in one
    durable place.
    """
    if not str(workspace or "").strip():
        return Path(NOTES_FILE)
    root = Path(workspace)
    target = root / NOTES_FILE
    text = str(prompt or "").strip()
    if not text:
        return target
    digest = _digest(text)
    stem = safe_name(task_id or "task")
    backup = root / NOTES_DIR / f"{stem}.prompt.md"
    task_note = root / NOTES_DIR / f"{stem}.md"
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        if not backup.exists():
            backup.write_text(
                f"{ORIGINAL_MARK} {task_id or 'task'} {digest}\n{text[:6000]}\n",
                encoding="utf-8")
        if not task_note.exists():
            task_note.write_text(
                f"# {task_id or 'task'} notes\n\n"
                f"{ORIGINAL_MARK} {task_id or 'task'} {digest}\n"
                f"{text[:6000]}\n\n## Confirmed\n\n## Ruled out\n\n## Next\n",
                encoding="utf-8")
    except OSError:
        pass
    existing = _read(target)
    if not existing:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f"# Persisted notes\n\n{ORIGINAL_MARK} {task_id or 'task'} {digest}\n"
            f"{text[:6000]}\n\n## Confirmed\n\n## Ruled out\n\n## Next\n",
            encoding="utf-8")
        return target
    if ORIGINAL_MARK not in existing:
        with target.open("a", encoding="utf-8") as stream:
            stream.write(
                f"\n\n{ORIGINAL_MARK} {task_id or 'task'} {digest}\n"
                f"{text[:6000]}\n")
    elif digest not in existing:
        with target.open("a", encoding="utf-8") as stream:
            stream.write(
                f"\n\n{SUPPLEMENT_MARK} {task_id or 'task'} {digest}\n"
                f"{text[:6000]}\n")
    return target


def _digest(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


def read_note_summary(workspace: str | Path,
                      max_chars: int = MAX_NOTE_SUMMARY_CHARS,
                      today: date | None = None) -> str:
    """Return a bounded, weighted view of all persisted notes.

    The original prompt block is represented by its marker and first useful
    line, not copied in full on every request. New confirmed/ruled-out/next
    lines are retained before old prose.
    """
    max_chars = max(256, int(max_chars))
    calendar = today or date.today()
    lines: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path in note_files(workspace):
        for raw in _read(path).splitlines():
            line = normalize_note_dates(raw.strip(), today=calendar)
            if not line or line in seen or is_derivable(line):
                continue
            if line.startswith("#"):
                continue
            if line.startswith(ORIGINAL_MARK):
                line = line[:180]
            if line.startswith(SUPPLEMENT_MARK):
                line = line[:180]
            seen.add(line)
            lines.append((line, path.name))
    if not lines:
        return ""
    grouped: dict[str, list[tuple[str, str]]] = {
        name: [] for name in ("user", "feedback", "project", "reference")}
    for line, name in lines:
        kind = classify_note(line) or "project"
        if kind not in grouped:
            kind = "project"
        grouped[kind].append((line, name))
    lines = [item for kind in ("user", "feedback", "project", "reference")
             for item in grouped[kind]]
    hooks = load_memory_index(workspace)
    ranked = sorted(
        enumerate(lines),
        key=lambda item: (
            -(line_weight(item[1][0]) + (
                line_weight(hooks.get(item[1][1], "")) if hooks else 0)),
            -item[0]))
    selected: list[str] = []
    used = 0
    order = [item[0] for item in lines]
    for _, (line, _name) in ranked:
        cost = len(line) + 1
        if used + cost > max_chars:
            continue
        selected.append(line)
        used += cost
        if used >= max_chars - 32:
            break
    selected.sort(key=order.index)
    omitted = len(lines) - len(selected)
    if omitted > 0:
        selected.insert(0, f"- [... {omitted} lower-weight note line(s) omitted]")
    return "\n".join(selected)[:max_chars]


def append_tool_line(workspace: str | Path, *, tool: str, command: str = "",
                     output: str = "", status: str = "completed",
                     values: Iterable[str] = (),
                     extract_values: Callable[[str], Iterable[str]] | None = None,
                     ) -> Path:
    """Append the compact per-tool ledger line described by the prompt."""
    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    path = root / LEDGER_FILE
    found = [str(value) for value in values if str(value or "").strip()]
    if not found and extract_values is not None:
        found = [str(value) for value in extract_values(str(output or ""))
                 if str(value or "").strip()][:8]
    safe_output = " ".join(str(output or "").split())[:220]
    safe_command = " ".join(str(command or "").split())[:220]
    line = (f"{time.strftime('%H:%M:%S')} | {tool} | {status} | "
            f"values={','.join(found[:8]) or '-'} | "
            f"cmd={safe_command or '-'} | out={safe_output or '-'}\n")
    try:
        with path.open("a", encoding="utf-8") as stream:
            if path.stat().st_size == 0:
                stream.write("# Tool ledger (one line per tool; never compacted)\n")
            stream.write(line)
    except OSError:
        pass
    return path


def ledger_weights(workspace: str | Path, *, limit: int = 400,
                   extract_values: Callable[[str], Iterable[str]] | None = None,
                   ) -> dict[str, int]:
    """Build external token weights from targets, secrets, and errors.

    ``extract_values`` is the domain's own high-value token extractor.  Each
    value it returns is weighted at 20, above the URLs and addresses the
    kernel recognises on its own.
    """
    if not str(workspace or "").strip():
        return {}
    root = Path(workspace)
    path = root / LEDGER_FILE
    try:
        if not path.is_file() or path.stat().st_size > MAX_LEDGER_BYTES:
            return {}
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return {}
    weights: dict[str, int] = {}
    for line in lines:
        text = line[:2000]
        if extract_values is not None:
            for value in extract_values(text):
                weights[value] = max(weights.get(value, 0), 20)
        for url in _URL_RE.findall(text):
            weights[url] = max(weights.get(url, 0), 8)
        for ip in _IP_RE.findall(text):
            weights[ip] = max(weights.get(ip, 0), 8)
        if _SECRET_RE.search(text):
            for token in _SECRET_RE.findall(text):
                weights[token.lower()] = max(weights.get(token.lower(), 0), 6)
        if _ERROR_RE.search(text):
            weights["error"] = max(weights.get("error", 0), 4)
        if _COMPLETED_RE.search(text):
            weights["confirmed"] = max(weights.get("confirmed", 0), 3)
    return weights


def line_weight(text: str, weights: Mapping[str, int] | None = None,
                extract_values: Callable[[str], Iterable[str]] | None = None) -> int:
    """Score one historical line for compression, independent of position."""
    value = str(text or "")
    score = 0
    if extract_values is not None:
        for _ in extract_values(value):
            score += 20
    score += min(3, len(_URL_RE.findall(value))) * 8
    score += min(3, len(_IP_RE.findall(value))) * 6
    if _SECRET_RE.search(value):
        score += 6
    if _ERROR_RE.search(value):
        score += 4
    if _COMPLETED_RE.search(value):
        score += 3
    if weights:
        for token, weight in weights.items():
            if token and token in value:
                score += max(0, int(weight))
    return score


__all__ = [
    "LEDGER_FILE", "NOTES_DIR", "NOTES_FILE", "ORIGINAL_MARK",
    "SUPPLEMENT_MARK", "append_tool_line", "ensure_original_prompt",
    "ledger_weights", "line_weight", "note_files",
    "read_note_summary", "safe_name",
]
