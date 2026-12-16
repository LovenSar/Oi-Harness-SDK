"""Segment-level tests for the CTF system prompt composition."""
from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from adapters.ctf import ctf_prompt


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

    def test_router_managed_worker_prompt_never_exposes_submission_credentials(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"CTF_ROUTER_MANAGED_SUBMISSION": "1",
                             "CTF_PLATFORM_AUTHORIZED": "1",
                             "CTF_PLATFORM_DOC": "private-doc"}, clear=False):
            prompt = ctf_prompt.build_system_prompt(
                {"challenge": {"name": "C1", "category": "web"}}, {}, {},
                work_dir=temporary, deps=_deps(worker=True))
        self.assertNotIn("configure_platform", prompt)
        self.assertNotIn("fleet_status", prompt)
        self.assertNotIn("get_instance", prompt)
        self.assertIn("mcp is disabled in router worker mode.", prompt)
        self.assertIn("Router-managed flag submission", prompt)
        self.assertIn("record_answer as a candidate", prompt)
        self.assertIn("The Router alone submits candidates", prompt)
        self.assertIn("Do not read platform credentials", prompt)
        self.assertNotIn("private-doc", prompt)
        self.assertNotIn("CTF_PLATFORM_BASE_ENV", prompt)
        self.assertNotIn("CTF_PLATFORM_TOKEN_ENV", prompt)
        self.assertNotIn("Use bash and curl", prompt)
        self.assertIn("must never be reported as solved", prompt)
        self.assertNotIn("verifies and submits", prompt)

    def test_unauthorized_worker_prompt_keeps_local_answer_semantics(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
                os.environ, {"CTF_PLATFORM_AUTHORIZED": ""}, clear=False):
            prompt = ctf_prompt.build_system_prompt(
                {"challenge": {"name": "C1", "category": "web"}}, {}, {},
                work_dir=temporary, deps=_deps(worker=True))
        self.assertIn("record_answer for local grading", prompt)
        self.assertNotIn("$CTF_PLATFORM_DOC", prompt)
        self.assertNotIn("CTF_PLATFORM_BASE_ENV", prompt)
        self.assertNotIn("CTF_PLATFORM_TOKEN_ENV", prompt)
        self.assertNotIn("Use bash and curl", prompt)
        self.assertNotIn("platform has not accepted", prompt)
        self.assertNotIn("platform confirms every answer is accepted", prompt)
        self.assertNotIn("submit_flag", prompt)

    def test_worker_question_prompt_omits_platform_specific_shape(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = ctf_prompt.build_system_prompt(
                {
                    "challenge": {"name": "C1", "category": "web"},
                    "questions": [{
                        "id": "q1", "prompt": "Choose the answer",
                        "choices": ["choice-secret-marker"],
                        "mode": "multi_select", "answered_correctly": True,
                        "attempts_remaining": 0,
                    }],
                }, {}, {}, work_dir=temporary, deps=_deps(worker=True))
        self.assertIn("q1=Choose the answer", prompt)
        self.assertNotIn("choice-secret-marker", prompt)
        self.assertNotIn("multi_select", prompt)
        self.assertNotIn("attempts_remaining", prompt)
        self.assertNotIn("already answered", prompt)

    def test_commander_prompt_includes_platform_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            prompt = ctf_prompt.build_system_prompt(
                {"challenge": {"name": "C1", "category": "web"}}, {}, {},
                work_dir=temporary, deps=_deps(worker=False))
        self.assertIn("fleet_status", prompt)
        # submit_flag is not advertised; the Router owns platform submission.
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
