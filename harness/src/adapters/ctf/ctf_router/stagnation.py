"""Multi-signal stagnation judgement for a single worker intent.

The judge is code rules plus evidence. A worker that reports ``stuck`` only
contributes a signal; it never decides the final action by itself. The
router decision order follows the implementation contract:

1. platform-confirmed completion -> close;
2. unsubmitted flag candidates -> verify;
3. duplicate (challenge, signature) intent -> handoff;
4. a current worker's command-stall callback -> handoff, or park if already
   handed off once;
5. no progress past the difficulty threshold -> handoff, or park if already
   handed off once;
6. positive progress near the threshold -> one extend;
7. context above 80 percent -> compress, or handoff if compression failed;
8. otherwise continue.
"""
from __future__ import annotations

from dataclasses import dataclass

from adapters.ctf.ctf_router.contracts import (
    ACTION_CLOSE, ACTION_CONTINUE, ACTION_EXTEND, ACTION_HANDOFF, ACTION_PARK,
    ACTION_VERIFY, EXTENSION_RATIO, MAX_BUDGET_EXTENSIONS, RouterDecision,
    expected_seconds_for,
)

CONTEXT_PRESSURE_RATIO = 0.80
EXTEND_NEAR_RATIO = 0.80
# Zero disables the fallback handoff. A solve run keeps the same worker until
# it finishes; only explicit signals (duplicate intent, context pressure, or a
# platform receipt) may move the challenge elsewhere.
NO_PROGRESS_CALL_LIMIT = 0


@dataclass(frozen=True, slots=True)
class StagnationSignals:
    challenge_code: str = ""
    worker_id: str = ""
    difficulty: str = "medium"
    flag_count: int = 1
    seconds_since_progress: float = 0.0
    consecutive_no_progress_calls: int = 0
    repeated_signature_count: int = 0
    duplicate_intent: bool = False
    context_ratio: float = 0.0
    score_delta: float = 0.0
    already_handoff: bool = False
    command_stalled: bool = False
    solved: bool = False
    pending_flags: int = 0
    progress_rate: float = 0.0
    budget_extensions: int = 0
    worker_reported_stuck: bool = False
    stuck: bool = False
    compression_failed: bool = False
    no_progress_call_limit: int = NO_PROGRESS_CALL_LIMIT
    threshold_seconds: float | None = None
    handoff_to: str | None = None
    lens: str | None = None

    @property
    def has_positive_progress(self) -> bool:
        return float(self.progress_rate) > 0.0 or float(self.score_delta) > 0.0


def threshold_for(difficulty: str, flag_count: int = 1) -> int:
    return expected_seconds_for(difficulty, flag_count)


def _decision(signals: StagnationSignals, action: str, reason: str, *,
              budget_seconds: int | None = None) -> RouterDecision:
    return RouterDecision(
        action=action, challenge_code=signals.challenge_code,
        worker_id=signals.worker_id, reason=reason,
        budget_seconds=budget_seconds, handoff_to=signals.handoff_to,
        lens=signals.lens)


def evaluate(signals: StagnationSignals) -> RouterDecision:
    if signals.solved:
        return _decision(signals, ACTION_CLOSE, "platform_confirmed_solved")
    if int(signals.pending_flags) > 0:
        return _decision(signals, ACTION_VERIFY, "pending_flag_verification")
    if signals.duplicate_intent:
        if signals.already_handoff:
            return _decision(
                signals, ACTION_PARK,
                "duplicate_intent_after_handoff")
        return _decision(signals, ACTION_HANDOFF, "duplicate_intent")
    if signals.command_stalled:
        if signals.already_handoff:
            return _decision(
                signals, ACTION_PARK,
                "command_stagnation_already_handed_off")
        return _decision(
            signals, ACTION_HANDOFF, "command_stagnation_handoff")

    threshold = float(signals.threshold_seconds
                      if signals.threshold_seconds is not None
                      else threshold_for(signals.difficulty, signals.flag_count))
    threshold = max(1.0, threshold)
    call_limit = int(signals.no_progress_call_limit)
    stalled = (call_limit > 0
               and int(signals.consecutive_no_progress_calls) >= call_limit)
    if stalled:
        reason = "stagnated_no_progress"
        if signals.worker_reported_stuck or signals.stuck:
            reason += "_worker_reported_stuck"
        if signals.already_handoff:
            return _decision(signals, ACTION_PARK, reason + "_already_handed_off")
        return _decision(signals, ACTION_HANDOFF, reason)

    near_threshold = float(signals.seconds_since_progress) >= (
        threshold * EXTEND_NEAR_RATIO)
    if (near_threshold and signals.has_positive_progress
            and int(signals.budget_extensions) < MAX_BUDGET_EXTENSIONS):
        extended = int(round(threshold * (1.0 + EXTENSION_RATIO)))
        return _decision(signals, ACTION_EXTEND, "positive_progress_near_threshold",
                         budget_seconds=extended)

    if float(signals.context_ratio) >= CONTEXT_PRESSURE_RATIO:
        if signals.compression_failed:
            return _decision(signals, ACTION_HANDOFF, "context_pressure_handoff")
        return _decision(signals, ACTION_CONTINUE, "context_pressure_compress")

    return _decision(signals, ACTION_CONTINUE, "within_budget")


# ``decide`` is the verb used by callers that treat this module as the judge.
decide = evaluate
Signals = StagnationSignals

__all__ = [
    "StagnationSignals", "Signals", "evaluate", "decide", "threshold_for",
    "CONTEXT_PRESSURE_RATIO", "EXTEND_NEAR_RATIO", "NO_PROGRESS_CALL_LIMIT",
]
