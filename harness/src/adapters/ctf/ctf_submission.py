"""CTF candidate validation, local adjudication, and worker-facing wording.

Platform submission is performed by the Worker from the platform documentation;
this module does not implement a platform transport.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from oi_core.verifier import LocalVerifier, answer_error, select_verifier
from adapters.ctf.verifier import (
    CtfLocalVerifier,
    is_placeholder_flag,
    normalize_ctf_answer,
)
from adapters.ctf.provider import CTFModelAdapter  # noqa: F401  (compat re-export surface)

DEFAULT_MAX_REJECTIONS = 3
_UNLIMITED = {"", "0", "none", "off", "unlimited"}


def submission_rejection_limit(task: Mapping[str, Any], *, environ=None) -> int | None:
    """Resolve the per-question rejection cap; None means unlimited.

    Platform runs keep the default of 3. Local tasks may switch the cap off via
    task.submission.max_rejections = 0/null or CHAMPION_MAX_SUBMISSION_REJECTIONS.
    """
    env = os.environ if environ is None else environ
    configured = env.get("CHAMPION_MAX_SUBMISSION_REJECTIONS")
    if configured in (None, ""):
        policy = task.get("submission", {}) if isinstance(task, Mapping) else {}
        configured = (policy.get("max_rejections", DEFAULT_MAX_REJECTIONS)
                      if isinstance(policy, Mapping) else DEFAULT_MAX_REJECTIONS)
    if configured is None:
        return None
    if isinstance(configured, bool):
        raise ValueError("max_rejections must be a positive integer or 0/null")
    if isinstance(configured, str) and configured.strip().lower() in _UNLIMITED:
        return None
    if configured == 0:
        return None
    try:
        value = int(configured)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_rejections must be a positive integer or 0/null") from exc
    if value < 1:
        raise ValueError("max_rejections must be a positive integer or 0/null")
    return value


@dataclass
class SubmissionState:
    """Per-run rejection counters; never shared across concurrent runs."""

    max_rejections: int | None = DEFAULT_MAX_REJECTIONS
    attempt_counts: dict[str, int] = field(default_factory=dict)
    exhausted: set[str] = field(default_factory=set)

    @classmethod
    def for_task(cls, task: Mapping[str, Any], *, environ=None) -> "SubmissionState":
        return cls(max_rejections=submission_rejection_limit(task, environ=environ))

    def can_submit(self, question_id: str) -> bool:
        return question_id not in self.exhausted

    def mark_exhausted(self, question_id: str) -> None:
        self.exhausted.add(question_id)

    def record_rejection(self, question_id: str) -> bool:
        self.attempt_counts[question_id] = self.attempt_counts.get(question_id, 0) + 1
        if (self.max_rejections is not None
                and self.attempt_counts[question_id] >= self.max_rejections):
            self.exhausted.add(question_id)
            return True
        return False

    def reset(self) -> None:
        self.attempt_counts.clear()
        self.exhausted.clear()

    def restore(self, task: Mapping[str, Any], invocations: Sequence[Mapping[str, Any]]) -> None:
        """Rebuild local rejection caps from the durable tool ledger."""
        self.reset()
        default_question = "flag"
        for invocation in invocations:
            if invocation.get("name") != "submit_flag":
                continue
            result = invocation.get("result") or {}
            if not str(result.get("output") or "").startswith("❌ WRONG"):
                continue
            arguments = invocation.get("arguments") or {}
            question_id = arguments.get("question_id")
            question_id = (question_id.strip() if isinstance(question_id, str)
                           and question_id.strip() else default_question)
            self.record_rejection(question_id)


def adjudicate_answer(task: Mapping[str, Any], question_id: str, answer: Any, *,
                      verifier=None) -> tuple[Any, Any, str | None]:
    """Validate, normalize, then let the verifier adjudicate the candidate."""
    error = answer_error(
        dict(task), question_id, answer,
        placeholder_check=is_placeholder_flag,
        placeholder_message="Error: placeholder flag rejected; "
                            "obtain the target's real flag.")
    if error:
        return answer, None, error
    normalized = normalize_ctf_answer(dict(task), question_id, answer)
    if verifier is None:
        return normalized, None, None
    decision = verifier.verify(question_id, normalized)
    if decision.status == "rejected":
        return normalized, decision, "Error: " + (decision.reason or "answer rejected")
    return normalized, decision, None


def local_answer_verifier(task: Mapping[str, Any], work_dir=None):
    """Select a local/reproduction verifier only; never call the platform here.

    内核本地判题器只做标量比较；CTF 多选答案需要集合比较，这里把本地
    结果换成 CTF 判题器，reproduction 判题器保持内核实现。
    """
    verifier, _reason = select_verifier(task, platform_available=False,
                                        work_dir=work_dir)
    if isinstance(verifier, LocalVerifier) and not isinstance(verifier, CtfLocalVerifier):
        return CtfLocalVerifier(task, work_dir=work_dir)
    return verifier


def record_answer_text(question_id: str, decision, *, worker_mode: bool,
                       platform_authorized: bool = False) -> str:
    if worker_mode and platform_authorized:
        return (f"Recorded candidate for {question_id!r}; it is kept in "
                "result.json as local evidence only. The platform has not "
                "accepted it.")
    if decision is not None and decision.status == "accepted":
        return (f"✅ CORRECT (local verifier) — accepted answer for {question_id!r} "
                "recorded; no platform submission is required.")
    if worker_mode:
        return (f"Recorded answer for {question_id!r}; it is kept in "
                "result.json for this run.")
    return f"Recorded answer for {question_id!r}."
