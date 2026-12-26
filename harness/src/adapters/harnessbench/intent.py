"""Direction check for a stuck programming run.

The kernel detects a stuck run mechanically: the same failing call, or the
same tool producing many distinct rejected argument sets. It cannot judge
what that failure means, because only the task domain knows whether the
requirement was ambiguous or the model simply took the wrong turn. That
judgment lives here.

Two properties of the question matter:

* It is automatic. The run is not parked waiting for a human. The model is
  told to commit to the reading that fits the goal best and keep working,
  because most of the time there is enough evidence to pick the more
  probable branch (guess three parts, push seven parts).
* It is bounded. The kernel owns the budget and may ask only so many
  times; this module only decides whether the failure is recoverable at
  all.

Failures that a direction check cannot fix return ``None``: the run then
keeps its original terminal behaviour. A capability the run was never
granted is such a case — asking the model to re-read the task will not
grant it.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from oi_core.engine.arbitration import ArbitrationEvidence, ArbitrationTrigger

_ARGUMENT_PREVIEW_LIMIT = 400
_ERROR_PREVIEW_LIMIT = 500

# A refusal decided by the permission layer cannot be re-read away.
_POLICY_REFUSAL_MARKERS = (
    "capability not granted",
    "approval required",
    "read_only_mode",
    "capability_metadata_missing",
    "denied by policy",
)

_UNKNOWN_TOOL_MARKER = "Error: unknown tool "


def _preview_arguments(arguments: Mapping[str, Any]) -> str:
    """Render the failing call's arguments so the model recognizes the call."""
    try:
        text = json.dumps(dict(arguments), ensure_ascii=False, sort_keys=True,
                          default=str)
    except (TypeError, ValueError):
        text = str(arguments)
    if len(text) > _ARGUMENT_PREVIEW_LIMIT:
        text = text[:_ARGUMENT_PREVIEW_LIMIT] + "..."
    return text


def _is_policy_refusal(evidence: ArbitrationEvidence) -> bool:
    """Return True when the permission layer, not the model, ended the call."""
    error = evidence.error or ""
    return any(marker in error for marker in _POLICY_REFUSAL_MARKERS)


def _preview_error(error: str) -> str:
    """Keep the question bounded even when the tool error is a wall of text."""
    text = error or ""
    if len(text) > _ERROR_PREVIEW_LIMIT:
        return text[:_ERROR_PREVIEW_LIMIT] + "..."
    return text


def _opening(evidence: ArbitrationEvidence) -> str:
    if evidence.trigger is ArbitrationTrigger.REPEATED_REJECTION:
        return (f"The same tool produced {evidence.distinct_rejections} distinct "
                "rejected argument sets, so the approach itself is the problem, "
                "not one unlucky call.")
    if evidence.error.startswith(_UNKNOWN_TOOL_MARKER):
        return ("The tool name is not in the tool list you were given, so the "
                "call could never have run as written.")
    return ("The previous failing call was repeated with identical arguments, "
            "so the retry added no new information.")


class ProgrammingIntentArbitrator:
    """Judge a stuck programming run and write the question that unsticks it."""

    def arbitrate(self, evidence: ArbitrationEvidence) -> str | None:
        """Return the question to put back to the model, or None to stop."""
        if _is_policy_refusal(evidence):
            return None
        is_last = evidence.attempt >= evidence.attempts_allowed
        reask_suffix = (
            ", and it will not be asked again after this" if is_last else ""
        )
        end_suffix = " and ends the run" if is_last else ""
        return "\n".join((
            "[Direction check] The run continues, but the direction has to be "
            "confirmed before the next tool call.",
            _opening(evidence),
            f"Failing tool: {evidence.tool_name}",
            f"Failure type: {evidence.status}",
            f"Failure reason: {_preview_error(evidence.error)}",
            f"Call arguments: {_preview_arguments(evidence.arguments)}",
            f"This is direction check {evidence.attempt}/{evidence.attempts_allowed}. "
            f"Nothing is waiting for an external answer{reask_suffix}.",
            "Answer these in your next message, then keep working:",
            "1. State the goal in one sentence: what must be true for the task "
            "to count as done.",
            "2. If the task statement or the environment is ambiguous, name the "
            "assumption you are making: pick the interpretation that fits that "
            "goal best and say why. Do not list every possibility, and do not "
            "stop to wait for a confirmation.",
            "3. If a fact you need is missing, collect it first with read-only "
            "calls (re-read the statement, inspect the failing output or the "
            "relevant files), then act.",
            "4. Continue with a different approach from the failed call. "
            "Repeating that call with the same arguments counts as no progress"
            f"{end_suffix}.",
        ))
