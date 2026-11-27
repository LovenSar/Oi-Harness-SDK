"""生命周期钩子契约：结构化输入输出、超时约束，钩子不携带授权。"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

HOOK_SOURCES = ("user", "project", "local", "plugin", "builtin", "session")
HOOK_SOURCE_RANK = {name: index for index, name in enumerate(HOOK_SOURCES)}

VALID_PHASES = frozenset({"stop", "failure"})

# 共享钩子线程池的并发上限；同时也是后台遗留（僵尸）钩子任务的计数上限。
# 口径：僵尸钩子 = 超时判定时已在执行、future.cancel() 未能取消的任务；
# 任务结束（正常返回、抛异常或超时后跑完）即从计数中扣除。计数只用于可观测，
# 不阻塞调用方，也不阻止新钩子提交。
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
class HookRegistration:
    """一个带来源的钩子。来源决定责任链顺序，不加载外部配置。"""

    source: str
    hook: Callable

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("hook source must be non-empty text")
        if not callable(self.hook):
            raise TypeError("hook must be callable")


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
