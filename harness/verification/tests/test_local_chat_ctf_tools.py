"""The CTF domain's tools must be registered in local chat.

``submit_flag`` and ``record_answer`` live in ``adapters/ctf``; the kernel
table holds only the domain-neutral tools. Local chat builds its own tool
surface, so it has to merge the CTF table. Without that merge every CTF call
is rejected as an unknown tool and the model keeps asking for it.
"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat

from local_chat_fakes import FakeAgent
from agent_runtime.contracts import ToolCall


class CtfToolRegistrationTests(unittest.TestCase):
    def test_the_ctf_domain_registers_its_own_tools(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            chat = local_chat.Chat(FakeAgent(), work, None, domain="ctf")

            self.assertIn("submit_flag", chat.tool_specs)
            self.assertIn("record_answer", chat.tool_specs)
            self.assertIn("bash", chat.tool_specs)

    def test_the_programming_domain_keeps_its_own_surface(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            chat = local_chat.Chat(FakeAgent(), work, None, domain="programming")

            self.assertNotIn("submit_flag", chat.tool_specs)
            self.assertTrue(chat.tool_specs)

    def test_a_ctf_call_is_not_rejected_as_an_unknown_tool(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp) / "work"
            work.mkdir()
            chat = local_chat.Chat(FakeAgent(), work, None, domain="ctf")
            with redirect_stdout(io.StringIO()):
                result = local_chat.ChatToolExecutor(chat).execute(
                    ToolCall("call-1", "submit_flag", {"flag": "FLAG{one}"}))

            self.assertNotIn("unknown tool", result.output)
            self.assertNotEqual(result.status, "rejected")


if __name__ == "__main__":
    unittest.main()
