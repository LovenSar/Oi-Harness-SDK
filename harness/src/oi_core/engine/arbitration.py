"""Mechanical side of intent arbitration: when to ask, and how often.

A repeated failing tool call is evidence that the model is stuck, not that
the task is impossible. The kernel can see the repeat; it cannot see
whether the call failed because the requirement was ambiguous or because
the model took the wrong turn. That reading belongs to the domain that
knows the task, so the kernel accepts an ``IntentArbitrator`` injected by
the caller and asks it for the question to put back to the model.

The kernel keeps three things and nothing else:

* the trigger vocabulary (an exact repeat, a run of distinct rejections),
* the evidence a judge may read about the trigger,
* the budget that bounds how often one run may ask.

This module is pure: it reads facts and returns a plan. The loop owns the
side effects (appending the question, emitting the event, continuing the
run). It differs from ``intent.py``, which classifies a model response for
protocol reasons.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Protocol, runtime_checkable


class ArbitrationTrigger(str, Enum):
    """Why the kernel believes the model is stuck rather than finished."""

    # 同一个工具调用以同样的参数再次失败。
    REPEATED_CALL = "repeated_call"
    # 同一个工具产生过多组互不相同的被拒参数。
    REPEATED_REJECTION = "repeated_rejection"


@dataclass(frozen=True)
class ArbitrationEvidence:
    """The facts one arbitration decision may read. No live objects."""

    trigger: ArbitrationTrigger
    tool_name: str
    status: str
    error: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    occurrences: int = 1
    distinct_rejections: int = 0
    attempt: int = 1
    attempts_allowed: int = 1


@runtime_checkable
class IntentArbitrator(Protocol):
    """Domain-owned judgment about a stuck run.

    ``arbitrate`` returns the question to put back to the model, or ``None``
    when the failure cannot be recovered by re-aligning and the run should
    keep its original terminal behaviour. Implementations must be free of
    side effects: the kernel may call them on any repeated failure.
    """

    def arbitrate(self, evidence: ArbitrationEvidence) -> str | None:
        ...


@dataclass(frozen=True)
class ArbitrationPlan:
    """One prepared question plus the budget facts it was planned against."""

    evidence: ArbitrationEvidence
    attempt: int
    attempts_allowed: int
    message: str


def plan_arbitration(arbitrator: IntentArbitrator,
                     evidence: ArbitrationEvidence, *, attempt: int,
                     attempts_allowed: int) -> ArbitrationPlan | None:
    """Return the question to ask, or ``None`` when it must not be asked.

    ``None`` covers three cases: the budget is spent, the domain judged the
    failure unrecoverable, or the domain returned an empty question.
    """
    if attempts_allowed <= 0 or attempt < 1 or attempt > attempts_allowed:
        return None
    prepared = replace(evidence, attempt=attempt, attempts_allowed=attempts_allowed)
    try:
        message = arbitrator.arbitrate(prepared)
    except Exception:
        # An injected judge must never change the run's terminal semantics:
        # a judge that raises keeps the original stop behaviour.
        return None
    if not isinstance(message, str) or not message.strip():
        return None
    return ArbitrationPlan(evidence=prepared, attempt=attempt,
                           attempts_allowed=attempts_allowed, message=message)
