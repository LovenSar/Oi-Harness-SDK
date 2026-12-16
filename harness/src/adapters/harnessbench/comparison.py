"""Fail-closed pairing and scoring of local programming benchmark records.

Only the runner decides when to launch another request. A missing grade is
unknown. A provider rejection cannot become a solved task via a stale grade.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

_DIGEST = re.compile("[0-9a-f]{64}")
_SERVICE_ERRORS = {"rate_limit", "rate_limited", "rate_limit_error", "too_many_requests",
                   "insufficient", "insufficient_quota", "billing", "overloaded", "429"}
_INPUTS = ("id", "batch", "gw", "model", "prompt_sha", "input_sha", "reseed",
           "turn_limit", "call_limit", "task_timeout")


def _digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _same(a: Any, b: Any) -> bool:
    return type(a) is type(b) and a == b


@dataclass(frozen=True)
class Trial:
    start: Mapping[str, Any]
    run: Mapping[str, Any]
    grade: Mapping[str, Any] | None
    # Historical CLI summaries have no SDK receipt. Do not invent one.
    receipt_verified: bool | None = None

    @property
    def service_failure(self) -> bool:
        cause = self.run.get("cause")
        status = self.run.get("api_status")
        if isinstance(cause, str):
            cause = re.sub("[- ]+", "_", cause.strip().casefold())
        return ((isinstance(cause, str) and cause in _SERVICE_ERRORS)
                or status in (401, 402, 403, 429, "401", "402", "403", "429")
                or self.run.get("status") == "model_error")

    @property
    def normal_exit(self) -> bool:
        if self.service_failure or self.run.get("is_error", False) is not False:
            return False
        code = self.run.get("rc")
        if code is not None and (type(code) is not int or code != 0):
            return False
        # Some CLI results have subtype success, is_error true and exit 1.
        return self.run.get("status") == "completed" or (
            self.run.get("status") == "success" and code == 0)

    @property
    def artifact(self) -> bool | None:
        grade = self.grade
        if self.service_failure or not grade or grade.get("environment") is not False:
            return None
        value = grade.get("passed")
        if type(value) is not bool:
            return None
        if not all(_digest(grade.get(k)) for k in ("judge_sha", "control_sha", "artifact_sha")):
            return None
        return value

    @property
    def clean(self) -> bool | None:
        passed = self.artifact
        status = self.run.get("status")
        if passed is None or not isinstance(status, str) or not status.strip():
            return None
        return passed and self.normal_exit

    def invalid_evidence(self) -> bool:
        recorded = self.run.get("verified")
        if "verified" in self.run:
            return recorded is not True or self.receipt_verified is not True
        return self.receipt_verified is not None


@dataclass(frozen=True)
class Pair:
    oi: Trial
    cc: Trial

    @property
    def exclusion(self) -> str:
        for side, trial in (("oi", self.oi), ("cc", self.cc)):
            start = trial.start
            if start.get("side") != side:
                return "client"
            if trial.service_failure:
                return "service"
            status = trial.run.get("status")
            if not isinstance(status, str) or not status.strip():
                return "missing_status"
            if not all(k in start for k in _INPUTS):
                return "missing_input"
            if not all(isinstance(start[k], str) and start[k].strip()
                       for k in ("id", "batch", "gw", "model")):
                return "missing_input"
            if not all(_digest(start[k]) for k in ("prompt_sha", "input_sha")):
                return "missing_digest"
            if trial.run.get("model") != [start["model"]]:
                return "model"
            if trial.invalid_evidence():
                return "trace"
        for key in _INPUTS:
            a, b = self.oi.start[key], self.cc.start[key]
            if not _same(a, b):
                return "different_" + key
        if (self.oi.receipt_verified is None) != (self.cc.receipt_verified is None):
            return "trace"
        if self.oi.artifact is None or self.cc.artifact is None:
            return "ungraded"
        for key in ("judge_sha", "control_sha"):
            if self.oi.grade[key] != self.cc.grade[key]:
                return "different_" + key
        return ""

    @property
    def comparable(self) -> bool:
        return not self.exclusion


def stable_completion(rounds: list[Pair], side: str, *, expected: tuple[str, ...]) -> bool | None:
    """All predeclared repeats must be comparable, distinct and clean."""
    if (side not in ("oi", "cc") or not isinstance(expected, tuple) or len(expected) < 2
            or any(not isinstance(x, str) or not x.strip() for x in expected)
            or len(set(expected)) != len(expected)):
        raise ValueError("Expected one client and at least two repeats")
    if len(rounds) != len(expected) or not all(p.comparable for p in rounds):
        return None
    if {p.oi.start["batch"] for p in rounds} != set(expected):
        return None
    first = rounds[0].oi
    for pair in rounds[1:]:
        if any(not _same(pair.oi.start[k], first.start[k]) for k in _INPUTS if k != "batch"):
            return None
        if any(pair.oi.grade[k] != first.grade[k] for k in ("judge_sha", "control_sha")):
            return None
        if pair.oi.receipt_verified is not first.receipt_verified:
            return None
    return all(getattr(p, side).clean for p in rounds)
