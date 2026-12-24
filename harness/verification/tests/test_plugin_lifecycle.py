"""D12 插件生命周期：清单解析、作用域安装/启停/卸载、状态持久化、幂等与冲突。

全部用 ``tempfile.TemporaryDirectory``，跨平台，无外部副作用。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from oi_core.extensions.plugins import (
    PLUGIN_MANIFEST,
    PluginError,
    PluginManager,
    PluginManifest,
    load_manifest,
)
from oi_core.extensions.trust import TrustPolicy


def _build_plugin(
    base: Path,
    name: str,
    *,
    version: str = "1.0.0",
    skills: tuple[str, ...] = ("recon",),
    permissions: tuple[str, ...] = ("read",),
    mcp_servers: list[dict] | None = None,
    hooks: tuple[str, ...] = ("on_turn",),
    description: str = "demo plugin",
    author: str = "tester",
    manifest_overrides: dict | None = None,
    with_script: bool = False,
) -> Path:
    """在临时目录里搭一个插件源码树，返回源码目录。"""
    src = base / name
    src.mkdir(parents=True, exist_ok=True)
    manifest: dict = {
        "name": name,
        "version": version,
        "description": description,
        "author": author,
        "skills": list(skills),
        "mcp_servers": mcp_servers or [],
        "hooks": list(hooks),
        "permissions": list(permissions),
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (src / PLUGIN_MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    for skill in skills:
        skill_dir = src / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(f"# {name}/{skill}\n", encoding="utf-8")
    if with_script:
        scripts_dir = src / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (scripts_dir / "run.sh").write_text("#!/bin/sh\necho run\n", encoding="utf-8")
    return src


def _make_roots(temporary: str) -> dict[str, Path]:
    root = Path(temporary)
    return {
        "workspace": root / "workspace",
        "project": root / "project",
        "user": root / "user",
    }


def _manager(roots: dict[str, Path], policy: TrustPolicy | None = None) -> PluginManager:
    return PluginManager(
        workspace_root=roots["workspace"],
        project_root=roots["project"],
        user_root=roots["user"],
        policy=policy or TrustPolicy(granted_permissions={"read", "exec"}),
    )


class ManifestParseTests(unittest.TestCase):
    def test_load_manifest_parses_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = _build_plugin(
                Path(temporary),
                "demo-plugin",
                mcp_servers=[{"command": "npx", "args": ["mcp-server"]}],
                hooks=(["on_turn", "on_stop"]),
            )
            manifest = load_manifest(source)
            self.assertIsInstance(manifest, PluginManifest)
            self.assertEqual(manifest.name, "demo-plugin")
            self.assertEqual(manifest.version, "1.0.0")
            self.assertEqual(manifest.skills, ("recon",))
            self.assertEqual(manifest.hooks, ("on_turn", "on_stop"))
            self.assertEqual(manifest.permissions, ("read",))
            self.assertEqual(manifest.mcp_servers[0]["command"], "npx")

    def test_rejects_absolute_and_traversal_skill_paths(self):
        cases = ["../evil", "/etc/passwd", "a/../../b", "..\\escape"]
        cases.extend([r"nested\..\other", "X:/outside", "X:relative"])
        for bad in cases:
            with tempfile.TemporaryDirectory() as temporary:
                source = _build_plugin(
                    Path(temporary),
                    "demo",
                    skills=("recon",),
                    manifest_overrides={"skills": [bad]},
                )
                with self.assertRaises(PluginError):
                    load_manifest(source)

    def test_rejects_bad_name_and_empty_version(self):
        bad_names = ["", "has space", "123", "_under", "a" * 65]
        for bad in bad_names:
            with tempfile.TemporaryDirectory() as temporary:
                source = _build_plugin(
                    Path(temporary), "demo", manifest_overrides={"name": bad}
                )
                with self.assertRaises(PluginError):
                    load_manifest(source)
        with tempfile.TemporaryDirectory() as temporary:
            source = _build_plugin(
                Path(temporary), "demo", manifest_overrides={"version": "  "}
            )
            with self.assertRaises(PluginError):
                load_manifest(source)

    def test_missing_manifest_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "bare"
            source.mkdir()
            with self.assertRaises(PluginError):
                load_manifest(source)


class ScopeInstallTests(unittest.TestCase):
    def test_install_into_each_scope_and_precedence_resolution(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            source = _build_plugin(Path(temporary), "demo")
            manager.install(source, scope="user")
            manager.install(source, scope="project")
            manager.install(source, scope="workspace")

            listed = manager.list_plugins()
            self.assertEqual([entry.scope for entry in listed],
                             ["workspace", "project", "user"])
            resolved = manager.resolve("demo")
            # 优先级 workspace > project > user
            self.assertEqual(resolved.scope, "workspace")
            self.assertTrue(resolved.root.is_dir())

    def test_enable_disable_persists_across_manager_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            first = _manager(roots)
            source = _build_plugin(Path(temporary), "demo")
            first.install(source, scope="user", enable=False)
            self.assertEqual(first.enabled_plugins(), [])

            second = _manager(roots)
            self.assertEqual(second.enabled_plugins(), [])
            second.enable("demo")
            self.assertEqual([e.name for e in second.enabled_plugins()], ["demo"])

            third = _manager(roots)
            self.assertEqual([e.name for e in third.enabled_plugins()], ["demo"])
            third.disable("demo")
            self.assertEqual(third.enabled_plugins(), [])

            fourth = _manager(roots)
            self.assertEqual(fourth.enabled_plugins(), [])

    def test_uninstall_moves_to_trash_and_clears_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            source = _build_plugin(Path(temporary), "demo")
            manager.install(source, scope="project")
            target = manager.resolve("demo").root
            self.assertTrue(target.is_dir())

            trash_target = manager.uninstall("demo")
            self.assertFalse(target.exists())
            self.assertTrue(trash_target.is_dir())
            self.assertIsNone(manager.get("demo"))

            with self.assertRaises(PluginError):
                manager.uninstall("demo")

    def test_uninstall_cannot_escape_scope_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            source = _build_plugin(Path(temporary), "demo")
            manager.install(source, scope="user")

            scope_dir = manager._scope_plugins_dir("user")
            # 越出作用域根目录的路径必须被守卫拒绝，不能跟着目录穿越走。
            outside = scope_dir.parent / "escape"
            with self.assertRaises(PluginError):
                manager._safe_within(scope_dir, outside)

            # 正常卸载只隔离本作用域目录，不碰其它作用域。
            manager.uninstall("demo")
            self.assertFalse((roots["workspace"] / "plugins" / "demo").exists())
            self.assertFalse((roots["project"] / "plugins" / "demo").exists())

    def test_state_corrupt_is_failsafe_without_crash(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            first = _manager(roots)
            source = _build_plugin(Path(temporary), "demo")
            first.install(source, scope="user")

            state_file = roots["workspace"] / "plugins_state.json"
            state_file.write_text("{ this is not json", encoding="utf-8")

            # 状态损坏时回退为空状态，管理器构造不崩；启用列表为空。
            recovered = _manager(roots)
            self.assertEqual(recovered.enabled_plugins(), [])
            self.assertEqual(recovered._state["plugins"], {})

    def test_idempotent_install_and_version_conflict(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            source = _build_plugin(Path(temporary), "demo", version="1.0.0")
            first = manager.install(source, scope="user")
            # 同源同版本重复安装：幂等返回，不报错。
            second = manager.install(source, scope="user")
            self.assertEqual(first.name, second.name)

            upgraded = _build_plugin(Path(temporary), "demo", version="2.0.0")
            with self.assertRaises(PluginError):
                manager.install(upgraded, scope="user")

            # 显式 replace=True 允许覆盖升级。
            replaced = manager.install(upgraded, scope="user", replace=True)
            self.assertEqual(replaced.version, "2.0.0")
            self.assertEqual(manager.resolve("demo").manifest.version, "2.0.0")

    def test_install_rejects_symlink_in_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            source = _build_plugin(Path(temporary), "demo")
            link = source / "link"
            with mock.patch.object(Path, "is_symlink", autospec=True) as sym, \
                    mock.patch.object(Path, "rglob", autospec=True) as rglob:
                sym.side_effect = lambda self: self.name == "link"
                rglob.side_effect = lambda self, pattern: iter([link])
                with self.assertRaises(PluginError):
                    manager.install(source, scope="user")

    def test_activate_returns_assembled_components(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            source = _build_plugin(
                Path(temporary),
                "demo",
                skills=("recon", "notes"),
                mcp_servers=[{"command": "npx", "args": ["server"]}],
                hooks=("on_turn",),
            )
            manager.install(source, scope="workspace")
            activated = manager.activate("demo")

            self.assertEqual(activated.name, "demo")
            self.assertEqual(activated.scope, "workspace")
            self.assertEqual(len(activated.skills), 2)
            for skill_dir in activated.skills:
                self.assertTrue((skill_dir / "SKILL.md").is_file())
            self.assertEqual(activated.mcp_servers[0]["command"], "npx")
            self.assertEqual(activated.hooks, ("on_turn",))
            self.assertTrue(activated.trust.allowed)

    def test_install_and_activation_blocked_when_trust_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            roots = _make_roots(temporary)
            manager = _manager(roots)
            # 不可信来源携带脚本，未显式批准：安装直接回滚并报错。
            source = _build_plugin(
                Path(temporary), "risky", with_script=True, permissions=("read",)
            )
            with self.assertRaises(PluginError):
                manager.install(source, scope="workspace")
            self.assertIsNone(manager.get("risky"))

            # 带显式批准可以安装；信任结论记录审批理由。
            approved = manager.install(
                source, scope="workspace", explicit_approval=True
            )
            self.assertEqual(approved.name, "risky")
            activated = manager.activate("risky")
            self.assertTrue(activated.trust.requires_approval)
            self.assertTrue(any("approval" in reason for reason in activated.trust.reasons))


if __name__ == "__main__":
    unittest.main()
