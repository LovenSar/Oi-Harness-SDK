from __future__ import annotations

import tempfile
from pathlib import Path

from agent_runtime.note_memory import (
    ORIGINAL_MARK, SUPPLEMENT_MARK, append_tool_line, ensure_original_prompt,
    ledger_weights, line_weight, read_note_summary,
)


def test_original_prompt_is_saved_once_and_supplements_append():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        path = ensure_original_prompt(root, "first prompt", task_id="c-01")
        text = path.read_text(encoding="utf-8")
        assert ORIGINAL_MARK in text
        assert "first prompt" in text

        ensure_original_prompt(root, "first prompt", task_id="c-01")
        assert path.read_text(encoding="utf-8").count(ORIGINAL_MARK) == 1

        ensure_original_prompt(root, "later supplement", task_id="c-01")
        text = path.read_text(encoding="utf-8")
        assert SUPPLEMENT_MARK in text
        assert "first prompt" in text
        assert "later supplement" in text


def test_notes_summary_and_weights_come_from_the_external_files():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "notes.md").write_text(
            "# Notes\n## Confirmed\n- admin path http://10.0.0.5/admin\n"
            "## Ruled out\n- generic path\n## Next\n- try token rotation\n",
            encoding="utf-8")
        append_tool_line(
            root, tool="bash", command="curl http://10.0.0.5/admin",
            output="200 OK FLAG{deadbeef}", status="completed")

        summary = read_note_summary(root)
        assert "http://10.0.0.5/admin" in summary
        assert "try token rotation" in summary
        weights = ledger_weights(root)
        assert weights.get("http://10.0.0.5/admin", 0) >= 8
        assert line_weight("http://10.0.0.5/admin", weights) >= 8


import unittest
from datetime import date

from agent_runtime.note_memory import (
    classify_note, is_derivable, load_memory_index, normalize_note_dates,
    rebuild_memory_index,
)


class NoteTaxonomyTests(unittest.TestCase):
    def test_classify_and_derivable(self):
        self.assertTrue(is_derivable("./src/a.py ./src/b.py"))
        self.assertTrue(is_derivable("12:00:00 | bash | completed | cmd=ls"))
        self.assertFalse(is_derivable(
            "Ruled out SQLi because the parameter is not concatenated"))
        self.assertFalse(is_derivable(
            "reference: CVE-2024-1234 explains the parser bug"))
        self.assertEqual(classify_note("[user] keep this"), "user")
        self.assertEqual(classify_note("feedback: rule"), "feedback")
        self.assertEqual(classify_note("[project] note"), "project")
        self.assertEqual(classify_note("reference: doc"), "reference")
        self.assertIsNone(classify_note("no type tag"))

    def test_summary_drops_derivable_lines_and_keeps_sections(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "notes.md").write_text(
                "# Notes\n## Confirmed\n- admin path http://10.0.0.5/admin\n"
                "## Ruled out\n- generic path\n## Next\n- try token rotation\n"
                "./only/a.py ./only/b.py\n"
                "12:00:00 | bash | completed | cmd=ls\n",
                encoding="utf-8")
            summary = read_note_summary(root, today=date(2026, 11, 25))
        self.assertIn("http://10.0.0.5/admin", summary)
        self.assertIn("generic path", summary)
        self.assertIn("try token rotation", summary)
        self.assertNotIn("./only/a.py", summary)
        self.assertNotIn("cmd=ls", summary)

    def test_relative_dates_use_the_injected_clock(self):
        today = date(2026, 11, 25)
        self.assertEqual(
            normalize_note_dates("checked 3 days ago", today=today),
            "checked 2026-11-22")
        self.assertEqual(
            normalize_note_dates("yesterday and today", today=today),
            "2026-11-24 and 2026-11-25")

    def test_no_model_call_and_prompt_format_stays(self):
        source = Path("oi_core/note_memory.py").read_text(encoding="utf-8")
        self.assertNotIn("openai", source.lower())
        self.assertNotIn("llm", source.lower())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = ensure_original_prompt(root, "first prompt", task_id="c-01")
            text = path.read_text(encoding="utf-8")
            self.assertIn(ORIGINAL_MARK, text)
            self.assertIn("first prompt", text)
            summary = read_note_summary(root)
            self.assertIn(ORIGINAL_MARK[:12], summary)


class MemoryIndexTests(unittest.TestCase):
    def test_index_caps_lines_and_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "notes"
            directory.mkdir()
            for index in range(201):
                (directory / f"n{index:03d}.md").write_text(
                    "# Title\n" + ("h" * 180) + "\n", encoding="utf-8")
            path = rebuild_memory_index(root)
            text = path.read_text(encoding="utf-8")
        self.assertIn("truncated: line limit", text)
        self.assertIn("truncated: byte limit", text)
        self.assertLessEqual(len(text.encode("utf-8")), 25 * 1024)
        entries = [line for line in text.splitlines() if line.startswith("- [")]
        self.assertLessEqual(len(entries), 200)
        self.assertEqual(path.parent.name, "notes")

    def test_hook_cap_and_broken_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "notes"
            directory.mkdir()
            (directory / "keep.md").write_text("x" * 300 + "\n", encoding="utf-8")
            path = rebuild_memory_index(root)
            hook = path.read_text(encoding="utf-8").split(" -- ", 1)[1].strip()
            self.assertLessEqual(len(hook), 150)
            (directory / "MEMORY.md").write_text(
                "- [gone](missing.md) -- nope\n- [keep](keep.md) -- keep\n",
                encoding="utf-8")
            hooks = load_memory_index(root)
        self.assertEqual(list(hooks), ["keep.md"])

    def test_corrupt_index_falls_back_to_direct_notes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "notes.md").write_text(
                "# Notes\n## Confirmed\n- admin path http://10.0.0.5/admin\n"
                "## Ruled out\n- generic path\n## Next\n- try token rotation\n",
                encoding="utf-8")
            plain = read_note_summary(root, today=date(2026, 11, 25))
            directory = root / "notes"
            directory.mkdir()
            (directory / "MEMORY.md").write_text("this is not an index\n", encoding="utf-8")
            corrupt = read_note_summary(root, today=date(2026, 11, 25))
        self.assertEqual(corrupt, plain)
        source = Path("oi_core/note_memory.py").read_text(encoding="utf-8")
        self.assertNotIn("urllib", source)
        self.assertNotIn("http.client", source)
