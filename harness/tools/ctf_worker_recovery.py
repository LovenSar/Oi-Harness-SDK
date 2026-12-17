"""Recover evidence-linked facts from persisted CTF Worker artifacts."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

MAX_RECOVERED_FACTS = 16
MAX_RECOVERED_TEXT = 360
MAX_RECOVERED_HYPOTHESIS = 500
MAX_RECOVERED_NOTE_FILES = 20
MAX_RECOVERED_NOTE_BYTES = 512 * 1024
MAX_STRUCTURED_FILE = 4 * 1024 * 1024

_NOTE_BRACKET_RE = re.compile(
    r"^\s*(?:[-*]\s*)?\[(?P<label>confirmed|ruled[_ -]?out|"
    r"open(?:[_ -]?question)?|hypothesis|next(?:[_ -]?hypothesis)?)\]"
    r"\s*(?:[:：-]\s*)?(?P<text>.+?)\s*$",
    re.IGNORECASE,
)
_NOTE_LABEL_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?P<label>CONFIRMED|RULED[_ -]?OUT|"
    r"NEXT[_ ]HYPOTHESIS|NEXT|HYPOTHESIS|OPEN[_ ]QUESTION|"
    r"CLAIM(?:\s*\([^)]*\))?)(?:\s*\([^)]*\))?"
    r"\s*[:：]\s*(?P<text>.+?)\s*$",
    re.IGNORECASE,
)


def recover_persisted_facts(
        work_dir: Path,
        *,
        redact: Callable[[Any], str] | None = None,
) -> tuple[list[dict[str, str]], str]:
    """Return bounded, de-duplicated facts plus the strongest next hypothesis."""
    facts: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    next_hypothesis = ""
    fallback_hypothesis = ""
    scrub = redact if callable(redact) else lambda value: str(value)

    def add(kind: str, statement: Any, evidence_ref: str) -> None:
        if len(facts) >= MAX_RECOVERED_FACTS:
            return
        clean = _normalize_space(statement)
        if not clean:
            return
        safe = scrub(clean)[:MAX_RECOVERED_TEXT].strip()
        if not safe or safe == "[redaction failed]":
            return
        key = (kind, safe.casefold())
        if key in seen:
            return
        seen.add(key)
        facts.append({
            "kind": kind,
            "statement": safe,
            "evidence_ref": scrub(evidence_ref),
        })

    board = _json_object(work_dir / "blackboard.json")
    claims = board.get("claims")
    claim_items = claims if isinstance(claims, list) else []
    for index in range(len(claim_items) - 1, -1, -1):
        item = claim_items[index]
        if isinstance(item, Mapping):
            statement = (_text(item.get("text")) or _text(item.get("statement"))
                         or _text(item.get("claim")))
            kind = _claim_kind(item.get("verdict") or item.get("kind"))
        elif isinstance(item, str):
            statement, kind = item, "open_question"
        else:
            continue
        add(kind, statement, f"file:blackboard.json#claims[{index}]")

    failed_paths = board.get("failed_paths")
    failed_items = failed_paths if isinstance(failed_paths, list) else []
    for index in range(len(failed_items) - 1, -1, -1):
        item = failed_items[index]
        if isinstance(item, Mapping):
            value = (_text(item.get("value")) or _text(item.get("command"))
                     or _text(item.get("path")))
            reason = _text(item.get("reason")) or _text(item.get("error"))
            statement = f"{value} -> {reason}" if value and reason else (
                reason or value)
        elif isinstance(item, str):
            statement = item
        else:
            continue
        add("ruled_out", statement,
            f"file:blackboard.json#failed_paths[{index}]")

    note_paths: list[Path] = []
    primary = work_dir / "notes.md"
    if primary.is_file():
        note_paths.append(primary)
    notes_dir = work_dir / "notes"
    if notes_dir.is_dir():
        subnotes = [path for path in notes_dir.glob("*.md") if path.is_file()]
        subnotes.sort(
            key=lambda path: (path.stat().st_mtime_ns, path.name),
            reverse=True,
        )
        note_paths.extend(subnotes[:MAX_RECOVERED_NOTE_FILES])
    note_paths.sort(
        key=lambda path: (path.stat().st_mtime_ns, path.name),
        reverse=True,
    )
    for path in note_paths:
        try:
            if path.stat().st_size > MAX_RECOVERED_NOTE_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            relative = path.relative_to(work_dir).as_posix()
        except OSError:
            continue
        lines = text.splitlines()
        for line_index in range(len(lines) - 1, -1, -1):
            line = lines[line_index]
            line_number = line_index + 1
            parsed = _parse_note_marker(line)
            if parsed is None:
                continue
            label, statement = parsed
            kind, is_next = _classify_note_marker(label)
            safe_statement = scrub(_normalize_space(statement))[
                :MAX_RECOVERED_TEXT].strip()
            if is_next and safe_statement and not next_hypothesis:
                next_hypothesis = safe_statement
            elif (not is_next and safe_statement
                  and kind == "open_question" and not fallback_hypothesis):
                fallback_hypothesis = safe_statement
            add(kind, statement, f"file:{relative}#L{line_number}")

    recovered_hypothesis = scrub(
        next_hypothesis or fallback_hypothesis
    )[:MAX_RECOVERED_HYPOTHESIS].strip()
    return facts, recovered_hypothesis


def _normalize_space(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _read_json(path: Path) -> Any:
    try:
        if not path.is_file() or path.stat().st_size > MAX_STRUCTURED_FILE:
            return None
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _json_object(path: Path) -> dict[str, Any]:
    value = _read_json(path)
    return dict(value) if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    if value is None or isinstance(value, (Mapping, list, tuple, set)):
        return ""
    return str(value).strip()


def _claim_kind(verdict: Any) -> str:
    normalized = re.sub(
        r"[^a-z]+", "_", str(verdict or "").lower()).strip("_")
    if normalized in {"confirmed", "true", "verified"}:
        return "confirmed"
    if normalized in {
        "ruled_out", "ruledout", "refuted", "false", "disproved",
        "dead_end", "excluded",
    }:
        return "ruled_out"
    return "open_question"


def _parse_note_marker(line: str) -> tuple[str, str] | None:
    for pattern in (_NOTE_BRACKET_RE, _NOTE_LABEL_RE):
        match = pattern.match(str(line or ""))
        if match is not None:
            return match.group("label"), match.group("text")
    return None


def _classify_note_marker(label: str) -> tuple[str, bool]:
    normalized = re.sub(
        r"[^a-z]+", "_", str(label or "").lower()).strip("_")
    if normalized.startswith("confirmed"):
        return "confirmed", False
    if normalized.startswith("ruled"):
        return "ruled_out", False
    return "open_question", normalized.startswith(("next", "hypothesis"))
