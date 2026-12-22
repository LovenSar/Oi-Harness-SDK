"""CTF answer shapes: flag recognition and the value that must survive compaction.

The kernel treats a flag like any other domain value: something the domain
knows how to find and how to render.  This module holds the CTF-specific
patterns and the policy that keeps a found flag alive across compaction.

多选答案的拆分、归一与集合比较，以及提交参数里的答案别名取值，都属于
CTF 作答契约；通用内核只做标量文本比较，这些形状解释集中在本模块。
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from oi_core.contracts import render_values_within_budget
from oi_core.verifier import (
    LocalVerifier,
    VerifierDecision,
    _local_expected,
    question_for,
)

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

    def render_budgeted(self, values: Sequence[str], max_chars: int) -> str:
        return render_values_within_budget(
            FLAG_CANDIDATE_PREFIX, values[:MAX_FLAG_CANDIDATES], max_chars)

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


SUBMISSION_KEYS = ("flag", "answer", "answers", "value", "text")


def submission_value(call: Mapping[str, Any]) -> str | list[str]:
    """取提交类工具参数里的答案文本；兼容文本与字符串列表两种形状。"""
    if not isinstance(call, Mapping):
        return ""
    for key in SUBMISSION_KEYS:
        value = call.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)):
            items = [item.strip() for item in value
                     if isinstance(item, str) and item.strip()]
            if items:
                return items
    return ""


def multi_values(answer: Any) -> list[str]:
    """把多选答案（列表、JSON 列表串或分隔符串）拆成清洗后的字符串列表。"""
    if isinstance(answer, (list, tuple)):
        values = [str(item) for item in answer]
    elif isinstance(answer, str):
        text = answer.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                values = [str(item) for item in parsed]
            else:
                values = re.split(r"[,;|]", text)
        else:
            values = re.split(r"[,;|]", text)
    else:
        return []
    cleaned = []
    for value in values:
        cleaned_value = value.strip().strip("[]\"'").strip()
        if cleaned_value:
            cleaned.append(cleaned_value)
    return cleaned


def normalize_ctf_answer(task: Mapping[str, Any], question_id: str, answer: Any):
    """多选答案按选项名小写归一为列表；单选与 flag 答案保持去空白文本。"""
    question = question_for(dict(task), question_id) or {}
    mode = str(question.get("mode") or "")
    if mode == "multi_select":
        return [value.lower() for value in multi_values(answer)]
    if isinstance(answer, str):
        return answer.strip()
    return answer


def ctf_answers_match(task: Mapping[str, Any], question_id: str,
                      expected: Any, answer: Any) -> bool:
    """多选/列表答案按集合比较；其余走标量文本比较。"""
    question = question_for(dict(task), question_id) or {}
    if (str(question.get("mode") or "") == "multi_select"
            or isinstance(expected, (list, tuple))
            or isinstance(answer, (list, tuple))):
        return sorted(multi_values(expected)) == sorted(multi_values(answer))
    expected_text = str(expected).strip()
    answer_text = answer.strip() if isinstance(answer, str) else str(answer)
    return expected_text == answer_text


class CtfLocalVerifier(LocalVerifier):
    """CTF 本地判题：多选答案按集合比较，其余委托内核标量比较。"""

    def verify(self, question_id: str, answer: Any, *,
               evidence_refs: Sequence[str] = ()) -> VerifierDecision:
        expected = _local_expected(self.task, question_id, self.work_dir)
        if expected is None:
            return VerifierDecision(
                "not_evaluated",
                reason=f"no local expected answer for question {question_id!r}")
        refs = tuple(evidence_refs) + (f"local-expected:{question_id}",)
        if ctf_answers_match(self.task, question_id, expected, answer):
            return VerifierDecision("accepted", evidence_refs=refs)
        return VerifierDecision(
            "rejected", evidence_refs=refs,
            reason=f"answer for {question_id!r} does not match the local expected value")


__all__ = [
    "FLAG_BODY_SHAPE",
    "FLAG_CANDIDATE_PREFIX",
    "FLAG_PREFIX_RE",
    "FLAG_SHAPE",
    "FlagRetainedValuePolicy",
    "MAX_FLAG_CANDIDATES",
    "NOTES_REMINDER",
    "PLACEHOLDER_VALUES",
    "SUBMISSION_KEYS",
    "CtfLocalVerifier",
    "ctf_answers_match",
    "is_placeholder_flag",
    "iter_flag_candidates",
    "multi_values",
    "normalize_ctf_answer",
    "prompt_snapshot",
    "submission_value",
]
