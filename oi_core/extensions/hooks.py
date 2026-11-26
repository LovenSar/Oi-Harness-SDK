"""生命周期钩子契约：结构化输入输出、超时约束，钩子不携带授权。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

HOOK_SOURCES = ("user", "project", "local", "plugin", "builtin", "session")
HOOK_SOURCE_RANK = {name: index for index, name in enumerate(HOOK_SOURCES)}

VALID_PHASES = frozenset({"stop", "failure"})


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


def invoke_hook_with_timeout(hook, *, timeout_seconds: float):
    """在独立线程运行钩子，超时强制放弃，避免钩子挂住主流程。"""
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(hook)
        try:
            return future.result(timeout=timeout_seconds)
        except FutureTimeout:
            future.cancel()
            raise HookTimeoutError(
                f"hook exceeded {timeout_seconds}s timeout")
