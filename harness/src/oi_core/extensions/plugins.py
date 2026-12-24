"""D12 插件架构与生命周期：清单解析、三作用域安装/启停/卸载、状态持久化。

作用域与优先级（resolve 时高优先级覆盖低优先级）：

    workspace > project > user

物理布局：``<scope_root>/plugins/<plugin_name>/``；卸载先隔离到
``<scope_root>/plugins/.trash/``，可恢复。

平台无关：只使用 ``pathlib``、``os.replace``（经存储原语）与
``shutil.copy2``，不写死分隔符，不依赖 win32/ctypes。
"""
from __future__ import annotations

import json
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Any

from ..storage.atomic import atomic_json, read_artifact
from .trust import (
    TrustDecision,
    TrustError,
    TrustPolicy,
    decision_from_dict,
    decision_to_dict,
)

PLUGIN_MANIFEST = "plugin.json"
STATE_FILE_NAME = "plugins_state.json"
TRASH_DIR = ".trash"

#: 插件名：字母开头，可含数字、点、下划线、连字符，最长 64 字符。
_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,63}")

#: 作用域优先级，从高到低。
SCOPE_PRECEDENCE: tuple[str, ...] = ("workspace", "project", "user")


class PluginError(RuntimeError):
    """清单非法、安装冲突、作用域越界或生命周期操作失败。"""


def _safe_relative(rel: str, *, field_name: str) -> Path:
    """校验清单里的相对路径：拒绝绝对路径、盘符与 ``..`` 越界。"""
    if not isinstance(rel, str) or not rel.strip():
        raise PluginError(f"{field_name} must be a non-empty relative path")
    raw = rel.replace("\\", "/")
    if raw.startswith("/") or PureWindowsPath(raw).drive:
        raise PluginError(f"{field_name} must not be absolute: {rel!r}")
    candidate = Path(rel)
    if candidate.is_absolute() or candidate.drive:
        raise PluginError(f"{field_name} must not be absolute: {rel!r}")
    if ".." in raw.split("/"):
        raise PluginError(f"{field_name} must not escape the plugin root: {rel!r}")
    return candidate


def _as_text_list(value: Any, field_name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise PluginError(f"{field_name} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PluginError(f"{field_name} entries must be non-empty strings")
        out.append(item)
    return tuple(out)


@dataclass(frozen=True)
class PluginManifest:
    """冻结的插件清单：名称、版本、技能目录、MCP 配置、钩子与声明权限。"""

    name: str
    version: str
    description: str = ""
    author: str = ""
    skills: tuple[str, ...] = ()
    mcp_servers: tuple[Mapping[str, Any], ...] = ()
    hooks: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    digest: str = ""
    signature: str = ""


def load_manifest(plugin_dir: str | Path) -> PluginManifest:
    """从插件目录读取并校验 ``plugin.json``；非法清单抛 :class:`PluginError`。"""
    directory = Path(plugin_dir)
    manifest_path = directory / PLUGIN_MANIFEST
    if not manifest_path.is_file():
        raise PluginError(f"missing {PLUGIN_MANIFEST} in {directory}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PluginError(f"invalid JSON in {manifest_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PluginError(f"{manifest_path} must contain a JSON object")

    name = data.get("name")
    if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
        raise PluginError(
            "plugin name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}"
        )
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise PluginError("plugin version must be a non-empty string")

    skills = _as_text_list(data.get("skills"), "skills")
    for rel in skills:
        _safe_relative(rel, field_name="skills")
    hooks = _as_text_list(data.get("hooks"), "hooks")
    permissions = _as_text_list(data.get("permissions"), "permissions")

    raw_mcp = data.get("mcp_servers")
    mcp_servers: list[Mapping[str, Any]] = []
    if raw_mcp is not None:
        if isinstance(raw_mcp, Mapping):
            raw_mcp = [raw_mcp]
        if not isinstance(raw_mcp, Sequence):
            raise PluginError("mcp_servers must be a mapping or a list of mappings")
        for entry in raw_mcp:
            if not isinstance(entry, Mapping):
                raise PluginError("mcp_servers entries must be mappings")
            mcp_servers.append(MappingProxyType({str(k): v for k, v in entry.items()}))

    description = data.get("description")
    author = data.get("author")
    digest = data.get("digest")
    signature = data.get("signature")
    return PluginManifest(
        name=name,
        version=version.strip(),
        description=description if isinstance(description, str) else "",
        author=author if isinstance(author, str) else "",
        skills=skills,
        hooks=hooks,
        permissions=permissions,
        mcp_servers=tuple(mcp_servers),
        digest=digest if isinstance(digest, str) else "",
        signature=signature if isinstance(signature, str) else "",
    )


@dataclass(frozen=True)
class ResolvedPlugin:
    """按作用域优先级解析出的插件定位信息。"""

    name: str
    scope: str
    root: Path
    manifest: PluginManifest
    trust: TrustDecision


@dataclass(frozen=True)
class ActivatedPlugin:
    """激活后可装配的组件：技能目录、MCP 配置、钩子声明与信任结论。"""

    name: str
    scope: str
    root: Path
    skills: tuple[Path, ...]
    mcp_servers: tuple[Mapping[str, Any], ...]
    hooks: tuple[str, ...]
    trust: TrustDecision


class PluginManager:
    """插件生命周期管理器。

    构造时注入三个作用域根目录（均可指向临时目录，便于测试）：

    * ``workspace_root``：当前工作区，优先级最高；
    * ``project_root``：项目级共享；
    * ``user_root``：用户全局。

    状态写入 ``plugins_state.json``，临时文件 + ``os.replace`` 原子落盘；
    状态文件损坏时回退为空状态，不崩溃。
    """

    def __init__(
        self,
        *,
        workspace_root: str | Path,
        project_root: str | Path,
        user_root: str | Path,
        policy: TrustPolicy | None = None,
        state_file: str | Path | None = None,
    ) -> None:
        self._roots: dict[str, Path] = {
            "workspace": Path(workspace_root),
            "project": Path(project_root),
            "user": Path(user_root),
        }
        self._policy = policy or TrustPolicy()
        self._state_file = (
            Path(state_file) if state_file else self._roots["workspace"] / STATE_FILE_NAME
        )
        self._state: dict[str, Any] = self._load_state()

    # ------------------------------------------------------------------ 状态

    def _load_state(self) -> dict[str, Any]:
        """读取状态；文件缺失、损坏或结构非法时 fail-safe 回退为空状态。"""
        try:
            data = read_artifact(self._state_file)
        except (OSError, ValueError, TrustError):
            return {"plugins": {}}
        plugins = data.get("plugins")
        if not isinstance(plugins, dict):
            return {"plugins": {}}
        return {
            "plugins": {k: v for k, v in plugins.items() if isinstance(v, dict)}
        }

    def _save_state(self) -> None:
        atomic_json(self._state_file, self._state)

    # ------------------------------------------------------------------ 路径

    def _scope_plugins_dir(self, scope: str) -> Path:
        if scope not in self._roots:
            raise PluginError(f"unknown scope: {scope!r}")
        return self._roots[scope] / "plugins"

    def _target_dir(self, scope: str, name: str) -> Path:
        return self._scope_plugins_dir(scope) / name

    @staticmethod
    def _safe_within(scope_dir: Path, target: Path) -> Path:
        """确认 target 位于 scope_dir 之内，禁止越过作用域根目录。"""
        scope_resolved = scope_dir.resolve()
        target_resolved = target.resolve()
        if scope_resolved != target_resolved and scope_resolved not in target_resolved.parents:
            raise PluginError(f"path escapes scope root: {target}")
        return target_resolved

    @staticmethod
    def _reject_symlinks(root: Path) -> None:
        for path in root.rglob("*"):
            if path.is_symlink():
                raise PluginError(f"symlink not allowed in plugin source: {path}")

    # ------------------------------------------------------------------ 安装

    def install(
        self,
        source_dir: str | Path,
        *,
        scope: str,
        enable: bool = True,
        replace: bool = False,
        explicit_approval: bool = False,
    ) -> PluginManifest:
        """安装插件到指定作用域。

        * 拒绝无效清单、非法名称与目录内符号链接；
        * 同名已安装时，同版本视为幂等直接返回；不同版本冲突报错，
          除非显式 ``replace=True`` 覆盖升级；
        * 安装后必须通过信任评估，否则回滚已复制的目录。
        """
        source = Path(source_dir)
        if not source.is_dir():
            raise PluginError(f"source directory not found: {source}")
        manifest = load_manifest(source)

        scope_dir = self._scope_plugins_dir(scope)
        target = self._safe_within(scope_dir, self._target_dir(scope, manifest.name))

        if target.is_dir():
            existing = self._safe_load_manifest(target)
            same_version = existing is not None and existing.version == manifest.version
            if not replace:
                if same_version:
                    return manifest
                raise PluginError(
                    f"plugin {manifest.name!r} already installed in scope {scope}"
                )
            shutil.rmtree(target)

        self._reject_symlinks(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target, symlinks=False)

        try:
            decision = self._policy.evaluate(
                root=target,
                source=scope,
                declared_permissions=manifest.permissions,
                signature=manifest.signature or None,
                expected_digest=manifest.digest or None,
                explicit_approval=explicit_approval,
            )
        except TrustError as exc:
            shutil.rmtree(target)
            raise PluginError(f"trust evaluation failed: {exc}") from exc

        if not decision.allowed:
            shutil.rmtree(target)
            raise PluginError(
                f"plugin {manifest.name!r} rejected by trust policy: "
                + "; ".join(decision.reasons)
            )

        self._state["plugins"][manifest.name] = {
            "scope": scope,
            "enabled": bool(enable),
            "version": manifest.version,
            "digest": decision.digest,
            "approved": bool(explicit_approval),
            "trust": decision_to_dict(decision),
        }
        self._save_state()
        return manifest

    @staticmethod
    def _safe_load_manifest(directory: Path) -> PluginManifest | None:
        try:
            return load_manifest(directory)
        except PluginError:
            return None

    # ------------------------------------------------------------------ 启停

    def _require_entry(self, name: str) -> dict[str, Any]:
        entry = self._state["plugins"].get(name)
        if entry is None:
            raise PluginError(f"plugin {name!r} is not installed")
        scope = entry.get("scope")
        if not isinstance(scope, str) or scope not in self._roots:
            raise PluginError(f"plugin {name!r} has an invalid stored scope")
        target = self._target_dir(scope, name)
        if not target.is_dir():
            raise PluginError(f"plugin {name!r} is missing on disk")
        return entry

    def enable(self, name: str) -> None:
        """启用已安装插件；未安装或目录缺失报错。"""
        entry = self._require_entry(name)
        entry["enabled"] = True
        self._save_state()

    def disable(self, name: str) -> None:
        """禁用已安装插件；状态保留，可再次启用。"""
        entry = self._require_entry(name)
        entry["enabled"] = False
        self._save_state()

    # ------------------------------------------------------------------ 卸载

    def uninstall(self, name: str) -> Path:
        """卸载插件：隔离到作用域下 ``.trash`` 目录（可恢复），并清除状态。

        只允许移动作用域根目录之内自己安装的目录；越界路径直接拒绝。
        """
        entry = self._state["plugins"].get(name)
        if entry is None:
            raise PluginError(f"plugin {name!r} is not installed")
        scope = entry.get("scope")
        if not isinstance(scope, str) or scope not in self._roots:
            raise PluginError(f"plugin {name!r} has an invalid stored scope")

        scope_dir = self._scope_plugins_dir(scope)
        target = self._safe_within(scope_dir, self._target_dir(scope, name))

        trash_root = scope_dir / TRASH_DIR
        trash_root.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        trash_target = trash_root / f"{name}-{stamp}"
        if target.is_dir():
            shutil.move(str(target), str(trash_target))

        self._state["plugins"].pop(name, None)
        self._save_state()
        return trash_target

    # ------------------------------------------------------------------ 查询

    def list_plugins(self) -> list[ResolvedPlugin]:
        """列出全部作用域内的插件，按 ``workspace > project > user`` 顺序。"""
        entries: list[ResolvedPlugin] = []
        for scope in SCOPE_PRECEDENCE:
            plugins_dir = self._scope_plugins_dir(scope)
            if not plugins_dir.is_dir():
                continue
            for child in sorted(plugins_dir.iterdir()):
                if not child.is_dir() or child.name == TRASH_DIR or child.is_symlink():
                    continue
                manifest = self._safe_load_manifest(child)
                if manifest is None:
                    continue
                state_entry = self._state["plugins"].get(manifest.name, {})
                trust = self._trust_from_state(scope, child, manifest, state_entry)
                entries.append(
                    ResolvedPlugin(manifest.name, scope, child, manifest, trust)
                )
        return entries

    def _trust_from_state(
        self,
        scope: str,
        root: Path,
        manifest: PluginManifest,
        state_entry: Mapping[str, Any],
    ) -> TrustDecision:
        stored = state_entry.get("trust")
        if isinstance(stored, Mapping):
            return decision_from_dict(stored)
        return self._policy.evaluate(
            root=root,
            source=scope,
            declared_permissions=manifest.permissions,
            signature=manifest.signature or None,
            expected_digest=manifest.digest or None,
            explicit_approval=bool(state_entry.get("approved", False)),
        )

    def get(self, name: str) -> ResolvedPlugin | None:
        """按优先级返回首个匹配插件；不存在返回 None。"""
        for entry in self.list_plugins():
            if entry.name == name:
                return entry
        return None

    def resolve(self, name: str) -> ResolvedPlugin:
        """按优先级解析插件；不存在抛 :class:`PluginError`。"""
        found = self.get(name)
        if found is None:
            raise PluginError(f"plugin {name!r} not found in any scope")
        return found

    def enabled_plugins(self) -> list[ResolvedPlugin]:
        """当前处于启用状态的插件列表。"""
        return [
            entry
            for entry in self.list_plugins()
            if self._state["plugins"].get(entry.name, {}).get("enabled", False)
        ]

    # ------------------------------------------------------------------ 激活

    def activate(self, name: str) -> ActivatedPlugin:
        """激活插件：激活前必须再次经过信任评估，未放行则报错。

        返回可装配的技能目录、MCP 配置与钩子声明。
        """
        resolved = self.resolve(name)
        state_entry = self._state["plugins"].get(name, {})
        decision = self._policy.evaluate(
            root=resolved.root,
            source=resolved.scope,
            declared_permissions=resolved.manifest.permissions,
            signature=resolved.manifest.signature or None,
            expected_digest=resolved.manifest.digest or None,
            explicit_approval=bool(state_entry.get("approved", False)),
        )
        if not decision.allowed:
            raise PluginError(
                f"plugin {name!r} blocked at activation: "
                + "; ".join(decision.reasons)
            )
        skills = tuple(resolved.root / rel for rel in resolved.manifest.skills)
        return ActivatedPlugin(
            name=resolved.name,
            scope=resolved.scope,
            root=resolved.root,
            skills=skills,
            mcp_servers=resolved.manifest.mcp_servers,
            hooks=resolved.manifest.hooks,
            trust=decision,
        )


__all__ = [
    "PluginError",
    "PluginManifest",
    "ResolvedPlugin",
    "ActivatedPlugin",
    "PluginManager",
    "load_manifest",
    "PLUGIN_MANIFEST",
    "STATE_FILE_NAME",
    "TRASH_DIR",
    "SCOPE_PRECEDENCE",
]
