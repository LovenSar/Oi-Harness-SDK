"""Handoff dossiers and replacement-worker constraints."""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from adapters.ctf.ctf_router.board import RouterBoard
from adapters.ctf.ctf_router.context import ContextBudget, RouterContextCompressor
from adapters.ctf.ctf_router.contracts import (
    Budget, Challenge, FACT_STATUS_ACTIVE, Fact, HandoffDossier,
    HandoffViolation, Intent, OPEN_QUESTION_KINDS, RULED_OUT_KINDS,
    WorkerReport, budget_seconds_for, INTENT_ACTIVE,
)


def _normalize(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _command_text(command: Any) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, Mapping):
        action = command.get("command") or command.get("cmd") or ""
        result = (command.get("result") or command.get("summary")
                  or command.get("output") or "")
        if result:
            return f"{action} -> {result}"
        return str(action)
    return str(command)


def _fact_status(fact: Fact) -> str:
    return str(fact.status or "").strip().lower()


def _mark_non_current(text: str, fact: Fact) -> str:
    """Prefix a stale/reverify fact so a replacement worker cannot mistake it for fresh."""
    status = _fact_status(fact)
    if status and status != FACT_STATUS_ACTIVE:
        return f"[{status}] {text}"
    return text


def _budget_snapshot(challenge: Challenge, budget: Budget | None) -> dict[str, Any]:
    if budget is None:
        seconds = budget_seconds_for(challenge.difficulty, challenge.flag_count)
        return {
            "max_seconds": int(seconds), "used_seconds": 0.0,
            "remaining_seconds": int(seconds), "extensions": 0,
        }
    return {
        "max_seconds": budget.max_seconds,
        "used_seconds": budget.used_seconds,
        "remaining_seconds": budget.remaining_seconds,
        "extensions": budget.extensions,
        "max_tool_calls": budget.max_tool_calls,
        "used_tool_calls": budget.used_tool_calls,
        "remaining_tool_calls": budget.remaining_tool_calls,
        "max_input_tokens": budget.max_input_tokens,
        "used_input_tokens": budget.used_input_tokens,
        "remaining_input_tokens": budget.remaining_input_tokens,
    }


def build_dossier(board: RouterBoard, challenge_code: str, *,
                  reports: Sequence[WorkerReport] = (),
                  current_hypothesis: str | None = None,
                  compressor: RouterContextCompressor | None = None,
                  budget: ContextBudget | None = None) -> HandoffDossier:
    """Build the restart package for a replacement worker.

    Confirmed facts, ruled-out routes, commands, open questions, remaining
    budget, and the previously tried signatures all come from the board and
    the structured worker reports, never from chat history.  When a
    compressor is supplied, the dossier is built from its bounded context and
    carries the summary plus dropped-item counts.
    """
    challenge = board.get_challenge(challenge_code)
    if challenge is None:
        raise HandoffViolation(f"unknown challenge: {challenge_code!r}")
    intents = board.intents(challenge.code)
    avoid: list[str] = []
    current_epoch = int(challenge.epoch)
    for intent in intents:
        # An attempt made in an older environment says nothing about the current
        # one: after a reset the same hypothesis may well be the correct route.
        # Only attempts from the live epoch may block a replacement worker.
        if int(intent.epoch) < current_epoch:
            continue
        if intent.signature.strip():
            avoid.append(intent.signature)
        if intent.status != INTENT_ACTIVE and intent.technique.strip():
            avoid.append(intent.technique)

    if compressor is not None:
        context = compressor.compress_challenge(
            challenge.code, reports=reports, budget=budget)
        hypothesis = (current_hypothesis if current_hypothesis is not None
                      else context.current_hypothesis)
        dossier = HandoffDossier(
            challenge_code=challenge.code,
            difficulty=challenge.difficulty,
            points=challenge.points,
            container_addr=challenge.container_addr,
            confirmed_facts=tuple(
                fact for fact in context.facts
                if _fact_status(fact) == FACT_STATUS_ACTIVE),
            ruled_out=context.ruled_out,
            commands_tried=context.commands,
            open_questions=context.open_questions,
            current_hypothesis=hypothesis,
            remaining_budget=_budget_snapshot(
                challenge, board.get_budget(challenge.code)),
            avoid_repeating=tuple(dict.fromkeys(avoid)),
            context_summary=context.summary,
            context_dropped=context.dropped,
        )
        board.emit_event("handoff_built", {
            "challenge_code": challenge.code,
            "confirmed": len(dossier.confirmed_facts),
            "ruled_out": len(dossier.ruled_out),
            "avoid_repeating": list(dossier.avoid_repeating),
            "context_chars": len(dossier.context_summary),
            "context_dropped": dict(dossier.context_dropped),
        })
        return dossier

    facts_by_id: dict[str, Fact] = {}
    report_facts = [fact for report in reports
                    if report.challenge_code == challenge.code
                    for fact in report.facts]
    for fact in [*board.facts(challenge.code), *report_facts]:
        facts_by_id.setdefault(fact.fact_id, fact)
    all_facts = sorted(facts_by_id.values(),
                       key=lambda fact: (fact.created_at, fact.fact_id))
    confirmed = [fact for fact in all_facts
                 if fact.kind not in RULED_OUT_KINDS
                 and fact.kind not in OPEN_QUESTION_KINDS
                 and _fact_status(fact) == FACT_STATUS_ACTIVE]
    ruled_out = [
        _mark_non_current(
            fact.statement if not fact.evidence_ref
            else f"{fact.statement} [evidence: {fact.evidence_ref}]", fact)
        for fact in all_facts if fact.kind in RULED_OUT_KINDS
    ]
    open_questions = [
        _mark_non_current(fact.statement, fact) for fact in all_facts
        if fact.kind in OPEN_QUESTION_KINDS and fact.statement.strip()
    ]
    for report in reports:
        if report.challenge_code != challenge.code:
            continue
        if report.next_hypothesis.strip():
            open_questions.append(report.next_hypothesis.strip())

    commands_tried: list[str] = []
    for report in reports:
        if report.challenge_code != challenge.code:
            continue
        commands_tried.extend(_command_text(command) for command in report.commands)

    if current_hypothesis is None:
        active = [intent for intent in intents if intent.status == INTENT_ACTIVE]
        pool = active or intents
        current_hypothesis = pool[-1].hypothesis if pool else ""

    dossier = HandoffDossier(
        challenge_code=challenge.code,
        difficulty=challenge.difficulty,
        points=challenge.points,
        container_addr=challenge.container_addr,
        confirmed_facts=tuple(confirmed),
        ruled_out=tuple(dict.fromkeys(ruled_out)),
        commands_tried=tuple(dict.fromkeys(commands_tried)),
        open_questions=tuple(dict.fromkeys(open_questions)),
        current_hypothesis=current_hypothesis,
        remaining_budget=_budget_snapshot(
            challenge, board.get_budget(challenge.code)),
        avoid_repeating=tuple(dict.fromkeys(avoid)),
    )
    board.emit_event("handoff_built", {
        "challenge_code": challenge.code,
        "confirmed": len(dossier.confirmed_facts),
        "ruled_out": len(dossier.ruled_out),
        "avoid_repeating": list(dossier.avoid_repeating),
    })
    return dossier


def _forbidden_entries(dossier: HandoffDossier) -> set[str]:
    return {_normalize(entry) for entry in dossier.avoid_repeating
            if _normalize(entry)}


def signature_allowed(dossier: HandoffDossier, signature: str,
                      technique: str = "", hypothesis: str = "") -> bool:
    forbidden = _forbidden_entries(dossier)
    normalized_signature = _normalize(signature)
    if not normalized_signature:
        return False
    if normalized_signature in forbidden:
        return False
    normalized_technique = _normalize(technique)
    if normalized_technique and normalized_technique in forbidden:
        return False
    normalized_hypothesis = _normalize(hypothesis)
    if normalized_hypothesis and normalized_hypothesis in forbidden:
        return False
    return True


def validate_new_intent(dossier: HandoffDossier, intent: Intent | str,
                        technique: str = "",
                        hypothesis: str = "") -> bool:
    """Enforce a different hypothesis signature for the replacement worker.

    Accepts an :class:`Intent` or a bare signature string. Raises
    :class:`HandoffViolation` on an empty or already-tried hypothesis and
    returns True when the new intent may be created.
    """
    if isinstance(intent, Intent):
        signature = intent.signature
        technique = intent.technique
        hypothesis = intent.hypothesis
    else:
        signature = str(intent or "")
    if not _normalize(signature):
        raise HandoffViolation("replacement intent needs a hypothesis signature")
    if not signature_allowed(dossier, signature, technique, hypothesis):
        raise HandoffViolation(
            f"hypothesis signature {signature!r} was already tried on "
            f"{dossier.challenge_code!r}; choose a different hypothesis")
    return True


def dossier_json(dossier: HandoffDossier) -> str:
    """Serialize a dossier for the replacement worker's task file."""
    return json.dumps(dossier.to_dict(), ensure_ascii=False, sort_keys=True)


__all__ = [
    "RULED_OUT_KINDS", "OPEN_QUESTION_KINDS", "build_dossier",
    "validate_new_intent", "signature_allowed", "dossier_json",
]
