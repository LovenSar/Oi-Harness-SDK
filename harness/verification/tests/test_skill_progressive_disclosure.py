"""D11：两级渐进披露、条件激活、alwaysLoad 注入与向上发现去重。"""
from __future__ import annotations

import unittest
from pathlib import Path

from oi_core.skills import (
    SkillIndexEntry,
    always_loaded_skills,
    build_skill_index,
    discover_skill_roots,
    load_skill,
    render_skill_index,
    select_skills,
)


def _make_skill(root: Path, name: str, frontmatter: str, body: str = "Skill body",
                resources: list[str] | None = None,
                scripts: list[str] | None = None) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")
    for bucket, rels in (("resources", resources or []), ("scripts", scripts or [])):
        for rel in rels:
            target = skill_dir / bucket / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("placeholder", encoding="utf-8")
    return skill_dir


class SkillIndexTests(unittest.TestCase):
    def test_index_entry_excludes_body_and_lists_resources_scripts(self):
        root = Path(self.temporary)
        _make_skill(root, "injection",
                    "name: injection\ndescription: 注入卡",
                    resources=["notes/a.md"], scripts=["run.sh"])
        entries = build_skill_index(root)
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIsInstance(entry, SkillIndexEntry)
        self.assertEqual(entry.name, "injection")
        self.assertEqual(entry.description, "注入卡")
        self.assertEqual(entry.resources, ("resources/notes/a.md",))
        self.assertEqual(entry.scripts, ("scripts/run.sh",))
        # 第一级索引不得携带正文。
        self.assertNotIn("body", SkillIndexEntry.__dataclass_fields__)
        self.assertNotIn("Skill body", render_skill_index(entries))

    def test_load_skill_returns_full_body_on_demand(self):
        root = Path(self.temporary)
        _make_skill(root, "injection", "name: injection\ndescription: d",
                    body="Full workflow body")
        definition = load_skill(root, "injection")
        self.assertIsNotNone(definition)
        self.assertIn("Full workflow body", definition.body)
        self.assertIsNone(load_skill(root, "no-such-skill"))

    def test_paths_condition_activates_on_match_and_skips_on_miss(self):
        root = Path(self.temporary)
        _make_skill(root, "injection",
                    "name: injection\ndescription: 注入\npaths: [\"*.py\"]")
        _make_skill(root, "webapp-entry", "name: webapp-entry\ndescription: web 入口")

        hit = select_skills(
            {"challenge": {"tags": ["sqli"]}, "paths": ["src/app.py"]}, root)
        self.assertEqual([name for name, _ in hit], ["injection"])

        miss = select_skills(
            {"challenge": {"tags": ["sqli"]}, "paths": ["README.md"]}, root)
        self.assertNotIn("injection", [name for name, _ in miss])

        via_files = select_skills(
            {"challenge": {"tags": ["sqli"], "files": ["main.py"]}}, root)
        self.assertEqual([name for name, _ in via_files], ["injection"])

        no_paths_falls_back = select_skills({"challenge": {"tags": []}}, root)
        self.assertEqual([name for name, _ in no_paths_falls_back], ["webapp-entry"])

    def test_disable_model_invocation_skill_is_skipped(self):
        root = Path(self.temporary)
        _make_skill(root, "osint-persona",
                    "name: osint-persona\ndescription: osint 卡\n"
                    "disable-model-invocation: true")
        selected = select_skills(
            {"challenge": {"description": "osint on the founder"}}, root)
        self.assertNotIn("osint-persona", [name for name, _ in selected])

    def test_always_load_skills_are_collected(self):
        root = Path(self.temporary)
        _make_skill(root, "always-card",
                    "name: always-card\nalwaysLoad: yes", body="Always body")
        _make_skill(root, "normal-card", "name: normal-card")
        loaded = always_loaded_skills(root)
        self.assertEqual([definition.name for definition in loaded], ["always-card"])
        self.assertIn("Always body", loaded[0].body)

    def test_discover_roots_walks_up_and_dedupes_realpath(self):
        root = Path(self.temporary)
        project = root / "project"
        marker = project / ".claude" / "skills"
        marker.mkdir(parents=True)
        deep = project / "src" / "deep"
        deep.mkdir(parents=True)

        # deep -> src -> project 两层内命中 marker，不继续扫到上层主目录。
        roots = discover_skill_roots(deep, max_depth=2)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0], marker.resolve())

        # 重叠路径经 realpath 去重，不重复收录。
        overlap = project / "src" / ".."
        again = discover_skill_roots(overlap, max_depth=2)
        self.assertEqual([str(item) for item in again], [str(marker.resolve())])

        # max_depth=0 不向上查找，返回空。
        self.assertEqual(discover_skill_roots(deep, max_depth=0), [])

    def test_index_is_capped_by_max_entries_and_render_limit(self):
        root = Path(self.temporary)
        for name in ("alpha", "beta", "gamma"):
            _make_skill(root, name, f"name: {name}\ndescription: {name} card")
        entries = build_skill_index(root, max_entries=2)
        self.assertEqual(len(entries), 2)

        rendered = render_skill_index(build_skill_index(root), limit=10)
        self.assertLessEqual(len(rendered), 10)

    def test_legacy_signature_and_behavior_are_preserved(self):
        root = Path(self.temporary)
        _make_skill(root, "injection", "name: injection\ndescription: d")
        _make_skill(root, "webapp-entry", "name: webapp-entry\ndescription: web")
        self.assertEqual(
            select_skills.__code__.co_varnames[:3], ("task", "root", "limit"))

        sqli = select_skills({"challenge": {"tags": ["sqli"]}}, root)
        self.assertEqual([name for name, _ in sqli], ["injection"])
        fallback = select_skills({"challenge": {"tags": []}}, root)
        self.assertEqual([name for name, _ in fallback], ["webapp-entry"])

    def setUp(self):
        import tempfile
        self.temporary = tempfile.mkdtemp()


if __name__ == "__main__":
    unittest.main()
