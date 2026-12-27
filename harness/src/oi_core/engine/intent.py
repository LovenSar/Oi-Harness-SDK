"""Classify one model response into the single branch the runtime should take.

This module owns the meaning of a ``ModelResponse``. The loop must not re-derive
these branches inline: keeping them here makes the decision testable without a
runtime, a journal, or a real model.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ..contracts import ModelResponse
from ..errors import ModelResponseErrorKind

# 供应商原始截断标记：length / max_tokens 表示输出限额截断，可以续作。
TRUNCATION_FINISH_REASONS = frozenset({"length", "max_tokens"})


class ResponseIntent(str, Enum):
    """The mutually exclusive meanings one response can carry."""

    TEXT = "text"
    TOOLS = "tools"
    EMPTY = "empty"
    BLOCKED = "blocked"
    INCOMPLETE = "incomplete"
    PROTOCOL_DUPLICATE_CALL = "protocol_duplicate_call"
    PROTOCOL_MISSING_HISTORY = "protocol_missing_history"


@dataclass(frozen=True)
class IntentDecision:
    """A classified response plus the facts the loop needs for its next step."""

    kind: ResponseIntent
    truncated: bool = False
    reason: str = ""
    error_kind: str = ""


def classify_response(
    response: ModelResponse,
    *,
    duplicate_call_ids: frozenset[str] = frozenset(),
) -> IntentDecision:
    """Return the one branch this response belongs to.

    Order is deliberate and mirrors the runtime: duplicate ids and a missing
    assistant continuation are protocol violations; an incomplete or truncated
    response that carries tool calls is unusable; then valid tool calls win over
    blocked, truncation, empty, and plain text. Changing this order changes run
    semantics, so any reorder must be covered by a failing test first.
    """
    calls = response.tool_calls
    error_kind = response.error_kind
    blocked = response.blocked or error_kind in {
        ModelResponseErrorKind.MODEL_REFUSAL.value,
        ModelResponseErrorKind.PROVIDER_CONTENT_FILTER.value,
    }
    reasoning = response.reasoning if isinstance(response.reasoning, str) else ""
    reasoning_only = bool(reasoning.strip()) and not response.text.strip() and not calls
    if not error_kind and reasoning_only and not blocked:
        error_kind = ModelResponseErrorKind.INCOMPLETE_REASONING.value
    if duplicate_call_ids:
        return IntentDecision(
            ResponseIntent.PROTOCOL_DUPLICATE_CALL,
            reason="tool call id was reused in this run",
            error_kind=error_kind,
        )
    if calls and not response.history_items:
        return IntentDecision(
            ResponseIntent.PROTOCOL_MISSING_HISTORY,
            reason="tool calls have no assistant continuation message",
            error_kind=error_kind,
        )
    if blocked:
        return IntentDecision(
            ResponseIntent.BLOCKED,
            reason="model provider blocked or declined the response",
            error_kind=error_kind,
        )
    truncated = response.finish_reason in TRUNCATION_FINISH_REASONS
    if calls and (response.incomplete or truncated):
        return IntentDecision(
            ResponseIntent.INCOMPLETE,
            truncated=truncated,
            reason=(response.finish_reason if truncated
                    else "incomplete response contained tool calls"),
            error_kind=error_kind,
        )
    if calls:
        return IntentDecision(ResponseIntent.TOOLS, error_kind=error_kind)
    if response.incomplete or truncated:
        return IntentDecision(
            ResponseIntent.INCOMPLETE,
            truncated=truncated,
            reason=(error_kind if error_kind == ModelResponseErrorKind.INCOMPLETE_REASONING.value
                    else response.finish_reason),
            error_kind=error_kind,
        )
    if reasoning_only:
        return IntentDecision(
            ResponseIntent.INCOMPLETE,
            reason=ModelResponseErrorKind.INCOMPLETE_REASONING.value,
            error_kind=error_kind,
        )
    if response.text.strip():
        return IntentDecision(ResponseIntent.TEXT, error_kind=error_kind)
    return IntentDecision(ResponseIntent.EMPTY, error_kind=error_kind)
