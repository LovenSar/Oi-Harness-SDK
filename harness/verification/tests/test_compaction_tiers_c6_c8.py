"""C6/C7/C8：窗口分级、四级压缩触发矩阵与断路器证据。"""
from __future__ import annotations

import unittest

from hypothesis import given, settings, strategies as st

from oi_core.compaction_levels import (
    CompactionFacts,
    CompactionLevel,
    choose_compaction_level,
    manual_compact,
)
from oi_core.context._core import (
    CONTEXT_WINDOW_BLOCKING_RATIO,
    CONTEXT_WINDOW_WARNING_RATIO,
    context_window_grade,
)
from oi_core.model_limits import resolve_context_window


class WindowGradeTests(unittest.TestCase):
    def test_default_ratios_are_warning_085_and_blocking_095(self) -> None:
        self.assertEqual(CONTEXT_WINDOW_WARNING_RATIO, 0.85)
        self.assertEqual(CONTEXT_WINDOW_BLOCKING_RATIO, 0.95)
        self.assertEqual(context_window_grade(849, 1000), "ok")
        self.assertEqual(context_window_grade(850, 1000), "warning")
        self.assertEqual(context_window_grade(949, 1000), "warning")
        self.assertEqual(context_window_grade(950, 1000), "blocking")
        self.assertEqual(context_window_grade(1000, 1000), "blocking")

    def test_ratios_are_configurable_per_model_call(self) -> None:
        self.assertEqual(context_window_grade(500, 1000, warning_ratio=0.5,
                                              blocking_ratio=0.7), "warning")
        self.assertEqual(context_window_grade(700, 1000, warning_ratio=0.5,
                                              blocking_ratio=0.7), "blocking")
        with self.assertRaises(ValueError):
            context_window_grade(1, 1000, warning_ratio=0.9, blocking_ratio=0.8)

    def test_explicit_context_window_override(self) -> None:
        self.assertEqual(resolve_context_window(explicit=128000, detect=False),
                         128000)
        self.assertIsNone(resolve_context_window(default=None, detect=False,
                                                 env_names=("NO_SUCH_ENV_XYZ",)))


class CompactionLevelTests(unittest.TestCase):
    def _facts(self, **overrides):
        base = dict(estimated_tokens=500, context_window_tokens=1000,
                    auto_ratio=0.8, warning_ratio=0.85, blocking_ratio=0.95,
                    micro_savings_tokens=0, micro_min_saved_tokens=256)
        base.update(overrides)
        return CompactionFacts(**base)

    def test_precedence_manual_overflow_micro_auto_none(self) -> None:
        self.assertEqual(
            choose_compaction_level(self._facts(manual_requested=True,
                                                estimated_tokens=999)),
            CompactionLevel.MANUAL)
        self.assertEqual(
            choose_compaction_level(self._facts(estimated_tokens=951)),
            CompactionLevel.OVERFLOW)
        self.assertEqual(
            choose_compaction_level(self._facts(request_fits=False)),
            CompactionLevel.OVERFLOW)
        self.assertEqual(
            choose_compaction_level(self._facts(estimated_tokens=880,
                                                micro_savings_tokens=300)),
            CompactionLevel.MICRO)
        self.assertEqual(
            choose_compaction_level(self._facts(estimated_tokens=810)),
            CompactionLevel.AUTO)
        self.assertEqual(
            choose_compaction_level(self._facts(estimated_tokens=500)),
            CompactionLevel.NONE)

    def test_auto_guards_breaker_and_rapid_refill(self) -> None:
        for overrides in ({"auto_circuit_open": True}, {"rapid_refill": True}):
            self.assertEqual(
                choose_compaction_level(self._facts(estimated_tokens=900,
                                                    **overrides)),
                CompactionLevel.NONE)
        # overflow is never blocked by the auto breaker
        self.assertEqual(
            choose_compaction_level(self._facts(estimated_tokens=990,
                                                auto_circuit_open=True)),
            CompactionLevel.OVERFLOW)

    @given(
        tokens=st.integers(min_value=0, max_value=5000),
        window=st.integers(min_value=1, max_value=5000),
        manual=st.booleans(),
        savings=st.integers(min_value=0, max_value=2000),
        circuit=st.booleans(),
        fits=st.booleans(),
    )
    @settings(max_examples=100, deadline=None)
    def test_overflow_or_manual_always_wins(self, tokens: int, window: int,
                                            manual: bool, savings: int,
                                            circuit: bool, fits: bool) -> None:
        ratio = tokens / window
        facts = CompactionFacts(
            estimated_tokens=tokens, context_window_tokens=window,
            manual_requested=manual, micro_savings_tokens=savings,
            auto_circuit_open=circuit, request_fits=fits)
        level = choose_compaction_level(facts)
        if manual:
            self.assertEqual(level, CompactionLevel.MANUAL)
        elif (not fits) or ratio >= facts.blocking_ratio:
            self.assertEqual(level, CompactionLevel.OVERFLOW)
        elif circuit and ratio >= facts.auto_ratio and savings < 256:
            self.assertNotEqual(level, CompactionLevel.AUTO)

    def test_manual_compact_uses_single_path_and_honours_cancel(self) -> None:
        messages = [{"role": "user", "content": "q" + str(i)} for i in range(30)]
        compacted, summary, level = manual_compact(
            messages, keep_recent=2, summary_chars=200)
        self.assertEqual(level, CompactionLevel.MANUAL)
        self.assertTrue(summary.startswith("[COMPACTED CONTEXT]"))
        self.assertLess(len(compacted), len(messages))
        with self.assertRaises(RuntimeError):
            manual_compact(messages, should_cancel=lambda: True)


if __name__ == "__main__":
    unittest.main()