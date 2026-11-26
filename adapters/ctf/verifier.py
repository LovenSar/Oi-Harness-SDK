"""CTF answer shapes: flag recognition and the value that must survive compaction.

The kernel treats a flag like any other domain value: something the domain
knows how to find and how to render.  This module holds the CTF-specific
patterns and the policy that keeps a found flag alive across compaction.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

FLAG_SHAPE = re.compile(
    r"(?:FLAG|flag|CTF|ctf|HTB|htb)\{([^}]{1,200})\}")
FLAG_PREFIX_RE = re.compile(r"(?:FLAG|flag|CTF|ctf|HTB|htb)\{")
FLAG_BODY_SHAPE = re.compile(r"^[^\s{}\"']{4,200}$")
PLACEHOLDER_VALUES = {
    "flag", "test", "example", "placeholder", "dummy", "redacted",
    "todo", "none", "null", "xxx", "...",
}

FLAG_CANDIDATE_PREFIX = "Flag candidates observed: "
# The dedicated line is short enough to survive the summary budget.
MAX_FLAG_CANDIDATES = 8
NOTES_REMINDER = ("- Persisted notes: notes.md (also notes/<challenge>.md); evidence "
                  "index: ledger.md. The request injects a bounded notes summary; "
                  "append only new facts and update Confirmed/Ruled out/Next.")


def is_placeholder_flag(value: str) -> bool:
    match = FLAG_SHAPE.search(value or "")
    if not match:
        return False
    body = match.group(1).strip().lower()
    if body in PLACEHOLDER_VALUES:
        return True
    if len(set(body)) == 1:
        return True
    return body.startswith("your") or body.startswith("insert")


def iter_flag_candidates(text: str):
    """Yield concrete flags found in text, skipping placeholders and patterns.

    Tool output often contains the regex used to search for a flag, such as
    ``FLAG{[^}]+}``. Those are search patterns, not values, so only bodies
    without whitespace or braces are reported.

    Scan every prefix separately. A truncated flag in front of the real one
    (``HTB{dead...`` with no closing brace yet) must not consume the real
    ``HTB{...}`` that follows it; a single greedy regex would do exactly that.
    """
    body = text or ""
    for match in FLAG_PREFIX_RE.finditer(body):
        end = body.find("}", match.end(), match.end() + 201)
        if end < 0:
            continue
        candidate = body[match.start():end + 1]
        inner = body[match.end():end]
        if not FLAG_BODY_SHAPE.fullmatch(inner):
            continue
        if is_placeholder_flag(candidate):
            continue
        yield candidate


def _text_parts(message: Mapping) -> list[str]:
    content = message.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [part["text"] for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)]
    return []


class FlagRetainedValuePolicy:
    """Keep the flags found in folded history visible in the summary.

    A flag is the one value that must survive compaction.  It is emitted as a
    dedicated line after the budgeted summary, so neither the old-summary cap
    nor the per-message truncation can drop it.
    """

    def extract(self, messages: Sequence[Mapping]) -> list[str]:
        found: list[str] = []
        for message in messages:
            for text in _text_parts(message):
                for value in iter_flag_candidates(text):
                    if value not in found:
                        found.append(value)
        return found

    def render(self, values: Sequence[str]) -> str:
        if not values:
            return ""
        return FLAG_CANDIDATE_PREFIX + ", ".join(values[:MAX_FLAG_CANDIDATES])

    def reminder(self) -> str:
        return NOTES_REMINDER


def prompt_snapshot(task: Mapping[str, Any]) -> str:
    """A compact original-prompt payload for the notes file."""
    challenge = task.get("challenge") if isinstance(task, Mapping) else None
    payload = {
        "challenge": challenge if isinstance(challenge, Mapping) else {},
        "questions": task.get("questions", []) if isinstance(task, Mapping) else [],
        "attack_surface": task.get("attack_surface", {}) if isinstance(task, Mapping) else {},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)[:6000]


__all__ = [
    "FLAG_BODY_SHAPE",
    "FLAG_CANDIDATE_PREFIX",
    "FLAG_PREFIX_RE",
    "FLAG_SHAPE",
    "FlagRetainedValuePolicy",
    "MAX_FLAG_CANDIDATES",
    "NOTES_REMINDER",
    "PLACEHOLDER_VALUES",
    "is_placeholder_flag",
    "iter_flag_candidates",
    "prompt_snapshot",
]
