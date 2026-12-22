"""D13 技能/插件信任分级：来源分级、内容摘要、签名校验与审批判定。

职责边界：

* 信任级别由来源作用域决定，签名通过可提升到 ``VERIFIED``；
* 目录内容摘要用标准库 ``hashlib`` 计算，按相对路径排序拼接路径与字节；
* 签名用 ``hmac`` + ``sha256`` 校验，签名密钥由调用方通过构造参数注入，
  本模块不落盘、不回显任何密钥；
* 决策性拒绝返回 :class:`TrustDecision`（``allowed=False``），只有目录不可读
  这类内部错误才抛 :class:`TrustError`。

本模块只依赖标准库，不感知任何具体平台。
"""
from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from functools import total_ordering
from pathlib import Path
from typing import Any


class TrustError(RuntimeError):
    """信任评估内部错误：目录不可读、出现符号链接等无法继续评估的情况。"""


@total_ordering
class TrustLevel(Enum):
    """信任级别，从低到高有序排列。

    顺序：``UNTRUSTED < WORKSPACE < PROJECT < USER < VERIFIED < BUILTIN``。
    枚举成员按 ``value`` 自然比较，可直接使用 ``<`` / ``<=``。
    """

    UNTRUSTED = 0
    WORKSPACE = 1
    PROJECT = 2
    USER = 3
    VERIFIED = 4
    BUILTIN = 5

    def __lt__(self, other: object) -> bool:
        if isinstance(other, TrustLevel):
            return self.value < other.value
        return NotImplemented


#: 来源标识到信任级别的映射。未知来源一律落到 ``UNTRUSTED``。
_SOURCE_LEVELS: Mapping[str, TrustLevel] = {
    "builtin": TrustLevel.BUILTIN,
    "verified": TrustLevel.VERIFIED,
    "user": TrustLevel.USER,
    "project": TrustLevel.PROJECT,
    "workspace": TrustLevel.WORKSPACE,
    "mcp": TrustLevel.WORKSPACE,
    "external": TrustLevel.UNTRUSTED,
    "untrusted": TrustLevel.UNTRUSTED,
}

#: 可执行文件判定：位于 ``scripts/`` 顶层子目录内，或带可执行后缀。
_SCRIPT_DIR = "scripts"
_EXEC_SUFFIXES = frozenset({
    ".sh", ".bash", ".bat", ".cmd", ".ps1",
    ".exe", ".bin", ".elf", ".com", ".jar",
})

_DIGEST_ALGO = "sha256"
_MAX_SIGNATURE_BYTES = 4096


def _iter_regular_files(root: Path) -> list[Path]:
    """列出目录下全部普通文件；遇到符号链接直接拒绝（防符号链接逃逸）。"""
    if not root.is_dir():
        raise TrustError(f"not a directory: {root}")
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise TrustError(f"symlink not allowed inside plugin/skill: {path}")
        if path.is_file():
            files.append(path)
    return files


def directory_digest(root: Path) -> str:
    """计算目录内容摘要：按相对路径排序，依次拼接路径与文件字节。

    摘要口径：每条记录 = 相对路径(POSIX 形式) + NUL + 文件字节 + NUL。
    目录树相同则摘要相同；任何文件内容或路径变化都会改变摘要。
    """
    digest = hashlib.new(_DIGEST_ALGO)
    for path in _iter_regular_files(root):
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class TrustDecision:
    """一次信任评估的只读结论。"""

    level: TrustLevel
    allowed: bool
    requires_approval: bool
    reasons: tuple[str, ...]
    digest: str
    #: 是否允许内联 Shell 执行；MCP 来源技能恒为 False。
    allowed_exec: bool = False

    @property
    def approved(self) -> bool:
        """已放行且不再需要事后审批。"""
        return self.allowed and not self.requires_approval


def decision_to_dict(decision: TrustDecision) -> dict[str, Any]:
    """序列化为可落盘的普通字典（不包含任何密钥）。"""
    return {
        "level": decision.level.name,
        "allowed": decision.allowed,
        "requires_approval": decision.requires_approval,
        "reasons": list(decision.reasons),
        "digest": decision.digest,
        "allowed_exec": decision.allowed_exec,
    }


def decision_from_dict(data: Mapping[str, Any]) -> TrustDecision:
    """从落盘字典还原决策；字段缺失或非法时降级为不可信决策。"""
    raw_level = data.get("level", "UNTRUSTED")
    try:
        level = TrustLevel(raw_level) if isinstance(raw_level, str) else TrustLevel.UNTRUSTED
    except ValueError:
        level = TrustLevel.UNTRUSTED
    reasons = data.get("reasons", ())
    if not isinstance(reasons, (list, tuple)):
        reasons = ()
    return TrustDecision(
        level=level,
        allowed=bool(data.get("allowed", False)),
        requires_approval=bool(data.get("requires_approval", False)),
        reasons=tuple(str(item) for item in reasons),
        digest=str(data.get("digest", "")),
        allowed_exec=bool(data.get("allowed_exec", False)),
    )


class TrustPolicy:
    """基于来源作用域、内容摘要与可选签名的信任策略。

    :param trusted_keys: ``key_id -> 密钥字节`` 映射；密钥只用于 HMAC 校验，
        不落盘、不回显。
    :param granted_permissions: 当前已授予的权限集合；插件声明的权限必须是
        其子集，越权请求直接拒绝。
    """

    def __init__(
        self,
        *,
        trusted_keys: Mapping[str, bytes] | None = None,
        granted_permissions: Iterable[str] = (),
    ) -> None:
        self._keys: dict[str, bytes] = dict(trusted_keys or {})
        self._granted: frozenset[str] = frozenset(granted_permissions)

    @staticmethod
    def _level_for(source: str) -> TrustLevel:
        return _SOURCE_LEVELS.get(str(source).strip().lower(), TrustLevel.UNTRUSTED)

    @staticmethod
    def _verify_signature(
        digest: str,
        signature: str,
        keys: Mapping[str, bytes],
    ) -> bool:
        """校验 ``key_id:hex_hmac`` 形式的签名；未知 key 或 HMAC 不符返回 False。"""
        if not signature or ":" not in signature:
            return False
        if len(signature) > _MAX_SIGNATURE_BYTES:
            return False
        key_id, expected = signature.split(":", 1)
        key = keys.get(key_id.strip())
        if not key:
            return False
        try:
            expected_hmac = hmac.new(
                key, digest.encode("utf-8"), hashlib.sha256
            ).hexdigest()
        except ValueError:
            return False
        return hmac.compare_digest(expected_hmac, expected.strip().lower())

    def _has_executable(self, root: Path) -> bool:
        for path in _iter_regular_files(root):
            rel = path.relative_to(root).as_posix()
            top = rel.split("/", 1)[0]
            if top == _SCRIPT_DIR or path.suffix.lower() in _EXEC_SUFFIXES:
                return True
        return False

    def evaluate(
        self,
        *,
        root: Path,
        source: str,
        declared_permissions: Iterable[str] = (),
        signature: str | None = None,
        expected_digest: str | None = None,
        explicit_approval: bool = False,
        is_mcp_skill: bool = False,
    ) -> TrustDecision:
        """评估一个插件目录或技能目录。

        判定顺序：符号链接拒绝 → 摘要重算 → 权限子集 → 摘要比对 → 签名校验
        → 可执行脚本审批 → MCP 内联执行禁令。

        :param root: 待评估目录。
        :param source: 来源标识（``user/project/workspace/mcp/builtin/...``）。
        :param declared_permissions: 清单声明的权限列表。
        :param signature: 可选 ``key_id:hex_hmac`` 签名。
        :param expected_digest: 期望摘要；与重算结果不一致即拒绝。
        :param explicit_approval: 调用方是否已显式批准脚本类内容。
        :param is_mcp_skill: 是否为 MCP 来源技能；为真时禁止内联 Shell 执行。
        """
        reasons: list[str] = []
        level = self._level_for(source)

        # 1. 符号链接在遍历阶段已拒绝；目录不可读抛 TrustError 上交调用方。
        digest_hex = directory_digest(root)

        # 2. 权限必须是已授予集合的子集。
        declared = tuple(str(item) for item in declared_permissions)
        missing = sorted(item for item in declared if item not in self._granted)
        permission_denied = bool(missing)
        if missing:
            reasons.append("permission not granted: " + ", ".join(missing))

        # 3. 摘要不匹配：内容被篡改或快照已过期，拒绝。
        expected = (expected_digest or "").strip()
        digest_mismatch = bool(expected) and expected != digest_hex
        if digest_mismatch:
            reasons.append("content digest mismatch: tampered or stale snapshot")

        # 4. 签名校验：通过提升到 VERIFIED；失败必须拒绝。
        signature = signature or None
        signature_failed = False
        if signature is not None:
            if self._verify_signature(digest_hex, signature, self._keys):
                level = TrustLevel.VERIFIED
            else:
                signature_failed = True
                reasons.append("signature verification failed: unknown key or bad HMAC")

        # 5. 不可信来源携带可执行脚本：需要审批；未显式批准则拒绝。
        has_exec = self._has_executable(root)
        requires_approval = False
        approval_pending = False
        if has_exec and level < TrustLevel.USER:
            requires_approval = True
            reasons.append("untrusted source ships executable scripts; approval required")
            if not explicit_approval:
                approval_pending = True
            else:
                reasons.append("explicit approval granted by caller; scripts run under policy")

        # 6. MCP 来源技能不允许内联 Shell 执行；夹带脚本一并拒绝。
        allowed_exec = not is_mcp_skill
        if is_mcp_skill and has_exec:
            reasons.append("MCP-sourced skill must not inline shell execution")

        denied = (
            permission_denied
            or digest_mismatch
            or signature_failed
            or approval_pending
            or (is_mcp_skill and has_exec)
        )

        return TrustDecision(
            level=level,
            allowed=not denied,
            requires_approval=requires_approval,
            reasons=tuple(reasons),
            digest=digest_hex,
            allowed_exec=allowed_exec,
        )

    def evaluate_skill(
        self,
        root: Path,
        *,
        source: str,
        explicit_approval: bool = False,
    ) -> TrustDecision:
        """评估单个技能目录；``source="mcp"`` 时自动禁止内联 Shell 执行。"""
        return self.evaluate(
            root=root,
            source=source,
            explicit_approval=explicit_approval,
            is_mcp_skill=str(source).strip().lower() == "mcp",
        )


__all__ = [
    "TrustError",
    "TrustLevel",
    "TrustDecision",
    "TrustPolicy",
    "directory_digest",
    "decision_to_dict",
    "decision_from_dict",
]
