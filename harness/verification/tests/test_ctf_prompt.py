"""Segment-level tests for the CTF system prompt composition."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.domains import ctf_prompt


def _deps(worker: bool) -> ctf_prompt.PromptDeps:
    return ctf_prompt.PromptDeps(
        worker=worker,
        task_with_tags=lambda task: task,
        workspace_root=lambda work_dir: Path(work_dir or "."),
        ensure_original_prompt=None,
        prompt_snapshot=lambda task: "",
        read_note_summary=None,
        load_case_card=lambda challenge_id: "",
        is_reverse_challenge=lambda challenge: False,
        load_playbook=lambda: "",
        load_relevant_knowledge=lambda tags, description, category: "",
        knowledge_chars=5200,
        os_name="posix",
    )


class PromptSegmentTests(unittest.TestCase):
    def test_header_keeps_the_language_contract(self):
        self.assertIn("Simplified Chinese", "\n".join(ctf_prompt.header_lines()))

    def test_platform_section_is_empty_in_worker_mode(self):
        self.assertEqual(ctf_prompt.platform_tool_lines(_deps(worker=True)), [])

    def test_platform_section_announces_commander_tools(self):
        lines = ctf_prompt.platform_tool_lines(_deps(worker=False))
        joined = "\n".join(lines)
        self.assertIn("fleet_status", joined)
        # configure_platform was removed from the registry: the platform
        # endpoint and credential contract belong to the runtime.
        self.assertNotIn("configure_platform", joined)

    def test_worker_prompt_excludes_platform_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = ctf_prompt.build_system_prompt(
                {"challenge": {"name": "C1", "category": "web"}}, {}, {},
                work_dir=temporary, deps=_deps(worker=True))
        self.assertNotIn("configure_platform", prompt)
        self.assertNotIn("fleet_status", prompt)
        self.assertNotIn("get_instance", prompt)
        self.assertIn("mcp is disabled in router worker mode.", prompt)

    def test_commander_prompt_includes_platform_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = ctf_prompt.build_system_prompt(
                {"challenge": {"name": "C1", "category": "web"}}, {}, {},
                work_dir=temporary, deps=_deps(worker=False))
        self.assertIn("fleet_status", prompt)
        # submit_flag is not advertised: the model submits through the
        # platform endpoint itself, so the harness names no submission tool.
        self.assertNotIn("submit_flag", prompt)
        self.assertIn("record_answer", prompt)

    def test_challenge_section_carries_challenge_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            lines = ctf_prompt.challenge_section_lines(
                {"challenge": {"name": "Web Flag", "category": "web"}},
                {}, {}, workspace, workspace.as_posix(), _deps(worker=False))
        self.assertIn("Web Flag", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
