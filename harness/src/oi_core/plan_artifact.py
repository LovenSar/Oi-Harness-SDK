"""C14/C16：计划文件产物与三来源恢复（计划文件 -> 检查点 -> 消息反解）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from .state import PlanStep, RuntimeState

PLAN_ARTIFACT_VERSION = 1
PLAN_ARTIFACT_FILE = "PLAN.json"
ARTIFACT_REQUIRED_KEYS = (
    "version", "plan_id", "goal", "phase", "revision", "updated_at",
    "steps", "approvals", "metadata",
)
_STEP_RE = re.compile(
    r"^\s*(\d+)\.\s+\[(pending|active|done|failed)\]\s+(.+?)\s*$", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass(frozen=True)
class PlanArtifact:
    """Stable on-disk plan artifact with all consumer-visible fields."""

    plan_id: str
    goal: str
    steps: tuple[PlanStep, ...]
    phase: str = "plan"
    revision: int = 0
    updated_at: float = 0.0
    approvals: tuple[Mapping[str, Any], ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    version: int = PLAN_ARTIFACT_VERSION

    def __post_init__(self) -> None:
        if self.version != PLAN_ARTIFACT_VERSION:
            raise ValueError("unsupported plan artifact version")
        if not isinstance(self.plan_id, str) or not self.plan_id.strip():
            raise ValueError("plan_id must be non-empty")
        if self.phase not in {"plan", "execute"}:
            raise ValueError("phase must be plan or execute")
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("revision must be a non-negative integer")
        if type(self.updated_at) not in (int, float) or self.updated_at < 0:
            raise ValueError("updated_at must be a non-negative number")
        steps = tuple(self.steps)
        if any(not isinstance(step, PlanStep) for step in steps):
            raise ValueError("steps must be PlanStep instances")
        ids = [step.id for step in steps]
        if any(not step_id.strip() for step_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("plan steps need unique non-empty ids")
        if any(step.status not in {"pending", "active", "done", "failed"}
               for step in steps):
            raise ValueError("invalid step status")
        object.__setattr__(self, "steps", steps)
        raw_approvals = tuple(self.approvals)
        if any(not isinstance(item, Mapping) for item in raw_approvals):
            raise ValueError("approvals must be objects")
        approvals = tuple(dict(item) for item in raw_approvals)
        object.__setattr__(self, "approvals", approvals)
        object.__setattr__(self, "metadata", dict(self.metadata or {}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version, "plan_id": self.plan_id,
            "goal": self.goal, "phase": self.phase,
            "revision": self.revision, "updated_at": self.updated_at,
            "steps": [step.to_dict() for step in self.steps],
            "approvals": [dict(item) for item in self.approvals],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "PlanArtifact":
        if not isinstance(value, Mapping):
            raise ValueError("plan artifact must be an object")
        missing = [key for key in ARTIFACT_REQUIRED_KEYS if key not in value]
        if missing:
            raise ValueError(f"plan artifact missing field: {missing[0]}")
        raw_steps = value.get("steps")
        if not isinstance(raw_steps, list):
            raise ValueError("steps must be a list")
        steps = tuple(PlanStep.from_dict(item) for item in raw_steps
                      if isinstance(item, Mapping))
        if len(steps) != len(raw_steps):
            raise ValueError("each step must be an object")
        raw_approvals = value.get("approvals") or []
        if not isinstance(raw_approvals, list):
            raise ValueError("approvals must be a list")
        metadata = value.get("metadata") or {}
        if not isinstance(metadata, Mapping):
            raise ValueError("metadata must be an object")
        goal = value.get("goal")
        return cls(
            plan_id=str(value.get("plan_id") or ""),
            goal=str(goal or ""),
            steps=steps, phase=str(value.get("phase") or "plan"),
            revision=value.get("revision", 0),
            updated_at=value.get("updated_at", 0.0),
            approvals=tuple(raw_approvals), metadata=dict(metadata),
            version=value.get("version"),
        )

    def digest(self) -> str:
        body = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(body.encode("utf-8")).hexdigest()


def artifact_from_state(state: RuntimeState, *, goal: str = "",
                        plan_id: str = "default-plan",
                        approvals: Iterable[Mapping[str, Any]] = (),
                        metadata: Mapping[str, Any] | None = None
                        ) -> PlanArtifact:
    return PlanArtifact(
        plan_id=plan_id, goal=goal,
        steps=tuple(PlanStep(step.id, step.goal, step.status,
                             list(step.evidence)) for step in state.plan),
        phase=state.phase, revision=max(0, int(state.replan_count)),
        updated_at=float(getattr(state, "updated_at", 0.0) or 0.0),
        approvals=tuple(approvals), metadata=dict(metadata or {}))


def write_plan_artifact(path: str | Path, artifact: PlanArtifact) -> str:
    """Atomically write the artifact; returns its content sha256."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = artifact.to_dict()
    payload["sha256"] = artifact.digest()
    text = json.dumps(payload, ensure_ascii=False, indent=1, allow_nan=False)
    fd, temp_name = tempfile.mkstemp(prefix=".plan-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_plan_artifact(path: str | Path) -> PlanArtifact:
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError("plan artifact root must be an object")
    expected = raw.get("sha256")
    artifact = PlanArtifact.from_dict(raw)
    if expected is not None:
        actual = artifact.digest()
        # The stored digest was computed without the sha256 field itself.
        if str(expected) != actual:
            raise ValueError("plan artifact digest mismatch")
    return artifact


def parse_plan_from_messages(messages: Iterable[Mapping[str, Any]]) -> tuple[PlanStep, ...]:
    """Best-effort recovery from persisted assistant/user text, newest first."""
    collected: dict[str, PlanStep] = {}
    for message in reversed(list(messages or ())):
        if not isinstance(message, Mapping):
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        if "PLAN_ARTIFACT:" in content or content.strip().startswith("{"):
            candidates = [content]
            candidates.extend(match.group(1) for match in
                              _JSON_FENCE_RE.finditer(content))
            for candidate in candidates:
                stripped = candidate.strip()
                if stripped.startswith("PLAN_ARTIFACT:"):
                    stripped = stripped.split(":", 1)[1].strip()
                try:
                    payload = json.loads(stripped)
                    artifact = PlanArtifact.from_dict(payload)
                except (ValueError, TypeError):
                    continue
                if artifact.steps:
                    return artifact.steps
        for line in content.splitlines():
            match = _STEP_RE.match(line)
            if match is None:
                continue
            number, status, goal = match.groups()
            step_id = f"recovered-{number}"
            collected.setdefault(step_id, PlanStep(step_id, goal, status.lower(), []))
        if collected:
            return tuple(collected.values())
    return ()


@dataclass(frozen=True)
class PlanRecoveryResult:
    source: str
    steps: tuple[PlanStep, ...]
    phase: str
    attempts: tuple[str, ...] = ()
    plans: tuple[PlanArtifact, ...] = ()


def recover_plan(*, plan_file: str | Path | None = None,
                 checkpoint: Mapping[str, Any] | None = None,
                 messages: Iterable[Mapping[str, Any]] = ()) -> PlanRecoveryResult:
    """Recover plan state from three sources in a fixed, auditable order."""
    attempts: list[str] = []
    if plan_file is not None:
        path = Path(plan_file)
        if path.is_file():
            try:
                artifact = read_plan_artifact(path)
                attempts.append("file:ok")
                return PlanRecoveryResult("file", tuple(artifact.steps),
                                          artifact.phase, tuple(attempts), (artifact,))
            except (OSError, ValueError, TypeError) as exc:
                attempts.append(f"file:invalid:{type(exc).__name__}")
        else:
            attempts.append("file:missing")
    if isinstance(checkpoint, Mapping):
        raw_state = checkpoint.get("state", checkpoint)
        if isinstance(raw_state, Mapping) and raw_state.get("plan"):
            try:
                state = RuntimeState.from_dict(raw_state)
            except (ValueError, TypeError) as exc:
                attempts.append(f"checkpoint:invalid:{type(exc).__name__}")
            else:
                attempts.append("checkpoint:ok")
                return PlanRecoveryResult("checkpoint", tuple(state.plan),
                                          state.phase, tuple(attempts))
        else:
            attempts.append("checkpoint:empty")
    steps = parse_plan_from_messages(messages)
    if steps:
        attempts.append("messages:ok")
        return PlanRecoveryResult("messages", steps, "plan", tuple(attempts))
    attempts.append("messages:empty")
    return PlanRecoveryResult("empty", (), "execute", tuple(attempts))


__all__ = [
    "ARTIFACT_REQUIRED_KEYS", "PLAN_ARTIFACT_FILE", "PLAN_ARTIFACT_VERSION",
    "PlanArtifact", "PlanRecoveryResult", "artifact_from_state",
    "parse_plan_from_messages", "read_plan_artifact", "recover_plan",
    "write_plan_artifact",
]