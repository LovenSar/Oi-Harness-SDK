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
