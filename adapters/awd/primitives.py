"""AWD 网络副作用原语：入参只有 ``target_id``，没有 host/URL/命令拼接。

这是 I5a 的代码层承诺：host 与端口只从 ``TargetRegistry`` 解析，
``path`` 必须是相对路径，``argv`` 必须是列表（不走 shell），
所以"传一个恶意 host 串"没有地方可传。

传输层不在这里固化：``transport`` 由部署方注入（裸 ``urlopen`` 被
arch_guard 禁止，也避免把某个平台的 HTTP 客户端写死进来）。
平台接口（提交端点、回执格式）同样不固化：``submit_flag`` 只做
非空/占位校验，真正的提交由注入的 ``submitter`` 按平台文档完成。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from .targets import AwdError, InvalidTarget, Target, TargetRegistry

HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
MAX_PATH = 512
MAX_ARG = 256
MAX_FLAG = 256
_PLACEHOLDERS = frozenset({"", "flag", "ctf{flag}", "placeholder", "todo", "xxx"})

HttpTransport = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, bytes]]
Executor = Callable[[Target, Sequence[str]], Any]
Submitter = Callable[[Target, str], Any]


def _check_path(path: object) -> str:
    if not isinstance(path, str):
        raise InvalidTarget(f"path must be str, got {type(path).__name__}")
    text = path.strip()
    if not text.startswith("/"):
        raise InvalidTarget("path must start with '/'")
    if text.startswith("//"):
        raise InvalidTarget("path must not start with '//'")
    if "://" in text or "\\" in text or any(ch.isspace() for ch in text):
        raise InvalidTarget(f"path shape rejected: {path!r}")
    if len(text) > MAX_PATH:
        raise InvalidTarget(f"path too long: {len(text)}")
    return text


def _check_argv(argv: object) -> list[str]:
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise InvalidTarget("argv must be a list of arguments, not a shell string")
    items = list(argv)
    if not items:
        raise InvalidTarget("argv must not be empty")
    for item in items:
        if not isinstance(item, str):
            raise InvalidTarget(f"argv item must be str, got {type(item).__name__}")
        if not item or "\x00" in item or len(item) > MAX_ARG:
            raise InvalidTarget(f"argv item rejected: {item!r}")
    return items


def _check_flag(flag: object) -> str:
    if not isinstance(flag, str):
        raise InvalidTarget("flag must be str")
    text = flag.strip()
    if text.lower() in _PLACEHOLDERS:
        raise InvalidTarget(f"flag looks like a placeholder: {flag!r}")
    if len(text) > MAX_FLAG or any(ch in text for ch in "\r\n"):
        raise InvalidTarget("flag shape rejected")
    return text


class UnsupportedOperation(AwdError):
    """该原语还没有接入对应平台的执行器。"""


@dataclass
class AwdPrimitives:
    """网络副作用原语的唯一入口。签名里没有 host、URL 或 shell 字符串。"""

    registry: TargetRegistry
    transport: HttpTransport
    executor: Executor | None = None
    submitter: Submitter | None = None
    default_headers: Mapping[str, str] = field(default_factory=dict)

    def http_request(self, target_id: str, method: str, path: str, *,
                     headers: Mapping[str, str] | None = None,
                     body: bytes | None = None) -> tuple[int, bytes]:
        target = self.registry.resolve(target_id)
        verb = str(method or "").strip().upper()
        if verb not in HTTP_METHODS:
            raise InvalidTarget(f"method rejected: {method!r}")
        url = f"http://{target.host}:{target.port}{_check_path(path)}"
        merged = dict(self.default_headers)
        merged.update(dict(headers or {}))
        return self.transport(url, verb, merged, body)

    def remote_exec(self, target_id: str, argv: Sequence[str]) -> Any:
        target = self.registry.resolve(target_id)
        command = _check_argv(argv)
        if self.executor is None:
            raise UnsupportedOperation("no executor configured for this deployment")
        return self.executor(target, command)

    def submit_flag(self, target_id: str, flag: str) -> Any:
        target = self.registry.resolve(target_id)
        value = _check_flag(flag)
        if self.submitter is None:
            raise UnsupportedOperation("no submitter configured; call the platform API directly")
        return self.submitter(target, value)
