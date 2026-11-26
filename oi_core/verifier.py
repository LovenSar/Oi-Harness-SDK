"""Deterministic checks that do not trust the model's own success claim.

The kernel adjudicates answers against declared expectations: a local expected
value, a reproduction command, or a platform receipt.  Domain-specific answer
shapes belong in an adapter; this module only knows the contract.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from .contracts import DomainOutcome


def question_for(task: dict, question_id: str) -> dict | None:
    questions = task.get("questions") if isinstance(task.get("questions"), list) else []
    return next((item for item in questions
                 if isinstance(item, dict) and str(item.get("id")) == str(question_id)), None)


def task_defines_questions(task: Mapping[str, Any]) -> bool:
    """任务是否携带可绑定的问题定义。

    平台型题目（TSecBench 的列表接口）只给 unique_code、flag_count，不返回
    questions；答案按题目整体提交，没有可绑定的 question_id。空列表、None
    与不含 id 的脏条目都视为没有定义。
    """
    questions = task.get("questions") if isinstance(task, Mapping) else None
    if not isinstance(questions, list):
        return False
    return any(isinstance(item, Mapping) and str(item.get("id") or "").strip()
               for item in questions)


def _multi_values(answer) -> list[str]:
    if isinstance(answer, (list, tuple)):
        values = [str(item) for item in answer]
    elif isinstance(answer, str):
        text = answer.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                values = [str(item) for item in parsed]
            else:
                values = re.split(r"[,;|]", text)
        else:
            values = re.split(r"[,;|]", text)
    else:
        return []
    cleaned = []
    for value in values:
        cleaned_value = value.strip().strip("[]\"'").strip()
        if cleaned_value:
            cleaned.append(cleaned_value)
    return cleaned


def normalize_answer(task: dict, question_id: str, answer):
    """Return the value the platform expects, or the input unchanged."""
    question = question_for(task, question_id)
    if not isinstance(question, dict):
        return answer
    mode = str(question.get("mode") or "")
    choices = question.get("choices")
    if mode != "multi_select" and not isinstance(answer, (list, tuple)):
        return answer.strip() if isinstance(answer, str) else answer
    if not isinstance(choices, list) or not choices:
        return answer
    canonical = {str(choice).lower(): str(choice) for choice in choices}
    selected = []
    for value in _multi_values(answer):
        chosen = canonical.get(value.lower())
        if chosen is not None and chosen not in selected:
            selected.append(chosen)
    return selected


SUBMISSION_KEYS = ("flag", "answer", "answers", "value", "text")


def submission_value(call: Mapping[str, Any]) -> str | list[str]:
    """Accept the answer under any of the names the model tends to use."""
    if not isinstance(call, Mapping):
        return ""
    for key in SUBMISSION_KEYS:
        value = call.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)):
            items = [item.strip() for item in value
                     if isinstance(item, str) and item.strip()]
            if items:
                return items
    return ""


def answer_error(task: dict, question_id: str, answer, *,
                 placeholder_check: Callable[[str], bool] | None = None,
                 placeholder_message: str = "Error: placeholder answer rejected.",
                 ) -> str | None:
    """Validate one answer against the question it answers.

    ``placeholder_check`` is the domain's own test for a value that looks like
    an answer but is not one — a sample flag, a template id.  The kernel does
    not know what a placeholder looks like in any domain.
    """
    question = question_for(task, question_id)
    if not isinstance(question, dict):
        if not task_defines_questions(task):
            # 无问题定义的题目：答案归属整道题，只做通用形状与占位值校验。
            if not isinstance(answer, str) or not answer.strip():
                return "Error: answer must be non-empty text"
            if placeholder_check is not None and placeholder_check(answer):
                return placeholder_message
            return None
        return f"Error: question_id {question_id!r} is not in the task."
    mode = str(question.get("mode") or "")
    choices = question.get("choices")
    if mode == "multi_select" or isinstance(answer, (list, tuple)):
        if not isinstance(choices, list) or not choices:
            return "Error: multi-select question has no choices to validate against."
        selected = _multi_values(answer)
        if not selected:
            return ("Error: multi-select answer must be a non-empty list of "
                    f"choices from {choices}.")
        known = {str(choice).lower() for choice in choices}
        unknown = [value for value in selected if value.lower() not in known]
        if unknown:
            return (f"Error: {question_id!r} expects a list of choices from {choices}; "
                    f"got unknown values {unknown}.")
        return None
    if not isinstance(answer, str) or not answer.strip():
        return "Error: answer must be non-empty text"
    if isinstance(choices, list) and choices and answer not in choices:
        return f"Error: {question_id!r} expects one of {choices}; got {answer!r}."
    if placeholder_check is not None and placeholder_check(answer):
        return placeholder_message
    return None


DECISION_STATUSES = frozenset({
    "accepted", "rejected", "needs_review", "not_evaluated",
})

# Verifier statuses are the DomainOutcome statuses; this table only gives the
# human-facing completion label used by reports and the migration checklist.
COMPLETION_LABELS = {
    "accepted": "completed",
    "rejected": "unfinished",
    "not_evaluated": "undetermined",
    "needs_review": "needs_review",
}


def completion_label(status: str) -> str:
    if status not in COMPLETION_LABELS:
        raise ValueError(f"unsupported verifier completion status {status!r}")
    return COMPLETION_LABELS[status]


@dataclass(frozen=True)
class VerifierDecision:
    """A verifier verdict; fields map one-to-one onto DomainOutcome."""

    status: str
    authority: str = "automated_check"
    evidence_refs: tuple[str, ...] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        if self.status not in DECISION_STATUSES:
            raise ValueError("unsupported verifier decision status")
        if not isinstance(self.authority, str) or not self.authority.strip():
            raise ValueError("verifier authority must be non-empty text")
        if not isinstance(self.evidence_refs, tuple) or any(
                not isinstance(item, str) or not item.strip()
                for item in self.evidence_refs):
            raise ValueError("verifier evidence references must be non-empty text")
        if self.reason is not None and not isinstance(self.reason, str):
            raise ValueError("verifier reason must be text")

    def to_outcome(self, domain: str, task_id: str) -> DomainOutcome:
        return DomainOutcome(
            domain=domain, task_id=task_id, status=self.status,
            authority=self.authority, evidence_refs=self.evidence_refs,
            reason=self.reason or "")


def _local_expected(task: Mapping[str, Any], question_id: str,
                    work_dir: Path | str | None) -> Any:
    question = question_for(dict(task), question_id)
    if not isinstance(question, Mapping):
        return None
    for key in ("expected_answer", "expected"):
        if key in question:
            return question[key]
    if work_dir is None:
        return None
    expected_path = Path(work_dir) / "expected.txt"
    if not expected_path.is_file():
        return None
    questions = task.get("questions")
    if isinstance(questions, list) and len(questions) > 1:
        first_id = questions[0].get("id") if isinstance(questions[0], Mapping) else None
        if str(question_id) != str(first_id):
            return None
    try:
        return expected_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _answers_match(task: Mapping[str, Any], question_id: str,
                   expected: Any, answer: Any) -> bool:
    question = question_for(dict(task), question_id) or {}
    mode = str(question.get("mode") or "")
    if mode == "multi_select" or isinstance(answer, (list, tuple)):
        return sorted(_multi_values(expected)) == sorted(_multi_values(answer))
    if isinstance(expected, (list, tuple)):
        return False
    expected_text = str(expected).strip()
    answer_text = answer.strip() if isinstance(answer, str) else str(answer)
    return expected_text == answer_text


class Verifier(Protocol):
    """Bind a task at construction, then adjudicate one answer at a time.

    The returned decision carries exactly the adjudication fields of
    ``DomainOutcome``: status, authority, evidence_refs, reason.
    """

    def verify(self, question_id: str, answer: Any, *,
               evidence_refs: Sequence[str] = ()) -> VerifierDecision:
        ...


class LocalVerifier:
    """Adjudicate a question against a locally declared expected answer."""

    def __init__(self, task: Mapping[str, Any], *, work_dir: Path | str | None = None):
        if not isinstance(task, Mapping):
            raise ValueError("local verifier requires a task object")
        self.task = dict(task)
        self.work_dir = work_dir

    def verify(self, question_id: str, answer: Any, *,
               evidence_refs: Sequence[str] = ()) -> VerifierDecision:
        expected = _local_expected(self.task, question_id, self.work_dir)
        if expected is None:
            return VerifierDecision(
                "not_evaluated",
                reason=f"no local expected answer for question {question_id!r}")
        refs = tuple(evidence_refs) + (f"local-expected:{question_id}",)
        if _answers_match(self.task, question_id, expected, answer):
            return VerifierDecision("accepted", evidence_refs=refs)
        return VerifierDecision(
            "rejected", evidence_refs=refs,
            reason=f"answer for {question_id!r} does not match the local expected value")


class ReproductionVerifier:
    """Execute a declared reproduction command and compare its stdout.

    Constraints are explicit: the command timeout, the stdout encoding, and the
    working directory all come from the question spec or the constructor.
    """

    def __init__(self, task: Mapping[str, Any], *, runner, work_dir: Path | str | None = None,
                 timeout: float = 60.0, encoding: str = "utf-8"):
        if not isinstance(task, Mapping):
            raise ValueError("reproduction verifier requires a task object")
        if not callable(runner):
            raise ValueError("reproduction verifier requires a runner callable")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            raise ValueError("reproduction timeout must be a positive number")
        if not isinstance(encoding, str) or not encoding.strip():
            raise ValueError("reproduction encoding must be non-empty text")
        self.task = dict(task)
        self.runner = runner
        self.work_dir = work_dir
        self.timeout = float(timeout)
        self.encoding = encoding

    def verify(self, question_id: str, answer: Any, *,
               evidence_refs: Sequence[str] = ()) -> VerifierDecision:
        question = question_for(self.task, question_id) or {}
        spec = question.get("reproduce")
        if not isinstance(spec, Mapping):
            return VerifierDecision(
                "not_evaluated",
                reason=f"no reproduction spec for question {question_id!r}")
        command = spec.get("command")
        expected_output = spec.get("expected_output")
        if not isinstance(command, str) or not command.strip():
            return VerifierDecision("not_evaluated", reason="reproduction command is empty")
        if expected_output is None:
            return VerifierDecision("not_evaluated", reason="reproduction expected output is absent")
        try:
            completed = self.runner(command, cwd=self.work_dir, timeout=self.timeout,
                                    encoding=self.encoding)
        except TimeoutError:
            return VerifierDecision(
                "needs_review",
                reason=f"reproduction timed out after {self.timeout:g}s")
        returncode = getattr(completed, "returncode", None)
        stdout = getattr(completed, "stdout", None)
        if returncode is None or stdout is None:
            raise ValueError("reproduction runner must return returncode and stdout")
        refs = tuple(evidence_refs) + (f"reproduction:{question_id}",)
        observed = str(stdout).replace("\r\n", "\n").strip()
        expected = str(expected_output).replace("\r\n", "\n").strip()
        if returncode != 0:
            return VerifierDecision(
                "rejected", evidence_refs=refs,
                reason=f"reproduction exited with code {returncode}")
        if observed == expected:
            return VerifierDecision("accepted", evidence_refs=refs)
        return VerifierDecision("rejected", evidence_refs=refs,
                                reason="reproduction output differs from the expected output")


VERIFIER_KINDS = frozenset({"platform", "local", "reproduction"})


def select_verifier(task: Mapping[str, Any], *, platform_available: bool,
                    platform_factory=None, work_dir: Path | str | None = None,
                    reproduction_runner=None,
                    reproduction_timeout: float = 60.0
                    ) -> tuple[Any | None, str]:
    """Pick one verifier, or return None with the explicit blocking reason."""
    if not isinstance(task, Mapping):
        return None, "task is not an object"
    explicit = str(task.get("verifier") or "").strip().lower()
    if explicit and explicit not in VERIFIER_KINDS:
        return None, f"unknown verifier kind {explicit!r}"
    questions = [item for item in (task.get("questions") or [])
                 if isinstance(item, Mapping)]
    local_possible = any(
        _local_expected(task, str(item.get("id")), work_dir) is not None
        for item in questions if item.get("id"))
    reproduce_possible = any(isinstance(item.get("reproduce"), Mapping)
                             for item in questions)
    require_platform = bool(task.get("require_platform_receipt"))
    if explicit == "platform" or (not explicit and require_platform):
        if not platform_available or platform_factory is None:
            return None, ("platform receipt is required but no platform submission "
                          "is available")
        return platform_factory(task), ""
    if explicit == "local" or (not explicit and local_possible):
        if not local_possible:
            return None, "local verifier selected but the task has no local expected answer"
        return LocalVerifier(task, work_dir=work_dir), ""
    if explicit == "reproduction" or (not explicit and reproduce_possible):
        if not reproduce_possible:
            return None, "reproduction verifier selected but no question declares one"
        if reproduction_runner is None:
            return None, "reproduction verifier requires a runner"
        return ReproductionVerifier(task, runner=reproduction_runner,
                                    work_dir=work_dir,
                                    timeout=reproduction_timeout), ""
    return None, "no verifier is configured for this task"
