"""Provider cache-token usage is accumulated without estimating missing values."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

from agent_runtime.observability.probes import safe_metrics

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("usage_cache_agent", ROOT / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class CacheUsageTests(unittest.TestCase):
    def tearDown(self):
        agent.end_model_usage()
        agent._reset_usage_totals()

    def test_deepseek_style_cache_fields_accumulate_across_attempts(self):
        agent.begin_model_usage()
        for usage in (
            {"prompt_tokens": 100, "completion_tokens": 5,
             "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20},
            {"prompt_tokens": 50, "completion_tokens": 2,
             "prompt_cache_hit_tokens": 30, "prompt_cache_miss_tokens": 20},
        ):
            agent._begin_usage_attempt()
            agent._record_usage({"usage": usage})
            agent._finish_usage_attempt()

        snapshot = agent.model_usage_snapshot()
        summary = agent._usage_summary()

        self.assertEqual(snapshot["cache_read_tokens"], 110)
        self.assertAlmostEqual(snapshot["cache_hit_rate"], round(110 / 150, 4))
        self.assertEqual(summary["cache_read_tokens"], 110)
        self.assertAlmostEqual(summary["cache_hit_rate"], round(110 / 150, 4))
        self.assertTrue(snapshot["usage_complete"])

    def test_nested_and_alias_cache_fields_are_read(self):
        agent.begin_model_usage()
        agent._begin_usage_attempt()
        agent._record_usage({"usage": {
            "prompt_tokens": 40, "completion_tokens": 1,
            "prompt_tokens_details": {"cached_tokens": 30},
        }})
        agent._finish_usage_attempt()
        nested = agent.model_usage_snapshot()
        self.assertEqual(nested["cache_read_tokens"], 30)
        self.assertAlmostEqual(nested["cache_hit_rate"], 0.75)

        agent.end_model_usage()
        agent._reset_usage_totals()
        agent.begin_model_usage()
        agent._begin_usage_attempt()
        agent._record_usage({"usage": {
            "input_tokens": 20, "output_tokens": 2,
            "cache_read_input_tokens": 10,
        }})
        agent._finish_usage_attempt()
        alias = agent.model_usage_snapshot()
        self.assertEqual(alias["cache_read_tokens"], 10)
        self.assertAlmostEqual(alias["cache_hit_rate"], 0.5)

    def test_missing_cache_fields_stay_none(self):
        agent.begin_model_usage()
        agent._begin_usage_attempt()
        agent._record_usage({"usage": {"prompt_tokens": 9, "completion_tokens": 2}})
        agent._finish_usage_attempt()

        snapshot = agent.model_usage_snapshot()
        summary = agent._usage_summary()

        self.assertIsNone(snapshot["cache_read_tokens"])
        self.assertIsNone(snapshot["cache_hit_rate"])
        self.assertIsNone(summary["cache_read_tokens"])
        self.assertIsNone(summary["cache_hit_rate"])
        self.assertTrue(snapshot["usage_complete"])

    def test_partial_cache_reporting_returns_none_instead_of_a_partial_sum(self):
        agent.begin_model_usage()
        agent._begin_usage_attempt()
        agent._record_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 1,
                                       "prompt_cache_hit_tokens": 4}})
        agent._finish_usage_attempt()
        agent._begin_usage_attempt()
        agent._record_usage({"usage": {"prompt_tokens": 10, "completion_tokens": 1}})
        agent._finish_usage_attempt()

        snapshot = agent.model_usage_snapshot()
        summary = agent._usage_summary()

        self.assertIsNone(snapshot["cache_read_tokens"])
        self.assertIsNone(snapshot["cache_hit_rate"])
        self.assertIsNone(summary["cache_read_tokens"])
        self.assertIsNone(summary["cache_hit_rate"])

    def test_safe_metrics_keeps_cache_fields_under_the_key_cap(self):
        metrics = {f"padding_{index}": index for index in range(45)}
        metrics.update({"cache_read_tokens": 110, "cache_hit_rate": 0.7333,
                        "prompt_cache_hit_tokens": 110,
                        "prompt_tokens_details": {"cached_tokens": 110}})

        sanitized = safe_metrics(metrics)

        self.assertEqual(sanitized["cache_read_tokens"], 110)
        self.assertEqual(sanitized["cache_hit_rate"], 0.7333)
        self.assertEqual(sanitized["prompt_cache_hit_tokens"], 110)
        self.assertEqual(sanitized["prompt_tokens_details"], {"cached_tokens": 110})
        self.assertEqual(len(sanitized), 40)


if __name__ == "__main__":
    unittest.main()
