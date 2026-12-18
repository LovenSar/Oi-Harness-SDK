"""Model-written compaction summaries with deterministic fallback."""
from __future__ import annotations

import unittest

from oi_core.context import CompactionError, LlmAutoCompactor, SUMMARY_PREFIX


def _messages(count: int = 30) -> list[dict]:
    rows = [{"role": "system", "content": "system prompt"}]
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append({"role": role,
                     "content": f"message {index} " + "x" * 200})
    return rows


def _summaries(messages) -> list[str]:
    return [str(item.get("content") or "") for item in messages
            if str(item.get("content") or "").startswith(SUMMARY_PREFIX)]


class LlmAutoCompactorTests(unittest.TestCase):
    def test_the_model_writes_the_summary(self):
        prompts = []

        def complete(prompt):
            prompts.append(prompt)
            return "LLM SUMMARY: the flag is in notes.md"

        compactor = LlmAutoCompactor(complete)
        compacted, did, provenance = compactor(
            _messages(),
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )
        self.assertTrue(did)
        self.assertTrue(prompts)
        self.assertIn("system prompt", str(prompts[0][1]["content"]))
        summaries = _summaries(compacted)
        self.assertEqual(len(summaries), 1)
        self.assertIn("LLM SUMMARY", summaries[0])
        self.assertEqual(provenance["summary_source"], "llm")

    def test_a_small_context_is_left_alone(self):
        calls = []

        def complete(prompt):
            calls.append(prompt)
            return "should not be used"

        compactor = LlmAutoCompactor(complete)
        messages = _messages(4)
        compacted, did, provenance = compactor(
            messages,
            estimate_input_tokens=lambda _rows: 10,
            context_window_tokens=1_000,
            compact_ratio=0.8,
            summary_chars=400,
        )
        self.assertFalse(did)
        self.assertIsNone(provenance)
        self.assertEqual(compacted, messages)
        self.assertEqual(calls, [])

    def test_a_model_failure_falls_back_to_the_deterministic_summary(self):
        def complete(_prompt):
            raise RuntimeError("provider down")

        compactor = LlmAutoCompactor(complete)
        compacted, did, provenance = compactor(
            _messages(),
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )
        self.assertTrue(did)
        summaries = _summaries(compacted)
        self.assertEqual(len(summaries), 1)
        self.assertNotIn("LLM SUMMARY", summaries[0])
        self.assertNotEqual((provenance or {}).get("summary_source"), "llm")

    def test_retained_values_and_reminder_survive_model_summary(self):
        class Retained:
            def extract(self, messages):
                return ["FLAG{keep-me}"] if any(
                    "FLAG{keep-me}" in str(message.get("content") or "")
                    for message in messages) else []

            @staticmethod
            def render(values):
                return "Retained values: " + ", ".join(values)

            @staticmethod
            def reminder():
                return "Record discovered values in notes.md."

        messages = _messages()
        messages[5]["content"] += " FLAG{keep-me}"
        compactor = LlmAutoCompactor(lambda _prompt: "LLM summary omitted exact values")
        compacted, did, _ = compactor(
            messages,
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
            retained=Retained(),
        )
        self.assertTrue(did)
        summary = _summaries(compacted)[0]
        self.assertIn("FLAG{keep-me}", summary)
        self.assertIn("Record discovered values in notes.md.", summary)

    def test_prompt_preserves_summary_tail_and_latest_progress(self):
        compactor = LlmAutoCompactor(
            lambda _prompt: "unused", max_prompt_chars=1_200,
            message_chars=500, max_summary_chars=400)
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": SUMMARY_PREFIX + "\n" +
             "S" * 900 + "\nRETAINED-TAIL"},
        ]
        messages.extend({"role": "assistant", "content": f"old-{i}-" + "x" * 300}
                        for i in range(8))
        messages.append({"role": "user", "content": "LATEST-CRITICAL-FACT"})
        prompt = compactor._prompt(messages)
        combined = str(prompt[1]["content"])
        self.assertIn("RETAINED-TAIL", combined)
        self.assertIn("LATEST-CRITICAL-FACT", combined)
        self.assertLessEqual(len(prompt[0]["content"]) + len(combined), 1_200)

    def test_two_stage_output_drops_analysis_and_keeps_summary(self):
        prompts = []

        def complete(prompt):
            prompts.append(prompt)
            return ("<analysis>scratch reasoning that must not survive</analysis>\n"
                    "<summary>\n## Goal\nKeep the flag in notes.md\n</summary>")

        compactor = LlmAutoCompactor(complete)
        compacted, did, provenance = compactor(
            _messages(),
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )
        self.assertTrue(did)
        self.assertIn("<summary>", prompts[0][0]["content"])
        self.assertIn("<analysis>", prompts[0][0]["content"])
        summary = _summaries(compacted)[0]
        self.assertIn("Keep the flag in notes.md", summary)
        self.assertNotIn("scratch reasoning", summary)
        self.assertNotIn("<summary>", summary)
        self.assertEqual(provenance["summary_source"], "llm")

    def test_context_path_also_extracts_summary(self):
        def complete(_prompt):
            raise AssertionError("plain complete must not be used")

        def complete_with_context(prompt, _context):
            return "<analysis>notes</analysis><summary>CONTEXT SUMMARY</summary>"

        compactor = LlmAutoCompactor(complete, complete_with_context=complete_with_context)
        compacted, did, provenance = compactor(
            _messages(),
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )
        self.assertTrue(did)
        summary = _summaries(compacted)[0]
        self.assertIn("CONTEXT SUMMARY", summary)
        self.assertNotIn("notes", summary)
        self.assertEqual(provenance["summary_source"], "llm")

    def test_empty_tagged_summary_falls_back_to_deterministic(self):
        compactor = LlmAutoCompactor(
            lambda _prompt: "<analysis>only working notes</analysis><summary>   </summary>")
        compacted, did, provenance = compactor(
            _messages(),
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )
        self.assertTrue(did)
        summary = _summaries(compacted)[0]
        self.assertNotIn("only working notes", summary)
        self.assertNotEqual((provenance or {}).get("summary_source"), "llm")

    def test_analysis_mentioning_summary_tag_does_not_win(self):
        self.assertEqual(
            LlmAutoCompactor._extract_summary(
                "<analysis>I should write <summary>fake</summary> here</analysis>"
                "<summary>REAL</summary>"),
            "REAL")

    def test_plain_text_with_inline_analysis_literal_is_unchanged(self):
        text = "plain summary mentioning <analysis>literal</analysis> tags"
        self.assertEqual(LlmAutoCompactor._extract_summary(text), text)

    def test_analysis_only_output_falls_back(self):
        compactor = LlmAutoCompactor(lambda _prompt: "<analysis>working notes only</analysis>")
        compacted, did, provenance = compactor(
            _messages(),
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )
        self.assertTrue(did)
        self.assertNotIn("working notes only", _summaries(compacted)[0])
        self.assertNotEqual((provenance or {}).get("summary_source"), "llm")

    def test_first_nonempty_summary_block_is_used(self):
        self.assertEqual(
            LlmAutoCompactor._extract_summary(
                "<summary></summary><summary>SECOND</summary>"),
            "SECOND")

    def test_cancellation_during_compaction_raises(self):
        compactor = LlmAutoCompactor(lambda _prompt: "late summary")
        with self.assertRaises(CompactionError):
            compactor(
                _messages(),
                estimate_input_tokens=lambda _rows: 900,
                context_window_tokens=1_000,
                compact_ratio=0.5,
                summary_chars=400,
                keep_recent=4,
                should_cancel=lambda: True,
            )


if __name__ == "__main__":
    unittest.main()
