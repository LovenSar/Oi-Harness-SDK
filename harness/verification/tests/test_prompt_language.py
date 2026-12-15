"""The user-facing prompts pin the agreed reply language to Simplified Chinese."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

import local_chat

_spec = importlib.util.spec_from_file_location(
    "prompt_language_agent", Path(__file__).resolve().parents[3] / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
workspace_agent = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workspace_agent)


class PromptLanguageTests(unittest.TestCase):
    def test_free_chat_prompt_requires_simplified_chinese(self):
        self.assertIn("Simplified Chinese", local_chat.free_prompt(Path(".")))

    def test_ctf_system_prompt_requires_simplified_chinese(self):
        prompt = workspace_agent.build_system_prompt({"challenge": {}}, {}, {})
        self.assertIn("Simplified Chinese", prompt)


if __name__ == "__main__":
    unittest.main()
