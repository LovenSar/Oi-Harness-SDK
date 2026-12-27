"""生命周期钩子契约：结构化输入输出、超时约束，钩子不携带授权。"""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..contracts import ToolHookDecision

HOOK_SOURCES = ("user", "project", "local", "plugin", "builtin", "session")
HOOK_SOURCE_RANK = {name: index for index, name in enumerate(HOOK_SOURCES)}

VALID_PHASES = frozenset({"stop", "failure"})

# 共享钩子线程池的并发上限；同时也是后台遗留（僵尸）钩子任务的计数上限。
# 口径：僵尸钩子 = 超时判定时已在执行、future.cancel() 未能取消的任务；
# 任务结束（正常返回、抛异常或超时后跑完）即从计数中扣除。计数只用于可观测，
# 不阻塞调用方，也不阻止新钩子提交。
__all__ = [
    "CommandHookError", "CommandHookSpec", "HookRegistration", "HookSlotSpec",
    "HookTimeoutError", "HOOK_SLOTS", "HOOK_SOURCE_RANK", "MAX_TIMED_OUT_HOOKS",
    "LifecycleHookContext", "SessionStartHookContext", "UserPromptHookContext",
    "CompactHookContext", "SessionEndHookContext", "TurnHookContext",
    "CheckpointHookContext", "PermissionHookContext", "TaskCompletedHookContext",
    "ToolBatchHookContext",
    "invoke_hook_with_timeout", "run_command_hook", "get_zombie_hook_count",
]

MAX_TIMED_OUT_HOOKS = 8

_executor_lock = threading.Lock()
_shared_executor: ThreadPoolExecutor | None = None
_zombie_hook_count = 0


class HookTimeoutError(RuntimeError):
    """钩子在限定时间内没有返回。"""


@dataclass(frozen=True)
class LifecycleHookContext:
    """停止或失败阶段的只读上下文，只描述事实，不携带授权能力。"""

    session_id: str
    run_id: str
    phase: str
    status: str
    reason: str
    turns: int
    error_kind: str = ""

    def __post_init__(self) -> None:
        if self.phase not in VALID_PHASES:
            raise ValueError("invalid lifecycle hook phase")
        if not isinstance(self.session_id, str) or not self.session_id.strip():
            raise ValueError("session_id must be non-empty text")
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ValueError("run_id must be non-empty text")
        if not isinstance(self.status, str) or not self.status.strip():
            raise ValueError("status must be non-empty text")
        if not isinstance(self.reason, str):
            raise ValueError("reason must be text")
        if type(self.turns) is not int or self.turns < 0:
            raise ValueError("turns must be a non-negative integer")
        if not isinstance(self.error_kind, str):
            raise ValueError("error_kind must be text")


def _nonempty_text(value: object, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-empty text")


@dataclass(frozen=True)
class SessionStartHookContext:
    """会话启动只读上下文。不携带授权，也不持有可写消息列表。"""

    session_id: str
    run_id: str
    source: str
    workspace: str
    turns: int

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.source, "source")
        if not isinstance(self.workspace, str):
            raise ValueError("workspace must be text")
        if type(self.turns) is not int or self.turns < 0:
            raise ValueError("turns must be a non-negative integer")


@dataclass(frozen=True)
class UserPromptHookContext:
    """用户提示提交时的只读上下文。text 是原始输入，messages 是快照。"""

    session_id: str
    run_id: str
    text: str
    messages: tuple[Mapping[str, object], ...]

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.text, "text")
        if isinstance(self.messages, (str, bytes)) or not isinstance(self.messages, Sequence):
            raise ValueError("messages must be a sequence of objects")
        if any(not isinstance(item, Mapping) for item in self.messages):
            raise ValueError("messages must be a sequence of objects")


@dataclass(frozen=True)
class CompactHookContext:
    """压缩前后的只读上下文。"""

    session_id: str
    run_id: str
    trigger: str
    message_count: int
    estimated_tokens: int
    summary: str

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.trigger, "trigger")
        if type(self.message_count) is not int or self.message_count < 0:
            raise ValueError("message_count must be a non-negative integer")
        if type(self.estimated_tokens) is not int or self.estimated_tokens < 0:
            raise ValueError("estimated_tokens must be a non-negative integer")
        if not isinstance(self.summary, str):
            raise ValueError("summary must be text")


@dataclass(frozen=True)
class SessionEndHookContext:
    """会话结束时的只读上下文。"""

    session_id: str
    run_id: str
    status: str
    reason: str
    turns: int

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.status, "status")
        if not isinstance(self.reason, str):
            raise ValueError("reason must be text")
        if type(self.turns) is not int or self.turns < 0:
            raise ValueError("turns must be a non-negative integer")


@dataclass(frozen=True)
class TurnHookContext:
    """一轮开始或结束时的只读上下文。"""

    session_id: str
    run_id: str
    turn: int
    phase: str

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        if type(self.turn) is not int or self.turn < 0:
            raise ValueError("turn must be a non-negative integer")
        if self.phase not in {"start", "end"}:
            raise ValueError("turn phase must be start or end")


@dataclass(frozen=True)
class CheckpointHookContext:
    """一次检查点落盘后的只读上下文。"""

    session_id: str
    run_id: str
    trigger: str
    turn: int

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.trigger, "trigger")
        if type(self.turn) is not int or self.turn < 0:
            raise ValueError("turn must be a non-negative integer")


@dataclass(frozen=True)
class PermissionHookContext:
    """一次权限判定需要审批时的只读上下文。"""

    session_id: str
    run_id: str
    call_id: str
    tool_name: str
    reason: str
    required_capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.call_id, "call_id")
        _nonempty_text(self.tool_name, "tool_name")
        if not isinstance(self.reason, str):
            raise ValueError("reason must be text")
        if isinstance(self.required_capabilities, (str, bytes)) or not isinstance(
                self.required_capabilities, Sequence):
            raise ValueError("required_capabilities must be a sequence of text")
        if any(not isinstance(item, str) for item in self.required_capabilities):
            raise ValueError("required_capabilities must be a sequence of text")


@dataclass(frozen=True)
class ToolBatchHookContext:
    """一次工具批次到达任一终态时的只读上下文。"""

    session_id: str
    run_id: str
    turn: int
    call_count: int
    result_count: int
    failed_count: int
    # 带默认值以保持原有六参数构造的源码兼容性。
    outcome: str = "completed"
    status: str = ""
    error: str = ""

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        for name in ("turn", "call_count", "result_count", "failed_count"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in ("outcome", "status", "error"):
            if not isinstance(getattr(self, name), str):
                raise ValueError(f"{name} must be text")


@dataclass(frozen=True)
class TaskCompletedHookContext:
    """一次运行正常完成时的只读上下文。"""

    session_id: str
    run_id: str
    status: str
    turns: int

    def __post_init__(self) -> None:
        _nonempty_text(self.session_id, "session_id")
        _nonempty_text(self.run_id, "run_id")
        _nonempty_text(self.status, "status")
        if type(self.turns) is not int or self.turns < 0:
            raise ValueError("turns must be a non-negative integer")


_SLOT_POLICIES = frozenset({"observe", "decide", "transform"})
_ERROR_POLICIES = frozenset({"raise", "swallow"})


@dataclass(frozen=True)
class HookSlotSpec:
    """A named extension point hooks can attach to.

    ``policy`` says what the slot does with hook return values. ``context_type``
    is the payload class when it lives in this module; ``None`` means the
    caller owns the shape. The table is declarative so adapters can register
    domain slots without editing the kernel.
    """

    name: str
    policy: str = "observe"
    context_type: type | None = None
    timeout_seconds: float | None = None
    error_policy: str = "raise"
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("hook slot name must be non-empty text")
        if self.policy not in _SLOT_POLICIES:
            raise ValueError("hook slot policy must be observe, decide or transform")
        if self.context_type is not None and not isinstance(self.context_type, type):
            raise TypeError("context_type must be a type or None")
        if self.timeout_seconds is not None and (
                not isinstance(self.timeout_seconds, (int, float))
                or isinstance(self.timeout_seconds, bool)
                or self.timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be a positive number or None")
        if self.error_policy not in _ERROR_POLICIES:
            raise ValueError("error_policy must be raise or swallow")
        if not isinstance(self.description, str):
            raise TypeError("description must be text")


# Built-in slots. The first group mirror the fields of RuntimeHooks; the
# second group is available for adapters immediately, without kernel edits.
HOOK_SLOTS: dict[str, HookSlotSpec] = {
    "before_model": HookSlotSpec(
        "before_model", "transform", description="model request context prepared"),
    "on_event": HookSlotSpec(
        "on_event", "observe", description="one observable runtime event"),
    "on_response": HookSlotSpec(
        "on_response", "observe", description="model response received"),
    "after_response": HookSlotSpec(
        "after_response", "transform", description="assistant history appended"),
    "after_results": HookSlotSpec(
        "after_results", "transform", description="tool results appended"),
    "before_tool": HookSlotSpec(
        "before_tool", "decide", description="tool call about to execute"),
    "after_tool": HookSlotSpec(
        "after_tool", "observe", description="tool call finished"),
    "post_tool_batch": HookSlotSpec(
        "post_tool_batch", "observe", context_type=ToolBatchHookContext,
        error_policy="swallow", description="tool batch reached a terminal state"),
    "before_stop": HookSlotSpec(
        "before_stop", "decide", context_type=LifecycleHookContext,
        description="run is about to stop"),
    "on_stop": HookSlotSpec(
        "on_stop", "observe", context_type=LifecycleHookContext,
        description="run stopped"),
    "on_failure": HookSlotSpec(
        "on_failure", "observe", context_type=LifecycleHookContext,
        error_policy="swallow", description="run failed"),
    "stop_failure": HookSlotSpec(
        "stop_failure", "observe", context_type=LifecycleHookContext,
        error_policy="swallow", description="stop handling failed"),
    "interrupt": HookSlotSpec(
        "interrupt", "observe", context_type=LifecycleHookContext,
        error_policy="swallow", description="run interrupted"),
    "on_session_start": HookSlotSpec(
        "on_session_start", "observe", context_type=SessionStartHookContext,
        description="session started"),
    "on_user_submit": HookSlotSpec(
        "on_user_submit", "observe", context_type=UserPromptHookContext,
        description="user prompt submitted"),
    "before_compact": HookSlotSpec(
        "before_compact", "observe", context_type=CompactHookContext,
        description="context compaction about to run"),
    "after_compact": HookSlotSpec(
        "after_compact", "observe", context_type=CompactHookContext,
        description="context compaction finished"),
    "session_end": HookSlotSpec(
        "session_end", "observe", context_type=SessionEndHookContext,
        error_policy="swallow", description="run and session finished"),
    "turn_start": HookSlotSpec(
        "turn_start", "observe", context_type=TurnHookContext,
        error_policy="swallow", description="one model turn started"),
    "turn_end": HookSlotSpec(
        "turn_end", "observe", context_type=TurnHookContext,
        error_policy="swallow", description="one model turn finished"),
    "permission_request": HookSlotSpec(
        "permission_request", "observe", context_type=PermissionHookContext,
        error_policy="swallow", description="a tool call needs approval"),
    "permission_denied": HookSlotSpec(
        "permission_denied", "observe", context_type=PermissionHookContext,
        error_policy="swallow", description="a tool call was denied"),
    "checkpoint_saved": HookSlotSpec(
        "checkpoint_saved", "observe", context_type=CheckpointHookContext,
        error_policy="swallow", description="checkpoint persisted"),
    "subagent_start": HookSlotSpec(
        "subagent_start", "observe", error_policy="swallow",
        description="a child session started"),
    "subagent_stop": HookSlotSpec(
        "subagent_stop", "observe", error_policy="swallow",
        description="a child session finished"),
    # B10：对齐 CC 钩子清单的补充事件（第 22～27 个槽位）。
    "after_tool_failure": HookSlotSpec(
        "after_tool_failure", "observe", error_policy="swallow",
        description="tool call finished with a failure result"),
    "task_completed": HookSlotSpec(
        "task_completed", "observe", context_type=TaskCompletedHookContext,
        error_policy="swallow", description="run completed successfully"),
    "notification": HookSlotSpec(
        "notification", "observe", error_policy="swallow",
        description="runtime notification for observers"),
    "config_change": HookSlotSpec(
        "config_change", "observe", error_policy="swallow",
        description="settings layers reloaded"),
    "instructions_loaded": HookSlotSpec(
        "instructions_loaded", "observe", error_policy="swallow",
        description="project instructions loaded"),
    "teammate_idle": HookSlotSpec(
        "teammate_idle", "observe", error_policy="swallow",
        description="a teammate session became idle"),
}


@dataclass(frozen=True)
class CommandHookSpec:
    """An external command attached to one hook slot.

    Command hooks execute a process, so they stay inert until their digest is
    explicitly trusted. The digest covers the slot, argv and extra environment,
    so editing any of them invalidates the approval.
    """

    slot: str
    argv: tuple[str, ...]
    source: str = "user"
    timeout_seconds: float = 5.0
    env: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.slot, str) or not self.slot.strip():
            raise ValueError("hook slot must be non-empty text")
        if isinstance(self.argv, (str, bytes)) or not isinstance(self.argv, Sequence):
            raise ValueError("argv must be a sequence of text")
        if not self.argv or any(not isinstance(item, str) or not item for item in self.argv):
            raise ValueError("argv must contain at least one non-empty string")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be non-empty text")
        if (not isinstance(self.timeout_seconds, (int, float))
                or isinstance(self.timeout_seconds, bool)
                or self.timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be a positive number")
        for item in self.env:
            if (not isinstance(item, tuple) or len(item) != 2
                    or not all(isinstance(part, str) for part in item)):
                raise ValueError("env must be pairs of text")

    @property
    def digest(self) -> str:
        """Stable sha256 over slot, argv and extra environment."""
        payload = json.dumps(
            {"slot": self.slot, "argv": list(self.argv),
             "env": [list(item) for item in self.env],
             "timeout_seconds": self.timeout_seconds},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class CommandHookError(RuntimeError):
    """An external hook failed or returned a malformed decision."""


def _kill_process_tree(process: subprocess.Popen) -> None:
    """Kill a hook process and everything it started.

    ``subprocess.run`` only kills the direct child on timeout, so a hook that
    spawned helpers leaves them running. The shell tool already uses a Windows
    job object for this; the hook path needs the same treatment.
    """
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5, check=False)
        except Exception:
            pass
        if process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except Exception:
            pass


def _run_hook_process(spec: CommandHookSpec, data: str,
                       environment: Mapping[str, str]) -> subprocess.CompletedProcess:
    """Run the hook process and hold on to its handle.

    ``subprocess.run`` does not expose the process, so a timeout could only
    kill the direct child. Running the process directly keeps the handle and
    lets the timeout path clear the whole tree.
    """
    process = subprocess.Popen(
        list(spec.argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=dict(environment),
        start_new_session=(os.name != "nt"))
    try:
        stdout, stderr = process.communicate(data, timeout=spec.timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=5)
        except Exception:
            stdout, stderr = "", ""
        raise HookTimeoutError(
            f"command hook exceeded {spec.timeout_seconds}s timeout") from exc
    return subprocess.CompletedProcess(
        process.args, process.returncode, stdout, stderr)


def run_command_hook(spec: CommandHookSpec, payload: Mapping[str, Any], *,
                     decide: bool) -> ToolHookDecision | None:
    """Run one command hook and translate its result into a decision."""
    data = json.dumps(payload, ensure_ascii=False, default=str)
    environment = dict(os.environ)
    environment.update(dict(spec.env))
    completed = _run_hook_process(spec, data, environment)
    if completed.returncode == 2:
        reason = (completed.stderr or completed.stdout or "").strip()
        return ToolHookDecision(False, reason=(reason or "blocked by command hook")[:1000])
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise CommandHookError(
            f"command hook exited {completed.returncode}: {detail[:500]}")
    if not decide:
        return None
    output = completed.stdout.strip()
    if not output:
        return None
    try:
        parsed = json.loads(output)
    except json.JSONDecodeError as exc:
        raise CommandHookError("command hook returned invalid JSON") from exc
    if not isinstance(parsed, Mapping):
        raise CommandHookError("command hook must return a JSON object")
    allow = parsed.get("allow")
    if type(allow) is not bool:
        raise CommandHookError("command hook decision must contain boolean allow")
    force_continue = parsed.get("force_continue", False)
    if type(force_continue) is not bool:
        raise CommandHookError("command hook force_continue must be boolean")
    reason = parsed.get("reason", "")
    stop_reason = parsed.get("stop_reason", "")
    if not isinstance(reason, str) or not isinstance(stop_reason, str):
        raise CommandHookError("command hook reasons must be text")
    arguments = parsed.get("arguments")
    context = parsed.get("context")
    if arguments is not None and not isinstance(arguments, Mapping):
        raise CommandHookError("command hook arguments must be an object")
    if context is not None and not isinstance(context, Mapping):
        raise CommandHookError("command hook context must be an object")
    return ToolHookDecision(
        allow,
        reason=reason,
        arguments=arguments,
        context=context,
        force_continue=force_continue,
        stop_reason=stop_reason,
    )


@dataclass(frozen=True)
class HookRegistration:
    """一个带来源的钩子。来源决定责任链顺序，不加载外部配置。"""

    source: str
    hook: Callable
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("hook source must be non-empty text")
        if not callable(self.hook):
            raise TypeError("hook must be callable")
        if self.timeout_seconds is not None and (
                not isinstance(self.timeout_seconds, (int, float))
                or isinstance(self.timeout_seconds, bool)
                or self.timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be a positive number or None")


def _get_shared_executor() -> ThreadPoolExecutor:
    """懒加载的共享钩子线程池；全进程复用同一个实例。"""
    global _shared_executor
    if _shared_executor is None:
        with _executor_lock:
            if _shared_executor is None:
                _shared_executor = ThreadPoolExecutor(
                    max_workers=MAX_TIMED_OUT_HOOKS)
    return _shared_executor


def get_zombie_hook_count() -> int:
    """返回已超时但仍在后台执行的钩子任务数（口径见模块常量注释）。"""
    return _zombie_hook_count


def _release_zombie(_future: object) -> None:
    global _zombie_hook_count
    with _executor_lock:
        if _zombie_hook_count > 0:
            _zombie_hook_count -= 1


def invoke_hook_with_timeout(hook, *, timeout_seconds: float):
    """在共享线程池运行钩子；超时立即放弃并抛出，不在退出路径上等待后台任务。"""
    global _zombie_hook_count
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    executor = _get_shared_executor()
    future = executor.submit(hook)
    try:
        return future.result(timeout=timeout_seconds)
    except FutureTimeout:
        # 已入队尚未开始的任务可直接取消；已在运行的取消不掉，记为僵尸任务，
        # 由完成回调在其结束后扣除。共享池不 shutdown，后续钩子继续复用。
        if not future.cancel():
            with _executor_lock:
                _zombie_hook_count += 1
            future.add_done_callback(_release_zombie)
        raise HookTimeoutError(
            f"hook exceeded {timeout_seconds}s timeout")
