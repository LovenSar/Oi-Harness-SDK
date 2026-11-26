"""CTF submission mechanics: transport retry, per-run counters, and adjudication.

The champion tool keeps only orchestration and wording; this module owns the
testable pieces so the platform and local verifiers share one submission path.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from oi_core.verifier import answer_error, normalize_answer, select_verifier
from adapters.ctf.verifier import is_placeholder_flag
from .ctf import receipt_is_correct

_RATE_LIMIT = re.compile(r"(?:HTTP Error 429\b|\b429\s+Too Many Requests\b)", re.IGNORECASE)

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


def is_rate_limited(response: Any) -> bool:
    if not isinstance(response, Mapping):
        return False
    status = response.get("status_code", response.get("status"))
    return bool(status == 429 or str(status) == "429"
                or _RATE_LIMIT.search(str(response.get("error", ""))))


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
        """Rebuild per-question rejection caps from the durable tool ledger."""
        self.reset()
        questions = task.get("questions", [])
        if not isinstance(questions, list):
            questions = []
        self.exhausted.update(
            str(question.get("id")) for question in questions
            if isinstance(question, Mapping) and question.get("id")
            and question.get("attempts_remaining") == 0)
        default_question = next((str(question.get("id")) for question in questions
                                 if isinstance(question, Mapping) and question.get("id")), "flag")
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


def post_submission(post, *, instance_id: str, question_id: str, answer: Any,
                    cancel_event=None, deadline: float | None = None,
                    timeout: float = 30, attempts: int = 3,
                    retry_base_delay: float = 4.0,
                    max_retry_delay: float | None = None,
                    sleep=time.sleep, monotonic=time.monotonic) -> dict:
    """POST one answer with bounded 429 retries; never retry an unknown outcome."""
    response: dict = {}
    for attempt in range(attempts):
        if cancel_event is not None and cancel_event.is_set():
            return {"error": "submission not started because the run was cancelled.",
                    "not_started": True}
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                return {"error": "submission not started because the run deadline expired.",
                        "not_started": True}
            timeout = min(timeout, remaining)
        response = post("POST", "/api/v1/submissions",
                        {"instance_id": instance_id, "question_id": question_id,
                         "answer": answer}, timeout=timeout)
        rate_limited = is_rate_limited(response)
        if rate_limited and attempt < attempts - 1:
            retry_after = (response.get("retry_after")
                           if isinstance(response, Mapping) else None)
            if (type(retry_after) in (int, float) and max_retry_delay is not None
                    and retry_after > max_retry_delay):
                break
            delay = (retry_after if type(retry_after) in (int, float) and retry_after >= 0
                     else retry_base_delay * (attempt + 1))
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                delay = min(delay, remaining)
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    break
            elif delay > 0:
                sleep(delay)
            continue
        break
    return response


def submission_receipt_text(receipt: Any, question_id: str,
                            state: SubmissionState) -> str:
    """Format the tool text and update the per-run counters."""
    ok = receipt_is_correct(receipt)
    if isinstance(receipt, Mapping) and receipt.get("error"):
        detail = json.dumps(receipt, ensure_ascii=False)[:200]
        if receipt.get("not_started"):
            return f"Error: submission not started — {detail}"
        if is_rate_limited(receipt):
            return f"Error: submission rejected by rate limit — {detail}"
        return f"Error: submission outcome unknown — {detail}"
    if not ok and isinstance(receipt, Mapping):
        if receipt.get("attempts_remaining") == 0:
            state.mark_exhausted(question_id)
        if "error" not in receipt and state.record_rejection(question_id):
            return (f"❌ WRONG — {state.max_rejections} rejected attempts for "
                    f"{question_id!r}; stop submitting. Record the best answer in result.json.")
    return f"{'✅ CORRECT' if ok else '❌ WRONG'} — {json.dumps(receipt, ensure_ascii=False)[:200]}"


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
    normalized = normalize_answer(dict(task), question_id, answer)
    if verifier is None:
        return normalized, None, None
    decision = verifier.verify(question_id, normalized)
    if decision.status == "rejected":
        return normalized, decision, "Error: " + (decision.reason or "answer rejected")
    return normalized, decision, None


def local_answer_verifier(task: Mapping[str, Any], work_dir=None):
    """Select a local/reproduction verifier only; never call the platform here."""
    verifier, _reason = select_verifier(task, platform_available=False,
                                        work_dir=work_dir)
    return verifier


def record_answer_text(question_id: str, decision, *, worker_mode: bool) -> str:
    if decision is not None and decision.status == "accepted":
        return (f"✅ CORRECT (local verifier) — accepted answer for {question_id!r} "
                "recorded; no platform submission is required.")
    if worker_mode:
        return (f"Recorded answer for {question_id!r}; "
                "the Router verifies and submits it now.")
    return f"Recorded answer for {question_id!r}."
