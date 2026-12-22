"""C9/C11/C12：再注入预算封顶、摘要结构口径与完整历史可回溯。"""
from __future__ import annotations

import unittest
from pathlib import Path
import tempfile

from hypothesis import given, settings, strategies as st

from oi_core.context.llm_compact import LlmAutoCompactor
from oi_core.reinjection import (
    ReinjectionBudget,
    SUMMARY_SECTIONS,
    apply_reinjection_budget,
    normalize_summary_sections,
    render_reinjection_block,
    summary_structure_report,
)
from oi_core.storage import SQLiteRuntimeStore


class ReinjectionTests(unittest.TestCase):
    def test_per_category_and_total_caps_are_enforced(self) -> None:
        budget = ReinjectionBudget(
            {"files": 80, "skills": 60, "plan": 50, "notes": 90, "world": 70},
            total_chars=200)
        sections = {name: name[0].upper() + "x" * 300
                    for name in ("files", "skills", "plan", "notes", "world")}
        capped = apply_reinjection_budget(sections, budget)
        self.assertEqual(set(capped), set(sections))
        for name, value in capped.items():
            self.assertLessEqual(len(value), budget.cap_for(name))
        self.assertLessEqual(sum(len(value) for value in capped.values()), 200)
        rendered = render_reinjection_block(sections, budget)
        self.assertLessEqual(len(rendered), 200 + 5 * 40)
        self.assertIn("[FILES]", rendered)

    def test_default_budget_truncates_oversized_notes_and_world(self) -> None:
        from oi_core.reinjection import ReinjectionBudget as RB
        capped = apply_reinjection_budget(
            {"notes": "n" * 5000, "world": "w" * 5000}, RB.default())
        self.assertIn("truncated", capped["notes"])
        self.assertIn("truncated", capped["world"])

    @given(text=st.text(min_size=0, max_size=3000),
           total=st.integers(min_value=50, max_value=900))
    @settings(max_examples=60, deadline=None)
    def test_total_budget_never_exceeded(self, text: str, total: int) -> None:
        budget = ReinjectionBudget({"files": 400, "notes": 400}, total_chars=total)
        capped = apply_reinjection_budget({"files": text, "notes": text}, budget)
        self.assertLessEqual(sum(len(value) for value in capped.values()), total)


class SummaryStructureTests(unittest.TestCase):
    def test_report_and_normalization_fill_missing_sections(self) -> None:
        body = "## Current Task\nfix bug\n## Confirmed\n- a\n"
        report = summary_structure_report(body)
        self.assertFalse(report.complete)
        self.assertEqual(report.missing,
                         ("Ruled Out", "Next Steps", "Key Evidence"))
        normalized = normalize_summary_sections(body)
        self.assertTrue(summary_structure_report(normalized).complete)
        self.assertIn("fix bug", normalized)
        for section in SUMMARY_SECTIONS:
            self.assertIn(f"## {section}", normalized)

    def test_complete_summary_is_unchanged(self) -> None:
        body = "\n".join(f"## {name}\nvalue" for name in SUMMARY_SECTIONS)
        self.assertEqual(normalize_summary_sections(body), body)
        self.assertTrue(summary_structure_report(body).complete)

    def test_compactor_prompt_requests_structured_sections(self) -> None:
        compactor = LlmAutoCompactor(lambda _prompt: "unused")
        prompt = compactor._prompt([{"role": "user", "content": "hello"}])
        header = prompt[0]["content"]
        for section in SUMMARY_SECTIONS:
            self.assertIn(f"## {section}", header)


class HistoryIntegrityTests(unittest.TestCase):
    def test_original_messages_remain_readable_after_summary_fold(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteRuntimeStore(Path(temp) / "runtime.sqlite3")
            try:
                store.create_session("s1", {}, [{"role": "system", "content": "rules"}])
                store.append_messages("s1", [
                    {"role": "user", "content": "secret original question"},
                    {"role": "assistant", "content": "original answer"},
                ])
                all_rows = store.load_messages("s1")
                maximum = store.message_max_ordinal("s1")
                summary = {"role": "assistant",
                           "content": "[COMPACTED CONTEXT]\n## Current Task\nfolded",
                           "_summary_scope": {"start": 0, "end": maximum - 1}}
                store.append_messages("s1", [summary], source="summary")
                store.append_messages("s1", [
                    {"role": "user", "content": "after summary"}])
                full = store.load_messages("s1")
                self.assertTrue(any("secret original question" in str(m.get("content"))
                                    for m in full))
                self.assertTrue(any("original answer" in str(m.get("content"))
                                    for m in full))
                resume = store.load_messages_for_resume("s1")
                contents = [str(m.get("content")) for m in resume]
                self.assertTrue(any("COMPACTED CONTEXT" in item for item in contents))
                self.assertIn("after summary", contents)
                self.assertNotIn("secret original question", contents)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()