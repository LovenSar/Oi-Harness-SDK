from __future__ import annotations

import unittest

from agent_runtime.context import (
    DEFAULT_AUTO_COMPACT_RATIO,
    CompactionError,
    maybe_auto_compact_messages,
)


class AutoCompactTests(unittest.TestCase):
    def _messages(self, count):
        return [{"role": "user", "content": f"message-{index} " + "x" * 20}
                for index in range(count)]

    def test_below_threshold_keeps_messages(self):
        messages = self._messages(3)
        result, compacted, provenance = maybe_auto_compact_messages(
            messages, estimate_input_tokens=lambda _m: 50,
            context_window_tokens=100, compact_ratio=0.8)
        self.assertFalse(compacted)
        self.assertIsNone(provenance)
        self.assertEqual(result, messages)

    def test_reaching_threshold_triggers_compaction(self):
        messages = self._messages(25)

        def estimator(candidate):
            return 90 if len(candidate) > 15 else 30

        result, compacted, provenance = maybe_auto_compact_messages(
            messages, estimate_input_tokens=estimator,
            context_window_tokens=100, compact_ratio=0.8)
        self.assertTrue(compacted)
        self.assertIsNotNone(provenance)
        self.assertEqual(provenance["auto_compact_ratio"], 0.8)
        self.assertEqual(provenance["trigger_threshold_tokens"], 80)
        self.assertEqual(provenance["trigger_estimated_tokens"], 90)
        self.assertIn("summary_sha256", provenance)
        self.assertLess(len(result), len(messages))

    def test_default_ratio_is_0_8(self):
        self.assertEqual(DEFAULT_AUTO_COMPACT_RATIO, 0.8)

    def test_invalid_ratio_raises(self):
        with self.assertRaises(ValueError):
            maybe_auto_compact_messages(
                [], estimate_input_tokens=lambda _m: 0,
                context_window_tokens=100, compact_ratio=1.2)

    def test_invalid_window_raises(self):
        with self.assertRaises(ValueError):
            maybe_auto_compact_messages(
                [], estimate_input_tokens=lambda _m: 0,
                context_window_tokens=0)

    def test_non_callable_estimator_raises(self):
        with self.assertRaises(TypeError):
            maybe_auto_compact_messages(
                [], estimate_input_tokens=None,
                context_window_tokens=100)

    def test_unfoldable_view_does_not_emit_hollow_compaction(self):
        # Two messages already over the threshold, but the deterministic pass
        # protects the first user request and cannot fold a single later item.
        messages = self._messages(2)
        result, compacted, provenance = maybe_auto_compact_messages(
            messages, estimate_input_tokens=lambda _m: 90,
            context_window_tokens=100, compact_ratio=0.8)
        self.assertFalse(compacted)
        self.assertIsNone(provenance)


    def test_provenance_records_folded_position_and_source(self):
        messages = self._messages(25)

        def estimator(candidate):
            return 90 if len(candidate) > 15 else 30

        result, compacted, provenance = maybe_auto_compact_messages(
            messages, estimate_input_tokens=estimator,
            context_window_tokens=100, compact_ratio=0.8)
        self.assertTrue(compacted)
        self.assertIn("folded_ordinal_start", provenance)
        self.assertIn("folded_ordinal_end", provenance)
        self.assertEqual(provenance["compaction_source"], "auto_compact")
        self.assertLessEqual(
            provenance["folded_ordinal_start"], provenance["folded_ordinal_end"])

    def test_compaction_failure_raises_typed_error(self):
        def broken_estimator(_candidate):
            raise RuntimeError("estimator exploded")

        with self.assertRaises(CompactionError):
            maybe_auto_compact_messages(
                self._messages(25), estimate_input_tokens=broken_estimator,
                context_window_tokens=100, compact_ratio=0.8)


if __name__ == "__main__":
    unittest.main()
