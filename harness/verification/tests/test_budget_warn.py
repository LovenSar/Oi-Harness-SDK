"""D6：成本预算分级预警（软阈值），只读计算、档位跃迁才发、记账语义不变。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent_runtime.budget import RequestAttemptBudget, budget_warn_level
from agent_runtime.engine.run_loop import _emit_budget_warn


class WarnLevelTests(unittest.TestCase):
    def test_five_tiers(self):
        self.assertEqual(budget_warn_level(40), "none")
        self.assertEqual(budget_warn_level(60), "info")
        self.assertEqual(budget_warn_level(85), "warn")
        self.assertEqual(budget_warn_level(96), "limit")
        self.assertEqual(budget_warn_level(100), "hard_stop")

    def test_thresholds_configurable(self):
        self.assertEqual(budget_warn_level(60, (70, 80, 95)), "none")
        self.assertEqual(budget_warn_level(75, (70, 80, 95)), "info")


class UsageRatioTests(unittest.TestCase):
    def test_token_dimension(self):
        b = RequestAttemptBudget(None, 1000, initial_tokens_used=850)
        self.assertAlmostEqual(b.usage_ratio, 0.85)

    def test_attempt_dimension(self):
        b = RequestAttemptBudget(10, None, initial_attempts=9)
        self.assertAlmostEqual(b.usage_ratio, 0.9)


class EmissionTests(unittest.TestCase):
    def _runtime(self, budget):
        events = []
        return SimpleNamespace(request_budget=budget,
                               _emit=lambda kind, **kw: events.append((kind, kw))), events

    def test_tier_jump_emits_once_and_suppresses_same_tier(self):
        b = RequestAttemptBudget(None, 1000, initial_tokens_used=850)
        rt, events = self._runtime(b)
        _emit_budget_warn(rt)
        _emit_budget_warn(rt)  # 同档不重复
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "budget_warn")
        self.assertEqual(events[0][1]["level"], "warn")
        self.assertEqual(events[0][1]["hint"], "suggest_compact")

    def test_below_threshold_no_event(self):
        b = RequestAttemptBudget(None, 1000, initial_tokens_used=100)
        rt, events = self._runtime(b)
        _emit_budget_warn(rt)
        self.assertEqual(events, [])

    def test_accounting_unchanged_by_warn(self):
        b = RequestAttemptBudget(5, 1000)
        b.begin_request()
        self.assertTrue(b.reserve_attempt(100))
        before_used, before_res = b.tokens_used, b.tokens_reserved
        rt, _ = self._runtime(b)
        _emit_budget_warn(rt)
        self.assertEqual((b.tokens_used, b.tokens_reserved), (before_used, before_res))
        self.assertEqual(b.exhausted_reason, "")

    def test_runtime_thresholds_and_oi_env_override(self):
        b = RequestAttemptBudget(None, 1000, initial_tokens_used=600)
        rt, events = self._runtime(b)
        rt._budget_warn_thresholds = (60, 80, 95)
        _emit_budget_warn(rt)
        self.assertEqual(events[-1][1]["level"], "info")

        rt2, events2 = self._runtime(b)
        with patch.dict(os.environ, {"OI_BUDGET_WARN_THRESHOLDS": "55,80,95"}):
            _emit_budget_warn(rt2)
        self.assertEqual(events2[-1][1]["level"], "info")

        rt3, events3 = self._runtime(b)
        with patch.dict(os.environ, {"CHAMPION_BUDGET_WARN_THRESHOLDS": "10,20,30"}):
            os.environ.pop("OI_BUDGET_WARN_THRESHOLDS", None)
            _emit_budget_warn(rt3)
        self.assertEqual(events3[-1][1]["level"], "info")  # default 50,80,95 used, not CHAMPION_


if __name__ == "__main__":
    unittest.main()