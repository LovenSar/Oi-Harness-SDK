"""Scratchpad persistence, path checks, and session isolation."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.orchestration.scratchpad import MAX_CHARS, Scratchpad


class ScratchpadTests(unittest.TestCase):
    def test_two_handles_share_appended_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            left = Scratchpad(temporary, "session-a")
            right = Scratchpad(temporary, "session-a")
            self.assertEqual(left.read("notes"), "")
            self.assertEqual(left.list(), [])
            left.append("notes", "alpha")
            right.append("notes", "beta")
            self.assertEqual(right.read("notes"), "alphabeta")
            self.assertEqual(left.list(), ["notes"])

    def test_rejects_traversal_and_caps_length(self):
        with tempfile.TemporaryDirectory() as temporary:
            pad = Scratchpad(temporary, "session-a")
            for name in ("../etc", "/etc/passwd", "a/b", "a\\b"):
                with self.assertRaises(ValueError):
                    pad.append(name, "nope")
            pad.append("blob", "x" * (MAX_CHARS + 50))
            self.assertLessEqual(len(pad.read("blob")), MAX_CHARS)

    def test_sessions_do_not_share_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            one = Scratchpad(temporary, "s1")
            two = Scratchpad(temporary, "s2")
            one.append("notes", "only-one")
            self.assertEqual(two.read("notes"), "")
            self.assertEqual(two.list(), [])
            self.assertNotEqual(one.root, two.root)

    def test_paths_use_pathlib(self):
        source = Path("oi_core/orchestration/scratchpad.py").read_text(encoding="utf-8")
        self.assertIn("atomic_json", source)
        self.assertIn("spill_output", source)
        self.assertNotIn("os.sep", source)
        self.assertNotIn("ctypes", source)
        blackboard = Path("agent_runtime/domains/ctf_blackboard.py").read_text(encoding="utf-8")
        self.assertIn("def render_briefing", blackboard)


if __name__ == "__main__":
    unittest.main()
