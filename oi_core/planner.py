"""Deterministic planning helpers for the local v2 runtime skeleton."""
from __future__ import annotations

import os

from .state import PlanStep, RuntimeState

# Trigger thresholds are configured in one place instead of inside the check.
REPLAN_MAX_COUNT = max(0, int(os.environ.get("CTF_REPLAN_MAX", "3")))
REPLAN_MIN_GAP = max(1, int(os.environ.get("CTF_REPLAN_MIN_GAP", "3")))
REPLAN_STAGNATION_TURNS = max(1, int(os.environ.get("CTF_REPLAN_STAGNATION_TURNS", "4")))
REPLAN_FAILURE_COUNT = max(1, int(os.environ.get("CTF_REPLAN_FAILURE_COUNT", "3")))

HINTS = (
    (("error", "exception", "degraded", "fallback", "debug", "timeout", "upstream"),
     "exceptional-condition handling and the information returned by failure paths"),
    (("idor", "access", "authorization", "permission", "tenant"),
     "object identifiers and authorization boundaries"),
    (("jwt", "token", "session", "auth", "oauth"),
     "token validation, signing, and session boundaries"),
    (("ssrf", "url", "fetch", "webhook", "proxy"),
     "server-side URL fetch and internal reachability"),
    (("path traversal", "lfi", "file read", "download", "attachment", "file"),
     "path handling and file read boundaries"),
    (("upload", "multipart", "mime", "avatar"),
     "upload validation and parser mismatch"),
    (("ssti", "template", "render", "jinja"),
     "template rendering and input interpolation"),
    (("deserial", "struts", "pickle", "xstream"),
     "deserialization and parser behavior"),
    (("sqli", "sql", "query", "database"),
     "query construction and error behavior"),
    (("xss", "script", "dom"),
     "output encoding and browser execution"),
    (("prompt", "agent", "rag", "tool"),
     "agent instructions, tool authority, and retrieved data"),
)


def _task_text(task: dict) -> str:
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    return " ".join(str(item).lower() for item in (
        challenge.get("name", ""),
        challenge.get("description", ""),
        challenge.get("category", ""),
        " ".join(str(tag) for tag in (challenge.get("tags") or [])),
    ))


def weakness_hint(task: dict) -> str:
    text = _task_text(task)
    for keywords, hint in HINTS:
        if any(keyword in text for keyword in keywords):
            return hint
    return "the advertised entry point and its trust boundary"


def initial_plan(task: dict) -> list[PlanStep]:
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    target = str(challenge.get("name") or challenge.get("id") or "the target")
    return [
        PlanStep("recon", f"Map {target}: endpoints, files, framework, and auth state."),
        PlanStep("probe", f"Test {weakness_hint(task)} with one batched probe; include "
                          "empty, 0, 00, 000, 0000, -1, null, undefined, oversized, and "
                          "control-character inputs; compare status, body size, and JSON key sets."),
        PlanStep("verify", "Confirm the observed answer; reproduce only a derived or rejected one."),
        PlanStep("submit", "Submit the verified answer with the exact question_id."),
    ]


def format_plan(plan: list[PlanStep]) -> str:
    lines = []
    for index, step in enumerate(plan, 1):
        lines.append(f"{index}. [{step.status}] {step.goal}")
    return "\n".join(lines)


def should_replan(state: RuntimeState, turn: int) -> bool:
    """Replan on stagnation, with a bounded planner budget.

    Triggers, in order: planner count cap, minimum gap since the last replan,
    stagnation in progress turns, or accumulated failures. Thresholds live in
    module constants so callers do not repeat literals.
    """
    if state.replan_count >= REPLAN_MAX_COUNT:
        return False
    if turn - state.last_replan_turn < REPLAN_MIN_GAP:
        return False
    if state.turn - state.last_progress_turn >= REPLAN_STAGNATION_TURNS:
        return True
    return len(state.failures) >= REPLAN_FAILURE_COUNT
