"""场景无关的 SDK Goal 控制器。

Goal 只保存跨 beat 的策略快照，不复制 TaskDriver 的 SQLite 任务表，也不保存
runtime 或工具原始输出。每个 beat 都由适配器重新装配一个 runtime。
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable


_ALLOWED_STATUSES = frozenset({
    "running",
    "completed",
    "paused",
    "waiting_approval",
    "needs_reconciliation",
    "failed",
    "cancelled",
    "deadline",
    "budget_exhausted",
})
_TERMINAL_STATUSES = frozenset({
    "completed", "failed", "cancelled", "deadline", "budget_exhausted",
})
_PAUSE_STATUSES = frozenset({
    "paused", "waiting_approval", "needs_reconciliation",
})
_MAX_EVIDENCE_REFS = 64
_MAX_EVIDENCE_REF_LENGTH = 1024
_CONTEXT_TEXT_FIELDS = (
    "objective", "acceptance", "phase", "next_action", "checkpoint_ref",
)


class GoalStateRevisionConflictError(RuntimeError):
    """拒绝用旧内存快照覆盖磁盘上的新代次。"""


@contextmanager
def _sidecar_lock(lock_path: Path):
    """在同目录 sidecar 文件上持有跨进程互斥锁。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _refs(value: Sequence[str] | None) -> tuple[str, ...]:
    """把证据引用固定成可持久化的 tuple。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise TypeError("evidence_refs must be a sequence of strings")
    result = tuple(value)
    if len(result) > _MAX_EVIDENCE_REFS:
        raise ValueError(
            f"evidence_refs must contain at most {_MAX_EVIDENCE_REFS} items"
        )
    if any(not isinstance(item, str) for item in result):
        raise TypeError("evidence_refs must contain strings")
    if any(not item.strip() for item in result):
        raise ValueError("evidence_refs must contain non-empty strings")
    if any(len(item) > _MAX_EVIDENCE_REF_LENGTH for item in result):
        raise ValueError(
            "evidence_refs items must be at most "
            f"{_MAX_EVIDENCE_REF_LENGTH} characters"
        )
    return result


def _check_counter(name: str, value: Any) -> None:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")


def _optional_digest(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if value and (len(value) != 64
                  or any(char not in "0123456789abcdef" for char in value)):
        raise ValueError(f"{name} must be a lowercase SHA-256 digest or empty")
    return value


@dataclass
class GoalSpec:
    """一个 Goal 的稳定目标和 beat 级限制。"""

    goal_id: str
    objective: str
    acceptance: str
    max_beats: int = 100
    max_failures: int = 3
    stagnation_limit: int = 4
    deadline: float | None = None
    max_tokens: int | None = None
    context_char_limit: int = 12000
    intent_hash: str = ""
    envelope_hash: str = ""
    handoff_id: str = ""

    def __post_init__(self) -> None:
        for name in ("goal_id", "objective", "acceptance"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be a string")
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        for name in ("max_beats", "max_failures", "stagnation_limit"):
            _check_counter(name, getattr(self, name))
        if self.max_tokens is not None:
            _check_counter("max_tokens", self.max_tokens)
        _check_counter("context_char_limit", self.context_char_limit)
        if self.context_char_limit == 0:
            raise ValueError("context_char_limit must be positive")
        _optional_digest("intent_hash", self.intent_hash)
        _optional_digest("envelope_hash", self.envelope_hash)
        if not isinstance(self.handoff_id, str):
            raise TypeError("handoff_id must be text")
        if self.deadline is not None:
            if (isinstance(self.deadline, bool)
                    or not isinstance(self.deadline, (int, float))
                    or not math.isfinite(float(self.deadline))):
                raise ValueError("deadline must be a finite timestamp or None")


@dataclass
class GoalState:
    """Goal 的受限持久化快照，不包含 runtime 或原始工具输出。"""

    status: str
    goal_id: str
    objective: str
    acceptance: str
    phase: str = ""
    next_action: str = ""
    beat_count: int = 0
    progress_revision: int = 0
    stagnation_count: int = 0
    failure_count: int = 0
    evidence_refs: tuple[str, ...] = ()
    checkpoint_ref: str = ""
    last_verified_at: float | None = None
    reason: str = ""
    revision: int = 0
    intent_hash: str = ""
    envelope_hash: str = ""
    handoff_id: str = ""
    task_id: str = ""
    task_generation: int | None = None

    def __post_init__(self) -> None:
        if self.status not in _ALLOWED_STATUSES:
            raise ValueError(f"unsupported goal status: {self.status!r}")
        for name in (
            "goal_id", "objective", "acceptance", "phase", "next_action",
            "checkpoint_ref", "reason",
        ):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be a string")
        self.evidence_refs = _refs(self.evidence_refs)
        for name in (
            "beat_count", "progress_revision", "stagnation_count", "failure_count",
            "revision",
        ):
            _check_counter(name, getattr(self, name))
        if self.last_verified_at is not None:
            if (isinstance(self.last_verified_at, bool)
                    or not isinstance(self.last_verified_at, (int, float))
                    or not math.isfinite(float(self.last_verified_at))):
                raise ValueError("last_verified_at must be a finite timestamp or None")
        _optional_digest("intent_hash", self.intent_hash)
        _optional_digest("envelope_hash", self.envelope_hash)
        if not isinstance(self.handoff_id, str):
            raise TypeError("handoff_id must be text")
        if not isinstance(self.task_id, str):
            raise TypeError("task_id must be text")
        if self.task_generation is not None and (
                type(self.task_generation) is not int or self.task_generation < 1):
            raise ValueError("task_generation must be a positive integer or None")
        if bool(self.task_id) != (self.task_generation is not None):
            raise ValueError("task_id and task_generation must be bound together")

    def to_dict(self) -> dict[str, Any]:
        """只导出受限快照字段，避免把 raw output 写入状态文件。"""
        return {
            "status": self.status,
            "goal_id": self.goal_id,
            "objective": self.objective,
            "acceptance": self.acceptance,
            "phase": self.phase,
            "next_action": self.next_action,
            "beat_count": self.beat_count,
            "progress_revision": self.progress_revision,
            "stagnation_count": self.stagnation_count,
            "failure_count": self.failure_count,
            "evidence_refs": list(self.evidence_refs),
            "checkpoint_ref": self.checkpoint_ref,
            "last_verified_at": self.last_verified_at,
            "reason": self.reason,
            "revision": self.revision,
            "intent_hash": self.intent_hash,
            "envelope_hash": self.envelope_hash,
            "handoff_id": self.handoff_id,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "GoalState":
        """严格恢复快照，格式不完整或夹带未知字段都视为损坏。"""
        if not isinstance(payload, Mapping):
            raise ValueError("state payload must be an object")
        required_fields = {
            "status", "goal_id", "objective", "acceptance", "phase", "next_action",
            "beat_count", "progress_revision", "stagnation_count", "failure_count",
            "evidence_refs", "checkpoint_ref", "last_verified_at", "reason",
        }
        allowed_fields = required_fields | {
            "revision", "intent_hash", "envelope_hash", "handoff_id",
            "task_id", "task_generation",
        }
        if (not required_fields.issubset(payload)
                or not set(payload).issubset(allowed_fields)):
            raise ValueError("state fields do not match GoalState")
        return cls(
            status=payload["status"],
            goal_id=payload["goal_id"],
            objective=payload["objective"],
            acceptance=payload["acceptance"],
            phase=payload["phase"],
            next_action=payload["next_action"],
            beat_count=payload["beat_count"],
            progress_revision=payload["progress_revision"],
            stagnation_count=payload["stagnation_count"],
            failure_count=payload["failure_count"],
            evidence_refs=payload["evidence_refs"],
            checkpoint_ref=payload["checkpoint_ref"],
            last_verified_at=payload["last_verified_at"],
            reason=payload["reason"],
            revision=payload.get("revision", 0),
            intent_hash=payload.get("intent_hash", ""),
            envelope_hash=payload.get("envelope_hash", ""),
            handoff_id=payload.get("handoff_id", ""),
            task_id=payload.get("task_id", ""),
            task_generation=payload.get("task_generation"),
        )


@dataclass
class GoalDecision:
    """适配器对一个 beat 的受限决策。"""

    stop: bool
    status: str
    reason: str = ""
    phase: str = ""
    next_action: str = ""
    progress: bool = False
    verified: bool = False
    evidence_refs: tuple[str, ...] = ()
    checkpoint_ref: str = ""
    failure: bool = False

    def __post_init__(self) -> None:
        self.evidence_refs = _refs(self.evidence_refs)


@runtime_checkable
class GoalAdapter(Protocol):
    """Goal 领域适配器协议；每次 build_runtime 只应代表一个 beat。"""

    def build_runtime(self, *, cancel_event: Any = None,
                      goal_context: str | None = None) -> Any:
        ...

    def handle_result(self, result: Any) -> GoalDecision:
        ...

    def handle_skip(self) -> GoalDecision:
        ...


class GoalController:
    """在受限状态快照上驱动跨 beat Goal。"""

    def __init__(self, store_path: str | os.PathLike[str], spec: GoalSpec,
                 adapter: GoalAdapter, cancel_event: Any = None,
                 clock: Callable[[], float] = time.time) -> None:
        if not isinstance(spec, GoalSpec):
            raise TypeError("spec must be a GoalSpec")
        if not callable(clock):
            raise TypeError("clock must be callable")
        self.store_path = Path(store_path)
        self.state_path = self.store_path
        self.spec = spec
        self.adapter = adapter
        self.cancel_event = cancel_event
        self.clock = clock
        self._state: GoalState | None = None
        self._cancel_callback_done = False

    def _new_state(self) -> GoalState:
        return GoalState(
            status="running",
            goal_id=self.spec.goal_id,
            objective=self.spec.objective,
            acceptance=self.spec.acceptance,
            intent_hash=self.spec.intent_hash,
            envelope_hash=self.spec.envelope_hash,
            handoff_id=self.spec.handoff_id,
        )

    def _lock_path(self) -> Path:
        return self.state_path.with_name(self.state_path.name + ".lock")

    def load_state(self) -> GoalState:
        """读取磁盘快照；文件不存在时返回新的 running 快照。"""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with _sidecar_lock(self._lock_path()):
            if not self.state_path.exists():
                if self._state is None:
                    self._state = self._new_state()
                return self._state
            try:
                with self.state_path.open("r", encoding="utf-8") as handle:
                    payload = json.load(handle)
                state = GoalState.from_dict(payload)
            except Exception as exc:
                raise ValueError(
                    f"corrupt goal state at {self.state_path}: {exc}"
                ) from exc
            if (state.goal_id != self.spec.goal_id
                    or state.objective != self.spec.objective
                    or state.acceptance != self.spec.acceptance
                    or (self.spec.intent_hash and state.intent_hash != self.spec.intent_hash)
                    or (self.spec.envelope_hash and state.envelope_hash != self.spec.envelope_hash)
                    or (self.spec.handoff_id and state.handoff_id != self.spec.handoff_id)):
                raise ValueError("corrupt goal state: spec does not match snapshot")
            self._state = state
            return state

    def resume(self) -> GoalState:
        """显式恢复最近一次原子快照。"""
        return self.load_state()

    def _write_state(self) -> None:
        state = self._require_state()
        parent = self.state_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        with _sidecar_lock(self._lock_path()):
            if self.state_path.exists():
                try:
                    with self.state_path.open("r", encoding="utf-8") as handle:
                        disk_state = GoalState.from_dict(json.load(handle))
                except Exception as exc:
                    raise ValueError(
                        f"corrupt goal state at {self.state_path}: {exc}"
                    ) from exc
                if disk_state.revision > state.revision:
                    raise GoalStateRevisionConflictError(
                        "goal state revision conflict: "
                        f"disk revision {disk_state.revision} is newer than "
                        f"memory revision {state.revision}"
                    )
            state.revision += 1
            descriptor, temp_name = tempfile.mkstemp(
                prefix=f".{self.state_path.name}.", suffix=".tmp", dir=str(parent)
            )
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(state.to_dict(), handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self.state_path)
            except Exception:
                # 失败时保留临时文件，避免在控制器代码中直接删除用户文件。
                raise

    def _require_state(self) -> GoalState:
        if self._state is None:
            self._state = self._new_state()
        return self._state

    def _context_payload(self) -> dict[str, Any]:
        state = self._require_state()
        return {
            "objective": state.objective,
            "acceptance": state.acceptance,
            "phase": state.phase,
            "next_action": state.next_action,
            "evidence_refs": list(state.evidence_refs),
            "counters": {
                "beat_count": state.beat_count,
                "progress_revision": state.progress_revision,
                "stagnation_count": state.stagnation_count,
                "failure_count": state.failure_count,
            },
            "checkpoint_ref": state.checkpoint_ref,
        }

    @staticmethod
    def _encode_context(payload: Mapping[str, Any]) -> str:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def goal_context(self) -> str:
        """返回固定字段顺序且不超过 spec.context_char_limit 的 JSON。"""
        if self._state is None and self.state_path.exists():
            self.load_state()
        payload = self._context_payload()
        limit = self.spec.context_char_limit
        encoded = self._encode_context(payload)
        while len(encoded) > limit:
            candidates: list[tuple[int, str, int | None]] = []
            for key in _CONTEXT_TEXT_FIELDS:
                value = payload[key]
                if isinstance(value, str) and value:
                    candidates.append((len(value), key, None))
            for index, value in enumerate(payload["evidence_refs"]):
                if value:
                    candidates.append((len(value), "evidence_refs", index))
            if not candidates:
                raise ValueError("context_char_limit is too small for fixed goal fields")
            _, key, index = max(candidates, key=lambda item: (item[0], item[1], item[2] or -1))
            overshoot = max(1, len(encoded) - limit)
            if index is None:
                value = payload[key]
                payload[key] = value[:max(0, len(value) - overshoot)]
            else:
                refs = payload["evidence_refs"]
                value = refs[index]
                kept = value[:max(0, len(value) - overshoot)]
                if kept:
                    refs[index] = kept
                else:
                    refs.pop(index)
            encoded = self._encode_context(payload)
        return encoded

    def context(self) -> str:
        """Web/SSE 层读取上下文的简写入口。"""
        return self.goal_context()

    def _result(self) -> dict[str, Any]:
        state = self._require_state()
        return {
            "status": state.status,
            "goal_id": state.goal_id,
            "beat_count": state.beat_count,
            "progress_revision": state.progress_revision,
            "stagnation_count": state.stagnation_count,
            "failure_count": state.failure_count,
            "evidence_refs": state.evidence_refs,
            "reason": state.reason,
            "revision": state.revision,
        }

    def _cancel_requested(self) -> bool:
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _preflight(self, max_beats: int) -> tuple[str, str] | None:
        state = self._require_state()
        if self._cancel_requested():
            return "cancelled", "cancelled"
        if self.spec.deadline is not None and self.clock() >= self.spec.deadline:
            return "deadline", "deadline"
        if state.beat_count >= max_beats:
            return "budget_exhausted", "max_beats"
        if state.failure_count >= self.spec.max_failures:
            return "failed", "failure_limit"
        if state.stagnation_count >= self.spec.stagnation_limit:
            return "failed", "stagnation_limit"
        return None

    def _finish(self, status: str, reason: str) -> None:
        state = self._require_state()
        state.status = status
        state.reason = reason
        if status == "cancelled" and not self._cancel_callback_done:
            self._cancel_callback_done = True
            callback = getattr(self.adapter, "on_cancelled", None)
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass
        self._write_state()

    @staticmethod
    def _status_value(status: Any) -> str | None:
        if isinstance(status, str):
            value = status
        else:
            value = getattr(status, "value", None)
        return value if isinstance(value, str) and value in _ALLOWED_STATUSES else None

    @staticmethod
    def _merge_refs(current: tuple[str, ...], incoming: tuple[str, ...]) -> tuple[str, ...]:
        merged = list(_refs(current))
        for ref in _refs(incoming):
            if ref not in merged:
                merged.append(ref)
                if len(merged) > _MAX_EVIDENCE_REFS:
                    raise ValueError(
                        f"evidence_refs must contain at most {_MAX_EVIDENCE_REFS} items"
                    )
        return tuple(merged)

    def _apply_decision(self, decision: GoalDecision) -> bool:
        state = self._require_state()
        status = self._status_value(decision.status)
        state.phase = decision.phase or state.phase
        state.next_action = decision.next_action or state.next_action
        state.checkpoint_ref = decision.checkpoint_ref or state.checkpoint_ref
        state.evidence_refs = self._merge_refs(state.evidence_refs, decision.evidence_refs)
        state.reason = decision.reason
        if decision.progress:
            state.progress_revision += 1
            state.stagnation_count = 0
        elif not decision.stop and status not in _PAUSE_STATUSES:
            state.stagnation_count += 1
        if decision.failure:
            state.failure_count += 1

        if status is None:
            state.status = "failed"
            state.reason = "unknown_status"
            return True
        if status in _PAUSE_STATUSES:
            state.status = status
            return True
        if decision.failure and state.failure_count >= self.spec.max_failures:
            state.status = "failed"
            state.reason = "failure_limit"
            return True
        if (not decision.progress and not decision.stop
                and state.stagnation_count >= self.spec.stagnation_limit):
            state.status = "failed"
            state.reason = "stagnation_limit"
            return True
        if decision.verified and status == "completed":
            state.status = "completed"
            state.last_verified_at = self.clock()
            return True
        if status == "completed":
            state.status = "failed"
            state.reason = "unverified_completion"
            return True
        if status == "failed" and decision.verified:
            state.status = "failed"
            state.reason = decision.reason or "failure"
            return True
        state.status = status
        return bool(
            decision.stop
            or status in _TERMINAL_STATUSES
            or status in _PAUSE_STATUSES
        )

    def run(self, max_beats: int | None = None, *, resume: bool = True) -> dict[str, Any]:
        """逐 beat 运行；默认从 state_path 恢复已有快照。"""
        if max_beats is not None:
            _check_counter("max_beats", max_beats)
        limit = self.spec.max_beats if max_beats is None else max_beats
        state = self.load_state() if resume else self._require_state()
        if state.status in _TERMINAL_STATUSES:
            return self._result()
        while True:
            boundary = self._preflight(limit)
            if boundary is not None:
                self._finish(*boundary)
                return self._result()
            state.beat_count += 1
            try:
                runtime = self.adapter.build_runtime(
                    cancel_event=self.cancel_event,
                    goal_context=self.goal_context(),
                )
                if runtime is None:
                    decision = self.adapter.handle_skip()
                else:
                    result = runtime.run()
                    decision = self.adapter.handle_result(result)
                if not isinstance(decision, GoalDecision):
                    raise TypeError("adapter must return GoalDecision")
            except Exception:
                state.failure_count += 1
                state.status = "failed"
                state.reason = "adapter_error"
                self._write_state()
                return self._result()
            should_stop = self._apply_decision(decision)
            if (state.beat_count >= limit
                    and state.status not in _TERMINAL_STATUSES
                    and state.status not in _PAUSE_STATUSES):
                state.status = "budget_exhausted"
                state.reason = "max_beats"
                should_stop = True
            self._write_state()
            if should_stop:
                return self._result()

    def run_durable(self, store: Any, *, session_id: str, task_id: str,
                    request_id: str,
                    task_budget: Mapping[str, Any] | None = None,
                    task_deadline: int | float | None = None,
                    diagnostics: bool = True,
                    max_beats: int | None = None,
                    resume: bool = True) -> dict[str, Any]:
        """通过现有 TaskDriver/SQLiteRuntimeStore 逐 beat 持久运行 Goal。"""
        from .goal_durable import DurableGoalRunner

        return DurableGoalRunner(
            self,
            store,
            session_id=session_id,
            task_id=task_id,
            request_id=request_id,
            task_budget=task_budget,
            task_deadline=task_deadline,
            diagnostics=diagnostics,
        ).run(max_beats=max_beats, resume=resume)


__all__ = [
    "GoalSpec", "GoalState", "GoalStateRevisionConflictError", "GoalDecision",
    "GoalAdapter", "GoalController",
]
