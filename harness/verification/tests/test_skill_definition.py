"""D10：SKILL.md frontmatter 全字段解析、别名、布尔/列表容错与占位符替换。"""
from __future__ import annotations

import unittest
from pathlib import Path

from oi_core.skills import (
    parse_frontmatter,
    parse_skill_definition,
    substitute_arguments,
)

SOURCE = Path("harness/src/oi_core/skills.py")

FULL_FRONTMATTER = """---
name: demo
description: Demo card
when-to-use: when the task touches files
arguments: greeting name
argument-hint: <greeting> <name>
allowed-tools: [read_file, bash]
model: claude-sonnet-4
effort: medium
user-invocable: true
disable-model-invocation: false
context: full
agent: explorer
version: 1.2.0
paths: "*.py, src/**"
hooks: PreToolUse bash
alwaysLoad: yes
---
Body text
"""


class SkillDefinitionTests(unittest.TestCase):
    def test_full_fields_parse_to_typed_definition(self):
        definition = parse_skill_definition(FULL_FRONTMATTER)
        self.assertEqual(definition.name, "demo")
        self.assertEqual(definition.description, "Demo card")
        self.assertEqual(definition.when_to_use, "when the task touches files")
        self.assertEqual(definition.arguments, ("greeting", "name"))
        self.assertEqual(definition.argument_hint, "<greeting> <name>")
        self.assertEqual(definition.allowed_tools, ("read_file", "bash"))
        self.assertEqual(definition.model, "claude-sonnet-4")
        self.assertEqual(definition.effort, "medium")
        self.assertIs(definition.user_invocable, True)
        self.assertIs(definition.disable_model_invocation, False)
        self.assertEqual(definition.context, "full")
        self.assertEqual(definition.agent, "explorer")
        self.assertEqual(definition.version, "1.2.0")
        self.assertEqual(definition.paths, ("*.py", "src/**"))
        self.assertEqual(definition.hooks, "PreToolUse bash")
        self.assertIs(definition.always_load, True)
        self.assertIn("Body text", definition.body)
        self.assertIsNone(definition.directory)

    def test_snake_case_aliases_are_accepted(self):
        text = """---
name: alias
when_to_use: snake style
argument_hint: <arg>
allowed_tools: grep, curl
user_invocable: yes
disable_model_invocation: 0
always_load: No
---
"""
        definition = parse_skill_definition(text)
        self.assertEqual(definition.when_to_use, "snake style")
        self.assertEqual(definition.argument_hint, "<arg>")
        self.assertEqual(definition.allowed_tools, ("grep", "curl"))
        self.assertIs(definition.user_invocable, True)
        self.assertIs(definition.disable_model_invocation, False)
        self.assertIs(definition.always_load, False)

    def test_boolean_literals_are_case_insensitive(self):
        cases = {
            "true": True, "TRUE": True, "Yes": True, "1": True, "on": True,
            "false": False, "FALSE": False, "No": False, "0": False, "off": False,
            "maybe": False, "": False, "2": False,
        }
        for literal, expected in cases.items():
            with self.subTest(literal=literal):
                definition = parse_skill_definition(
                    f"---\nname: b\nuser-invocable: {literal}\n---\n")
                self.assertIs(definition.user_invocable, expected)

    def test_list_and_word_splitting(self):
        bracket = parse_skill_definition(
            "---\nname: l\nallowed-tools: [a, b, c]\npaths: [x]\n---\n")
        self.assertEqual(bracket.allowed_tools, ("a", "b", "c"))
        self.assertEqual(bracket.paths, ("x",))

        comma = parse_skill_definition(
            "---\nname: l\nallowed-tools: d, e\npaths: f, g\n---\n")
        self.assertEqual(comma.allowed_tools, ("d", "e"))
        self.assertEqual(comma.paths, ("f", "g"))

        words = parse_skill_definition(
            "---\nname: w\narguments: one two three\n---\n")
        self.assertEqual(words.arguments, ("one", "two", "three"))

    def test_malformed_frontmatter_does_not_crash(self):
        plain = parse_skill_definition("just a plain card, no frontmatter")
        self.assertEqual(plain.name, "")
        self.assertEqual(plain.arguments, ())
        self.assertEqual(plain.allowed_tools, ())
        self.assertIs(plain.always_load, False)
        self.assertIn("plain card", plain.body)

        unclosed = parse_skill_definition("---\nname: broken\nbody line")
        self.assertEqual(unclosed.name, "")
        self.assertIn("broken", unclosed.body)

        skipped = parse_skill_definition(
            "---\nname: keep\nno colon here\ndescription: kept\n---\nbody\n")
        self.assertEqual(skipped.name, "keep")
        self.assertEqual(skipped.description, "kept")

    def test_parse_frontmatter_keeps_legacy_signature(self):
        meta, body = parse_frontmatter("---\nname: legacy\ndescription: d\n---\nBody\n")
        self.assertIsInstance(meta, dict)
        self.assertEqual(meta["name"], "legacy")
        self.assertTrue(body.endswith("\n"))
        plain_meta, plain_body = parse_frontmatter("no frontmatter")
        self.assertEqual(plain_meta, {})
        self.assertEqual(plain_body, "no frontmatter")

    def test_session_id_replaced_only_when_passed(self):
        rendered = substitute_arguments(
            "sid=${CLAUDE_SESSION_ID}", None, session_id="s-123")
        self.assertEqual(rendered, "sid=s-123")

        retained = substitute_arguments("sid=${CLAUDE_SESSION_ID}", None)
        self.assertEqual(retained, "sid=${CLAUDE_SESSION_ID}")

        combined = substitute_arguments(
            "sid=${CLAUDE_SESSION_ID} arg=$ARGUMENTS", "hello world",
            session_id="s-456")
        self.assertEqual(combined, "sid=s-456 arg=hello world")

    def test_source_has_no_shell_expansion_primitives(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("shell=True", source)
        self.assertNotIn("subprocess", source)
        self.assertNotIn("os.system", source)
        self.assertNotIn("os.sep", source)


if __name__ == "__main__":
    unittest.main()
