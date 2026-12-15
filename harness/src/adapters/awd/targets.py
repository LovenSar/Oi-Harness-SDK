"""AWD 靶机注册表：所有网络副作用原语的唯一寻址来源。

I5a 的代码层：原语只收 ``target_id``，host/port 只从本注册表解析，
因此工具签名里不存在"任意 host/URL"参数，模型无法用参数绕过。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# 靶场标识只允许小写字母数字与 . _ -：URL、路径、空格都不可能是合法 id。
_TARGET_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,253}")


class AwdError(Exception):
    """AWD 适配器的基类异常。"""


class InvalidTarget(AwdError):
    """靶场标识或目标规格不合法。"""


class UnknownTargetId(AwdError):
    """``target_id`` 不在已装载的注册表里。"""


def normalize_target_id(value: object) -> str:
    """归一化并校验靶场标识。非法形状一律拒绝，不尝试修复。"""
    if not isinstance(value, str):
        raise InvalidTarget(f"target_id must be str, got {type(value).__name__}")
    text = value.strip().lower()
    if not _TARGET_ID.fullmatch(text):
        raise InvalidTarget(f"target_id shape rejected: {value!r}")
    return text


@dataclass(frozen=True)
class Target:
    """一台授权靶机。``credential_ref`` 是凭据引用名，不存明文。"""

    id: str
    host: str
    port: int = 80
    credential_ref: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", normalize_target_id(self.id))
        host = str(self.host or "").strip()
        if not _HOST.fullmatch(host):
            raise InvalidTarget(f"host shape rejected: {self.host!r}")
        if not 0 < int(self.port) < 65536:
            raise InvalidTarget(f"port out of range: {self.port}")
        object.__setattr__(self, "host", host)
        object.__setattr__(self, "port", int(self.port))


class TargetRegistry:
    """装载目标规格；同一 id 只能有一个 host，重复注册直接报错。"""

    def __init__(self, targets: object = ()) -> None:
        self._targets: dict[str, Target] = {}
        for item in targets or ():
            self.register(item)

    def register(self, target: Target) -> Target:
        if not isinstance(target, Target):
            raise InvalidTarget(f"expected Target, got {type(target).__name__}")
        if target.id in self._targets:
            raise InvalidTarget(f"duplicate target id: {target.id}")
        self._targets[target.id] = target
        return target

    def resolve(self, target_id: object) -> Target:
        key = normalize_target_id(target_id)
        try:
            return self._targets[key]
        except KeyError as exc:
            raise UnknownTargetId(f"target_id not registered: {key}") from exc

    def __contains__(self, target_id: object) -> bool:
        try:
            return normalize_target_id(target_id) in self._targets
        except InvalidTarget:
            return False

    def __len__(self) -> int:
        return len(self._targets)

    def ids(self) -> list[str]:
        return sorted(self._targets)

    def hosts(self) -> set[str]:
        return {target.host for target in self._targets.values()}
