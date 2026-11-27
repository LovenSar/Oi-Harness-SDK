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

from oi_core.verifier import LocalVerifier, answer_error, select_verifier
from adapters.ctf.verifier import (
    CtfLocalVerifier,
    is_placeholder_flag,
    normalize_ctf_answer,
)
from .ctf import CTFModelAdapter  # noqa: F401  (compat re-export surface)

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
        """Rebuild per-question rejection caps from the durable tool ledger.

        平台侧作答预算（attempts_remaining）属于平台运行时字段，底座不再读取；
        这里只依据本地 ledger 里出现过的拒绝结果计数。
        """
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


def post_submission(*_args, **_kwargs) -> dict:
    """平台提交不由底座发起：端点、字段与凭据由模型按平台文档适配。"""
    return {"error": "the harness does not post platform submissions.",
            "not_started": True}


def submission_receipt_text(*_args, **_kwargs) -> str:
    """底座不再解释平台回执；模型自行读取 HTTP 状态与响应体。"""
    return ("Error: the harness does not interpret platform receipts. "
            "Submit through the platform endpoint and read its response yourself.")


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


def record_answer_text(question_id: str, decision, *, worker_mode: bool) -> str:
    if decision is not None and decision.status == "accepted":
        return (f"✅ CORRECT (local verifier) — accepted answer for {question_id!r} "
                "recorded; no platform submission is required.")
    if worker_mode:
        return (f"Recorded answer for {question_id!r}; "
                "it is kept in result.json for this run.")
    return f"Recorded answer for {question_id!r}."
