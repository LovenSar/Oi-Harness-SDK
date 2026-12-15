"""Deterministic context compression for the CTF router.

The compressor turns board facts, board intents, and structured worker reports
into one bounded snapshot per challenge. It never calls a model and never reads
a worker conversation, so identical inputs always produce identical output.

Facts are split into confirmed facts, ruled-out routes, and open questions.
Commands keep only the most recent occurrences, and flag candidates are
deduplicated by value. The summary renders the buckets in a fixed order and is
capped by ``ContextBudget.max_chars``. When the cap is exceeded, commands,
flags, and ruled-out routes are dropped first; confirmed facts and open
questions are kept longest.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.contracts import (
    FACT_STATUS_ACTIVE, Fact, FlagCandidate, INTENT_ACTIVE,
    OPEN_QUESTION_KINDS, RULED_OUT_KINDS, WorkerReport,
)

BLOCK_FACTS = "facts"
BLOCK_RULED_OUT = "ruled_out"
BLOCK_OPEN_QUESTIONS = "open_questions"
BLOCK_COMMANDS = "commands"
BLOCK_FLAGS = "flags"

_BLOCK_ORDER = (BLOCK_FACTS, BLOCK_RULED_OUT, BLOCK_OPEN_QUESTIONS,
                BLOCK_COMMANDS, BLOCK_FLAGS)
_BLOCK_HEADERS = {
    BLOCK_FACTS: "confirmed",
    BLOCK_RULED_OUT: "ruled_out",
    BLOCK_OPEN_QUESTIONS: "open_questions",
    BLOCK_COMMANDS: "commands",
    BLOCK_FLAGS: "flags",
}
# Drop order when the summary is over budget. Confirmed facts and open
# questions are deliberately last.
_DROP_ORDER = (BLOCK_COMMANDS, BLOCK_FLAGS, BLOCK_RULED_OUT,
               BLOCK_OPEN_QUESTIONS, BLOCK_FACTS)


@dataclass(frozen=True, slots=True)
class ContextBudget:
    """Hard limits for one compressed challenge context."""

    max_chars: int = 6000
    max_facts: int = 12
    max_ruled_out: int = 8
    max_commands: int = 20
    max_open_questions: int = 6
    max_flags: int = 8
    item_chars: int = 300

    def __post_init__(self) -> None:
        for name in ("max_chars", "max_facts", "max_ruled_out", "max_commands",
                     "max_open_questions", "max_flags", "item_chars"):
            object.__setattr__(self, name, max(0, int(getattr(self, name))))


@dataclass(frozen=True, slots=True)
class CompressedContext:
    """One deterministic, size-bounded snapshot of a single challenge."""

    facts: tuple[Fact, ...] = ()
    ruled_out: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    flags: tuple[str, ...] = ()
    summary: str = ""
    dropped: Mapping[str, int] = field(default_factory=dict)
    # Latest active intent hypothesis; consumed by handoff dossiers.
    current_hypothesis: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "facts", tuple(self.facts))
        for name in ("ruled_out", "commands", "open_questions", "flags"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(self, "summary", str(self.summary or ""))
        object.__setattr__(self, "dropped", dict(self.dropped or {}))
        object.__setattr__(self, "current_hypothesis",
                           str(self.current_hypothesis or ""))


def _normalize(value: Any) -> str:
    """Collapse whitespace so one item always renders on one line."""
    return " ".join(str(value or "").split())


def _statement_key(value: Any) -> str:
    """Case-insensitive identity used for statement deduplication."""
    return _normalize(value).lower()


def _kind_of(fact: Fact) -> str:
    return str(fact.kind or "").strip().lower()


def _fact_status(fact: Fact) -> str:
    return str(fact.status or "").strip().lower()


def _fact_priority(fact: Fact) -> int:
    """Active facts outrank reverify/stale ones; confirmed beats question beats ruled-out.

    A fact invalidated by an epoch reset is kept so the next worker can see what
    was already tried, but it must lose every tie against a current observation.
    """
    kind = _kind_of(fact)
    if kind in RULED_OUT_KINDS:
        base = 2
    elif kind in OPEN_QUESTION_KINDS:
        base = 1
    else:
        base = 0
    return base if _fact_status(fact) == FACT_STATUS_ACTIVE else base + 3


def _fact_rank(fact: Fact) -> tuple[int, float, float, str]:
    """Total order used to pick one representative per statement."""
    return (_fact_priority(fact), -float(fact.confidence),
            -float(fact.created_at), str(fact.fact_id))


def _label_fact(fact: Fact) -> str:
    """Render one fact statement, marking it when it is no longer current."""
    text = _normalize(fact.statement)
    status = _fact_status(fact)
    if status and status != FACT_STATUS_ACTIVE:
        return f"[{status}] {text}"
    return text


def _fact_sort_key(fact: Fact) -> tuple[float, float, str]:
    """Highest confidence first, then newest, then stable fact id."""
    return (-float(fact.confidence), -float(fact.created_at),
            str(fact.fact_id))


class RouterContextCompressor:
    """Build one deterministic, size-bounded context snapshot per challenge."""

    def __init__(self, board: RouterBoard):
        self.board = board

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    def compress_challenge(
            self, code: str, reports: Sequence[WorkerReport] = (),
            budget: ContextBudget | None = None) -> CompressedContext:
        """Compress everything known about ``code`` into one bounded snapshot."""
        budget = budget or ContextBudget()
        challenge_code = str(code or "").strip()
        if not challenge_code:
            return CompressedContext()
        report_list = tuple(reports or ())
        confirmed, ruled_out, question_facts = self._dedupe_facts(
            self._collect_facts(challenge_code, report_list))
        open_questions = self._collect_open_questions(
            question_facts, report_list, challenge_code)
        dropped: dict[str, int] = {}
        blocks: dict[str, list[Any]] = {
            BLOCK_FACTS: self._cap(
                BLOCK_FACTS, confirmed, budget.max_facts, dropped),
            BLOCK_RULED_OUT: self._cap(
                BLOCK_RULED_OUT, [_label_fact(fact) for fact in ruled_out],
                budget.max_ruled_out, dropped),
            BLOCK_OPEN_QUESTIONS: self._cap(
                BLOCK_OPEN_QUESTIONS, open_questions,
                budget.max_open_questions, dropped),
            BLOCK_COMMANDS: self._cap(
                BLOCK_COMMANDS,
                self._collect_commands(report_list, challenge_code),
                budget.max_commands, dropped),
            BLOCK_FLAGS: self._cap(
                BLOCK_FLAGS, self._collect_flags(report_list, challenge_code),
                budget.max_flags, dropped),
        }
        summary = self._shrink(blocks, dropped, budget)
        return CompressedContext(
            facts=tuple(blocks[BLOCK_FACTS]),
            ruled_out=tuple(blocks[BLOCK_RULED_OUT]),
            commands=tuple(blocks[BLOCK_COMMANDS]),
            open_questions=tuple(blocks[BLOCK_OPEN_QUESTIONS]),
            flags=tuple(blocks[BLOCK_FLAGS]),
            summary=summary,
            dropped=dropped,
            current_hypothesis=self._current_hypothesis(challenge_code),
        )

    @staticmethod
    def compress_text(text: Any, max_chars: int) -> str:
        """Normalise one text item and cut it to ``max_chars`` characters."""
        normalized = _normalize(text)
        limit = max(0, int(max_chars))
        if limit == 0:
            return ""
        if len(normalized) <= limit:
            return normalized
        if limit <= 3:
            return normalized[:limit]
        return normalized[: limit - 3].rstrip() + "..."

    # ------------------------------------------------------------------
    # collection
    # ------------------------------------------------------------------
    def _collect_facts(self, code: str,
                       reports: Sequence[WorkerReport]) -> list[Fact]:
        facts = [fact for fact in self.board.facts(code)
                 if isinstance(fact, Fact)]
        for report in reports:
            if report.challenge_code != code:
                continue
            facts.extend(fact for fact in report.facts
                         if isinstance(fact, Fact))
        return facts

    @staticmethod
    def _dedupe_facts(
            facts: Sequence[Fact]) -> tuple[list[Fact], list[Fact], list[Fact]]:
        """One representative per normalized statement, split by kind."""
        grouped: dict[str, Fact] = {}
        for fact in facts:
            key = _statement_key(fact.statement)
            if not key:
                continue
            current = grouped.get(key)
            if current is None or _fact_rank(fact) < _fact_rank(current):
                grouped[key] = fact
        confirmed: list[Fact] = []
        ruled_out: list[Fact] = []
        questions: list[Fact] = []
        for fact in grouped.values():
            kind = _kind_of(fact)
            if kind in RULED_OUT_KINDS:
                ruled_out.append(fact)
            elif kind in OPEN_QUESTION_KINDS:
                questions.append(fact)
            else:
                confirmed.append(fact)
        return (sorted(confirmed, key=_fact_sort_key),
                sorted(ruled_out, key=_fact_sort_key),
                sorted(questions, key=_fact_sort_key))

    @staticmethod
    def _collect_open_questions(
            question_facts: Sequence[Fact],
            reports: Sequence[WorkerReport], code: str) -> list[str]:
        questions = [_label_fact(fact) for fact in question_facts]
        for report in reports:
            if report.challenge_code != code:
                continue
            text = _normalize(report.next_hypothesis)
            if text:
                questions.append(text)
        seen: set[str] = set()
        unique: list[str] = []
        for text in questions:
            key = text.lower()
            if not key or key in seen:
                continue
            seen.add(key)
            unique.append(text)
        return unique

    @staticmethod
    def _collect_commands(reports: Sequence[WorkerReport],
                          code: str) -> list[str]:
        """Deduplicate commands, keeping the position of the latest occurrence."""
        ordered: dict[str, str] = {}
        for report in reports:
            if report.challenge_code != code:
                continue
            for command in report.commands:
                text = _normalize(command)
                if not text:
                    continue
                key = text.lower()
                ordered.pop(key, None)
                ordered[key] = text
        return list(ordered.values())

    @staticmethod
    def _collect_flags(reports: Sequence[WorkerReport], code: str) -> list[str]:
        values: dict[str, str] = {}
        for report in reports:
            if report.challenge_code != code:
                continue
            for candidate in report.flags:
                if isinstance(candidate, FlagCandidate):
                    value = str(candidate.value or "").strip()
                else:
                    value = str(candidate or "").strip()
                if value and value not in values:
                    values[value] = value
        return list(values.values())

    def _current_hypothesis(self, code: str) -> str:
        intents = self.board.intents(code)
        if not intents:
            return ""
        active = [intent for intent in intents
                  if intent.status == INTENT_ACTIVE]
        chosen = (active or intents)[-1]
        return _normalize(chosen.hypothesis)

    # ------------------------------------------------------------------
    # bounding and rendering
    # ------------------------------------------------------------------
    @staticmethod
    def _cap(key: str, items: Sequence[Any], limit: int,
             dropped: dict[str, int]) -> list[Any]:
        """Apply one per-bucket limit and record the overflow."""
        values = list(items)
        keep = max(0, int(limit))
        if keep == 0:
            kept: list[Any] = []
        elif key == BLOCK_COMMANDS:
            kept = values[-keep:]
        else:
            kept = values[:keep]
        overflow = len(values) - len(kept)
        if overflow > 0:
            dropped[key] = dropped.get(key, 0) + overflow
        return kept

    def _render(self, blocks: Mapping[str, Sequence[Any]],
                budget: ContextBudget) -> str:
        lines: list[str] = []
        for key in _BLOCK_ORDER:
            items = blocks[key]
            if not items:
                continue
            lines.append(_BLOCK_HEADERS[key] + ":")
            for item in items:
                text = _label_fact(item) if isinstance(item, Fact) else item
                lines.append("- " + self.compress_text(text, budget.item_chars))
        return "\n".join(lines)

    def _shrink(self, blocks: dict[str, list[Any]], dropped: dict[str, int],
                budget: ContextBudget) -> str:
        """Drop low-value items until the summary fits ``budget.max_chars``."""
        summary = self._render(blocks, budget)
        while len(summary) > budget.max_chars:
            key = next((name for name in _DROP_ORDER if blocks[name]), None)
            if key is None:
                break
            if key == BLOCK_COMMANDS:
                blocks[key].pop(0)
            else:
                blocks[key].pop()
            dropped[key] = dropped.get(key, 0) + 1
            summary = self._render(blocks, budget)
        return summary[:budget.max_chars]


__all__ = [
    "BLOCK_COMMANDS", "BLOCK_FACTS", "BLOCK_FLAGS", "BLOCK_OPEN_QUESTIONS",
    "BLOCK_RULED_OUT", "CompressedContext", "ContextBudget",
    "OPEN_QUESTION_KINDS", "RULED_OUT_KINDS", "RouterContextCompressor",
]
