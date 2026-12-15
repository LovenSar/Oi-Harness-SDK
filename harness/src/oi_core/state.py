"""Serializable runtime state shared by the planner and executor."""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path


def _phase(value: dict) -> str:
    """旧存档没有 phase 时保持执行阶段。"""
    if "phase" not in value or value.get("phase") in (None, ""):
        return "execute"
    phase = value.get("phase")
    if phase not in {"plan", "execute"}:
        raise ValueError("phase must be plan or execute")
    return str(phase)


def _pre_plan_mode(value: dict) -> dict | None:
    """旧存档没有 pre_plan_mode 时按未进入 plan 加载。"""
    if "pre_plan_mode" not in value or value.get("pre_plan_mode") is None:
        return None
    saved = value.get("pre_plan_mode")
    if not isinstance(saved, dict):
        raise ValueError("pre_plan_mode must be an object or null")
    return dict(saved)


@dataclass
class PlanStep:
    id: str
    goal: str
    status: str = "pending"          # pending | active | done | failed
    evidence: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> "PlanStep":
        return cls(
            id=str(value.get("id") or ""),
            goal=str(value.get("goal") or ""),
            status=str(value.get("status") or "pending"),
            evidence=[str(item) for item in value.get("evidence", [])],
        )


@dataclass
class RuntimeState:
    challenge_id: str = ""
    runtime: str = "core"
    turn: int = 0
    model_calls: int = 0
    budget_accounting_version: int = 0
    request_attempts: int = 0
    accounted_model_tokens: int = 0
    reserved_model_tokens: int = 0
    budget_max_request_attempts: int | None = None
    budget_max_model_tokens: int | None = None
    run_timeout_seconds: float | None = None
    run_deadline_epoch: float | None = None
    runtime_journal_session_id: str = ""
    plan: list[PlanStep] = field(default_factory=list)
    phase: str = "execute"
    pre_plan_mode: dict | None = None
    observations: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    pending_reconciliation: list[dict] = field(default_factory=list)
    last_progress_turn: int = 0
    last_replan_turn: int = -1
    replan_count: int = 0
    stop_reason: str = ""

    def __post_init__(self) -> None:
        for name in ("run_timeout_seconds", "run_deadline_epoch"):
            value = getattr(self, name)
            # 0 是“不限时”哨兵（两字段同时为 0），负数仍非法。
            if value is not None and (
                    type(value) not in (int, float) or not math.isfinite(value) or value < 0):
                raise ValueError(f"{name} must be a non-negative finite number or None")
        if (self.run_timeout_seconds is None) != (self.run_deadline_epoch is None):
            raise ValueError("runtime deadline and timeout must be saved together")
        if not isinstance(self.runtime_journal_session_id, str):
            raise ValueError("runtime_journal_session_id must be text")
        if (not isinstance(self.pending_reconciliation, list)
                or any(not isinstance(item, dict) for item in self.pending_reconciliation)):
            raise ValueError("pending_reconciliation must be a list of objects")
        if self.phase not in {"plan", "execute"}:
            raise ValueError("phase must be plan or execute")
        if self.pre_plan_mode is not None and not isinstance(self.pre_plan_mode, dict):
            raise ValueError("pre_plan_mode must be an object or null")

    def note_observation(self, text: str, limit: int = 24) -> None:
        text = " ".join(str(text or "").split())
        if not text:
            return
        self.observations.append(text[:800])
        self.observations = self.observations[-limit:]

    def note_failure(self, text: str, limit: int = 12) -> None:
        text = " ".join(str(text or "").split())
        if not text:
            return
        self.failures.append(text[:500])
        self.failures = self.failures[-limit:]

    def mark_progress(self) -> None:
        self.last_progress_turn = self.turn

    def mark_step(self, step_id: str, status: str, evidence: str = "") -> None:
        for step in self.plan:
            if step.id != step_id:
                continue
            step.status = status
            if evidence:
                step.evidence.append(str(evidence)[:500])
                step.evidence = step.evidence[-5:]
            return

    def to_dict(self) -> dict:
        value = asdict(self)
        value["plan"] = [step.to_dict() for step in self.plan]
        return value

    def write(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".save-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(self.to_dict(), stream, ensure_ascii=False, indent=1,
                          allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    @classmethod
    def from_dict(cls, value: dict) -> "RuntimeState":
        pending = value.get("pending_reconciliation", [])
        if not isinstance(pending, list) or any(not isinstance(item, dict) for item in pending):
            raise ValueError("pending_reconciliation must be a list of objects")
        return cls(
            challenge_id=str(value.get("challenge_id") or ""),
            runtime=str(value.get("runtime") or "core"),
            turn=int(value.get("turn") or 0),
            model_calls=int(value.get("model_calls") or 0),
            budget_accounting_version=int(value.get("budget_accounting_version") or 0),
            request_attempts=int(value.get("request_attempts") or 0),
            accounted_model_tokens=int(value.get("accounted_model_tokens") or 0),
            reserved_model_tokens=int(value.get("reserved_model_tokens") or 0),
            budget_max_request_attempts=(
                int(value["budget_max_request_attempts"])
                if value.get("budget_max_request_attempts") is not None else None),
            budget_max_model_tokens=(
                int(value["budget_max_model_tokens"])
                if value.get("budget_max_model_tokens") is not None else None),
            run_timeout_seconds=value.get("run_timeout_seconds"),
            run_deadline_epoch=value.get("run_deadline_epoch"),
            runtime_journal_session_id=str(value.get("runtime_journal_session_id") or ""),
            plan=[PlanStep.from_dict(item) for item in value.get("plan", [])
                  if isinstance(item, dict)],
            phase=_phase(value),
            pre_plan_mode=_pre_plan_mode(value),
            observations=[str(item) for item in value.get("observations", [])],
            failures=[str(item) for item in value.get("failures", [])],
            pending_reconciliation=[dict(item) for item in pending],
            last_progress_turn=int(value.get("last_progress_turn") or 0),
            last_replan_turn=int(value.get("last_replan_turn", -1)),
            replan_count=int(value.get("replan_count") or 0),
            stop_reason=str(value.get("stop_reason") or ""),
        )
