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


def _same_task(a: Trial, b: Trial) -> bool:
    """After pairing all clients, compare the task and judge independently of its position."""
    return (all(_same(a.start[k], b.start[k]) for k in _INPUTS if k not in ("batch", "prompt_sha"))
            and all(a.grade[k] == b.grade[k] for k in ("judge_sha", "control_sha")))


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
        if not _same_task(pair.oi, first) or not _same(pair.oi.start["prompt_sha"], first.start["prompt_sha"]):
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


def _stage_evidence(item: Trial, first: Trial, inputs: set[str]) -> bool:
    """Match session and SDK delivery identities already checked against the owner's archive."""
    start, run = item.start, item.run
    edits = run.get("other_project_edits")
    if (start.get("pristine") is not True or run.get("same_session") is not True
            or run.get("archive_verified") is not True
            or not _digest(run.get("session_digest"))
            or run["session_digest"] != first.run.get("session_digest")
            or type(edits) is not int or edits < 0 or not _digest(run.get("end_product"))
            or item.grade is None or not _digest(item.grade.get("final_product"))):
        return False
    if start["side"] == "oi":
        return True
    uid = start.get("input_id")
    if (not _digest(uid) or uid in inputs or not isinstance(run.get("outcome"), str)
            or not run["outcome"].strip()):
        return False
    if start["side"] == "cherry" and not isinstance(run.get("facts"), (list, tuple)):
        return False
    inputs.add(uid)
    return True


def _intact_stage(target: Trial) -> bool:
    """Check execution and retention after the stage evidence has been validated."""
    return (target.normal_exit and target.run["other_project_edits"] == 0
            and target.run["end_product"] == target.grade["final_product"])


def _passed_stage(target: Trial) -> bool:
    return target.artifact is True and _intact_stage(target)


def session_completion(stages: list[Trio], side: str, *, expected: tuple[str, ...]) -> bool | None:
    """Score a complete ordered session, separately from repeatability of a single task.

    A split session, missing archive or incomparable input invalidates the comparison.
    Observed wrong answers, cross-project edits and later overwrites fail only their owner.
    """
    clients = ("oi", "cc", "cherry")
    if (side not in clients or not isinstance(expected, tuple) or len(expected) < 2
            or not all(isinstance(k, str) and k.strip() for k in expected)):
        raise ValueError("Expected one client and an ordered sequence of tasks")
    if len(stages) != len(expected):
        return None
    history = []
    inputs = {key: set() for key in clients}
    passed = True
    for index, (task, stage) in enumerate(zip(expected, stages), 1):
        if not isinstance(stage, Trio) or not stage.comparable:
            return None
        start = stage.oi.start
        if (start.get("sequence") != index or start["id"] != task
                or stage.oi.preceding != tuple(history)):
            return None
        for key in ("batch", "initial_workspace", "model", "gw", *_ENGINE, "runtime_sha"):
            if stage.cherry.start[key] != stages[0].cherry.start[key]:
                return None
        for key in clients:
            member = getattr(stage, key)
            if not _stage_evidence(member, getattr(stages[0], key), inputs[key]):
                return None
        if not _passed_stage(getattr(stage, side)):
            passed = False
        history.append((task, start["prompt_sha"], start["input_sha"]))
    if len({getattr(stages[0], k).run["session_digest"] for k in clients}) != len(clients):
        return None
    return passed


def _independent_runs(sessions: list[list[Trio]]) -> bool:
    """Check owner and profile identities across already validated sessions."""
    profiles: dict[str, str] = {}
    owners: set[str] = set()
    runs: set[str] = set()
    for stages in sessions:
        for client in ("cc", "cherry"):
            owner = getattr(stages[0], client).run["session_digest"]
            if owner in owners:
                return False
            owners.add(owner)
        for stage in stages:
            run_id = stage.oi.run.get("run_digest")
            if not _digest(run_id) or run_id in runs:
                return False
            runs.add(run_id)
            for client in ("oi", "cc", "cherry"):
                profile = getattr(stage, client).run.get("profile_sha")
                if not _digest(profile) or profile != profiles.setdefault(client, profile):
                    return False
    return True


def stable_session_completion(sessions: list[list[Trio]], side: str, *,
                              expected: tuple[str, ...], batches: tuple[str, ...]) -> bool | None:
    """Require independent, intact sessions AND comparable repeats at each position.

    The host supplies profile digests computed from the actual build and settings,
    and OI run digests checked against the journal. Local session labels may repeat.
    Incomplete evidence takes precedence over an observed task failure.
    """
    if (not isinstance(batches, tuple) or len(batches) < 2
            or not all(isinstance(k, str) and k.strip() for k in batches)
            or len(set(batches)) != len(batches)):
        raise ValueError("Expected distinct session batches")
    if len(sessions) != len(batches):
        return None
    outcomes = [session_completion(stages, side, expected=expected) for stages in sessions]
    if None in outcomes or not _independent_runs(sessions):
        return None
    passed = all(outcomes)
    for repeats in zip(*sessions, strict=True):
        result = stable_completion(list(repeats), side, expected=batches)
        if result is None:
            return None
        passed = passed and result
    return passed


def session_order_results(sessions: list[list[Trio]], side: str, *,
                          orders: Mapping[str, tuple[str, ...]],
                          prompts: Mapping[tuple[str, int], str]) -> dict[str, tuple[bool, ...]] | None:
    """Match tasks across distinct planned orders without treating their histories as identical.

    The host derives prompts[(task, one-based position)] from the same frozen source
    and wrapper before dispatch. Return each task's outcomes in declared batch order.
    """
    if (side not in ("oi", "cc", "cherry") or not isinstance(orders, Mapping) or len(orders) < 2
            or any(not isinstance(b, str) or not b.strip() or not isinstance(ids, tuple)
                   or len(ids) < 2 or not all(isinstance(k, str) and k.strip() for k in ids)
                   or len(set(ids)) != len(ids) for b, ids in orders.items())
            or len(set(orders.values())) < 2 or len({frozenset(ids) for ids in orders.values()}) != 1):
        raise ValueError("Expected one client and different permutations of the same distinct tasks")
    if len(sessions) != len(orders) or not isinstance(prompts, Mapping):
        return None
    by_batch: dict[str, dict[str, bool]] = {}
    first: dict[str, Trial] = {}
    baseline = None
    for stages in sessions:
        if not stages or not isinstance(stages[0], Trio):
            return None
        batch = stages[0].oi.start.get("batch")
        if not isinstance(batch, str) or batch not in orders or batch in by_batch:
            return None
        if session_completion(stages, side, expected=orders[batch]) is None:
            return None
        # session_completion already checks these fields within each session.
        config = tuple(stages[0].cherry.start[k] for k in ("initial_workspace", *_ENGINE, "runtime_sha"))
        if baseline is not None and baseline != config:
            return None
        baseline = config
        by_batch[batch] = {}
        for i, stage in enumerate(stages, 1):
            task = stage.oi.start["id"]
            if (prompts.get((task, i)) != stage.oi.start["prompt_sha"]
                    or not _same_task(stage.oi, first.setdefault(task, stage.oi))):
                return None
            by_batch[batch][task] = _passed_stage(getattr(stage, side))
    if not _independent_runs(sessions):
        return None
    return {task: tuple(by_batch[b][task] for b in orders) for task in next(iter(orders.values()))}
