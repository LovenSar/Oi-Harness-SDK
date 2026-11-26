"""Skill frontmatter, argument substitution, and realpath dedupe."""
from __future__ import annotations

import unittest
from pathlib import Path

from agent_runtime.skills import (
    format_skills,
    parse_frontmatter,
    select_skills,
    substitute_arguments,
)


class SkillCardTests(unittest.TestCase):
    def test_frontmatter_and_legacy_directory_name(self):
        text = "---\nname: demo\ndescription: Parse flags\narguments: greeting name\n---\nBody\n"
        meta, body = parse_frontmatter(text)
        self.assertEqual(meta["name"], "demo")
        self.assertEqual(meta["description"], "Parse flags")
        self.assertEqual(meta["arguments"], "greeting name")
        self.assertIn("Body", body)
        with self.subTest("legacy"):
            import tempfile
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                (root / "injection").mkdir()
                (root / "injection" / "SKILL.md").write_text(
                    "SQL injection workflow", encoding="utf-8")
                selected = select_skills({"challenge": {"tags": ["sqli"]}}, root)
            self.assertEqual(selected[0][0], "injection")
            self.assertIn("SQL injection", selected[0][1])

    def test_three_argument_forms_and_append(self):
        rendered = substitute_arguments(
            "Hello $greeting $name $1 $2 $ARGUMENTS",
            "hello world",
            argument_names="greeting name")
        self.assertEqual(rendered, "Hello hello world hello world hello world")
        appended = substitute_arguments("static card", "hello world")
        self.assertTrue(appended.endswith("hello world"))
        self.assertIn("static card", appended)

    def test_realpath_dedupes_symlink_and_overlap(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real = root / "project"
            skill = real / "injection"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text("SQL injection workflow", encoding="utf-8")
            link = root / "link-project"
            try:
                link.symlink_to(real, target_is_directory=True)
            except OSError:
                link = real
            overlap = real / ".." / "project"
            selected = select_skills(
                {"challenge": {"tags": ["sqli"]}}, real,
                roots=[real, link, overlap], limit=5)
            self.assertEqual([name for name, _ in selected], ["injection"])

    def test_format_cap_and_no_shell_expansion(self):
        text = format_skills([("a", "x" * 7000)])
        self.assertLessEqual(len(text), 6000)
        source = Path("oi_core/skills.py").read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source)
        self.assertNotIn("subprocess", source)
        self.assertNotIn("os.system", source)
        selected = select_skills
        self.assertEqual(selected.__code__.co_varnames[:3], ("task", "root", "limit"))

    def test_skill_dir_is_an_absolute_pathlib_path(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "demo"
            directory.mkdir()
            rendered = substitute_arguments(
                "dir=${CLAUDE_SKILL_DIR}", None, skill_dir=directory)
            value = rendered.split("=", 1)[1]
            resolved = Path(value)
            self.assertTrue(resolved.is_absolute())
            self.assertEqual(resolved, directory.resolve())
            source = Path("oi_core/skills.py").read_text(encoding="utf-8")
            self.assertIn("Path(skill_dir).resolve()", source)
            self.assertNotIn("os.sep", source)


if __name__ == "__main__":
    unittest.main()
