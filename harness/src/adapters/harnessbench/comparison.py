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
    # Ordered (task ID, prompt digest, initial files digest) from earlier sealed starts.
    preceding: tuple[tuple[str, str, str], ...] = ()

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
        if "outcome" in self.run and self.run["outcome"] != "completed":
            return False
        if self.start.get("side") == "cherry" and "facts" in self.run:
            facts = self.run["facts"]
            if not isinstance(facts, (tuple, list)) or "placed" not in facts:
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


def _exclusion(oi: Trial, other: Trial, client: str) -> str:
    for side, trial in (("oi", oi), (client, other)):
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
        a, b = oi.start[key], other.start[key]
        if not _same(a, b):
            return "different_" + key
    if (oi.receipt_verified is None) != (other.receipt_verified is None):
        return "trace"
    if oi.artifact is None or other.artifact is None:
        return "ungraded"
    for key in ("judge_sha", "control_sha"):
        if oi.grade[key] != other.grade[key]:
            return "different_" + key
    return ""


@dataclass(frozen=True)
class Pair:
    oi: Trial
    cc: Trial

    @property
    def exclusion(self) -> str:
        return _exclusion(self.oi, self.cc, "cc")

    @property
    def comparable(self) -> bool:
        return not self.exclusion


_ENGINE = ("engine_sha", "sdk_sha", "bridge_sha")
_SESSION = ("initial_workspace", "sequence")


@dataclass(frozen=True)
class Trio:
    """Compare OI with direct SDK and wrapped SDK, retaining a single engine baseline."""
    oi: Trial
    cc: Trial
    cherry: Trial

    @property
    def exclusion(self) -> str:
        reason = _exclusion(self.oi, self.cc, "cc") or _exclusion(self.oi, self.cherry, "cherry")
        if reason:
            return reason
        if self.oi.receipt_verified is not True:
            return "trace"
        # In a shared workspace the same task can see different prior context.
        members = (self.oi, self.cc, self.cherry)
        starts = [t.start for t in members]
        if any(k in s for s in starts for k in _SESSION) or any(t.preceding for t in members):
            for s in starts:
                if (not _digest(s.get("initial_workspace")) or type(s.get("sequence")) is not int
                        or s["sequence"] < 1):
                    return "missing_session"
            for key in _SESSION:
                if any(s[key] != starts[0][key] for s in starts[1:]):
                    return "different_" + key
            for trial in members:
                history = trial.preceding
                if not isinstance(history, tuple) or len(history) != trial.start["sequence"] - 1:
                    return "missing_history"
                if any(not isinstance(row, tuple) or len(row) != 3
                       or not isinstance(row[0], str) or not row[0].strip()
                       or not _digest(row[1]) or not _digest(row[2]) for row in history):
                    return "missing_history"
                if history != self.oi.preceding:
                    return "different_history"
        for key in _ENGINE:
            a, b = self.cc.start.get(key), self.cherry.start.get(key)
            if not _digest(a) or not _digest(b):
                return "missing_digest"
            if a != b:
                return "different_" + key
        if not _digest(self.cherry.start.get("runtime_sha")):
            return "missing_digest"
        return ""

    @property
    def comparable(self) -> bool:
        return not self.exclusion


def stable_completion(rounds: list[Pair | Trio], side: str, *, expected: tuple[str, ...]) -> bool | None:
    """All predeclared repeats must be comparable, distinct and clean."""
    if (side not in ("oi", "cc", "cherry") or not isinstance(expected, tuple) or len(expected) < 2
            or any(not isinstance(x, str) or not x.strip() for x in expected)
            or len(set(expected)) != len(expected)):
        raise ValueError("Expected one client and at least two repeats")
    if len(rounds) != len(expected) or not all(p.comparable for p in rounds):
        return None
    if {p.oi.start["batch"] for p in rounds} != set(expected):
        return None
    triple = isinstance(rounds[0], Trio)
    if (side == "cherry" and not triple) or any(isinstance(p, Trio) != triple for p in rounds):
        return None
    first = rounds[0].oi
    for pair in rounds[1:]:
        if any(not _same(pair.oi.start[k], first.start[k]) for k in _INPUTS if k != "batch"):
            return None
        if any(pair.oi.grade[k] != first.grade[k] for k in ("judge_sha", "control_sha")):
            return None
        if isinstance(pair, Trio):
            if any(pair.cherry.start[k] != rounds[0].cherry.start[k] for k in (*_ENGINE, "runtime_sha")):
                return None
            if any(pair.oi.start.get(k) != first.start.get(k) for k in _SESSION):
                return None
            if pair.oi.preceding != first.preceding:
                return None
        if pair.oi.receipt_verified is not first.receipt_verified:
            return None
    return all(getattr(p, side).clean for p in rounds)
