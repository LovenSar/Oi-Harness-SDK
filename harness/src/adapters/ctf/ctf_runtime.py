"""CTF-specific durable run limits for the shared runtime."""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from oi_core.budget import BudgetCheckpointError

DEFAULT_CTF_RUN_TIMEOUT_SECONDS = 7 * 60 * 60
_VOLATILE_TASK_FIELDS = frozenset({
    "attempts_remaining", "answered_correctly", "unlocked",
})


class RuntimeDeadlineUnknownError(ValueError):
    """A prior CTF run has work but no durable whole-run deadline."""


def ctf_task_fingerprint(task: Mapping[str, Any]) -> str:
    """Hash task inputs that define a CTF run, excluding live per-question state."""
    if not isinstance(task, Mapping):
        raise ValueError("CTF task must be an object")

    def stable(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: stable(item) for key, item in value.items()
                    if key not in _VOLATILE_TASK_FIELDS}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value

    try:
        encoded = json.dumps(stable(task), sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("CTF task cannot be fingerprinted") from exc
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def run_timeout_limit(task: Mapping[str, Any]) -> float:
    """Resolve the wall-clock limit for an unattended CTF task.

    0 表示不限时：停止时机交给模型与外部平台窗口，不由 harness 自设上限。
    """
    configured = os.environ.get("CHAMPION_RUN_TIMEOUT_SECONDS")
    value = (configured if configured not in (None, "")
             else task.get("run_timeout_seconds", DEFAULT_CTF_RUN_TIMEOUT_SECONDS))
    if isinstance(value, bool):
        raise ValueError("run_timeout_seconds must be a non-negative finite number")
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("run_timeout_seconds must be a non-negative finite number") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError("run_timeout_seconds must be a non-negative finite number")
    return parsed


def ctf_task_fully_solved(task: Mapping[str, Any], solved: Sequence[str]) -> bool:
    """Use verifier-confirmed question IDs to decide whether the task may stop.

    ``solved`` is written only after a verifier accepts the answer: a platform
    receipt, a local expected-answer check, or a reproduction check.
    """
    if not isinstance(task, Mapping):
        return False
    questions = task.get("questions", [])
    solved_ids = {item for item in solved if isinstance(item, str) and item}
    if not isinstance(questions, list):
        return False
    if questions:
        question_ids = []
        for item in questions:
            question_id = item.get("id") if isinstance(item, Mapping) else None
            if not isinstance(question_id, (str, int)) or not str(question_id).strip():
                return False
            question_ids.append(str(question_id))
        return all(item in solved_ids for item in question_ids)
    return bool(solved_ids)


def prepare_ctf_run_deadline(task: Mapping[str, Any], state: Any, checkpoint_path: Path,
                             *, started_monotonic: float | None = None
                             ) -> tuple[float, float]:
    """Persist a restart-safe deadline and return it with the effective time cap.

    (0.0, 0.0) 是“不限时”的持久化哨兵：两个字段同时为 0，恢复时不会误判为
    缺失期限，也不会被旧检查点的有限期限延长。
    """
    timeout = run_timeout_limit(task)
    now_epoch = time.time()
    if state is None:
        if timeout <= 0:
            return 0.0, 0.0
        elapsed = (max(0.0, time.monotonic() - started_monotonic)
                   if started_monotonic is not None else 0.0)
        return timeout, now_epoch + timeout - elapsed
    prior_work = bool(state.turn or state.model_calls or state.request_attempts
                      or state.accounted_model_tokens or state.reserved_model_tokens)
    if prior_work and state.budget_accounting_version == 0:
        raise BudgetCheckpointError("prior checkpoint has no reliable budget accounting")
    saved_timeout = state.run_timeout_seconds
    saved_deadline = state.run_deadline_epoch
    if (saved_timeout is None) != (saved_deadline is None):
        raise ValueError("checkpoint contains an incomplete runtime deadline")
    if saved_timeout == 0 and saved_deadline == 0:
        # 已持久化的不限时任务：新的有限配置可以收紧，但不能被默认值覆盖。
        if timeout > 0:
            state.run_timeout_seconds = timeout
            state.run_deadline_epoch = now_epoch + timeout
        else:
            state.run_timeout_seconds = 0.0
            state.run_deadline_epoch = 0.0
        state.write(Path(checkpoint_path))
        return state.run_timeout_seconds, state.run_deadline_epoch
    if saved_deadline is None:
        if prior_work:
            raise RuntimeDeadlineUnknownError(
                "prior checkpoint has no durable whole-run deadline")
        if timeout <= 0:
            state.run_timeout_seconds = 0.0
            state.run_deadline_epoch = 0.0
            state.write(Path(checkpoint_path))
            return 0.0, 0.0
        elapsed = (max(0.0, time.monotonic() - started_monotonic)
                   if started_monotonic is not None else 0.0)
        effective_timeout = timeout
        deadline_epoch = now_epoch + timeout - elapsed
    elif timeout <= 0:
        # 旧的有限期限不能被“不限时”配置延长。
        effective_timeout = saved_timeout
        deadline_epoch = saved_deadline
    else:
        effective_timeout = min(saved_timeout, timeout)
        deadline_epoch = min(saved_deadline, now_epoch + timeout)
    state.run_timeout_seconds = effective_timeout
    state.run_deadline_epoch = deadline_epoch
    state.write(Path(checkpoint_path))
    return effective_timeout, deadline_epoch
