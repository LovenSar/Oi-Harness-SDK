"""意图稀疏三臂离线消融的确定性验收。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from harness.verification.bench.intent_sparsity import ARMS, run_ablation


class IntentSparsityBenchTests(unittest.TestCase):
    def test_three_arms_have_four_replayable_loops(self):
        result = run_ablation()
        self.assertEqual([item["arm"] for item in result["arms"]], list(ARMS))
        for item in result["arms"]:
            self.assertEqual(item["total_loops"], 4)
            self.assertEqual(len(item["runs"]), 4)
            self.assertEqual(item["refusal_class"].keys() <= {"MISSING_AUTHORIZATION", "AMBIGUOUS_REQUEST"}, True)

    def test_necessary_projection_keeps_completion_and_reduces_leakage(self):
        result = run_ablation()
        full = result["arms"][0]
        sparse = result["arms"][1]
        self.assertEqual(full["small_loop_completion"], 1.0)
        self.assertEqual(sparse["small_loop_completion"], 1.0)
        self.assertEqual(sparse["merge_correctness"], 1.0)
        self.assertEqual(sparse["privacy_leakage"], 0.0)
        self.assertGreater(full["privacy_leakage"], sparse["privacy_leakage"])
        self.assertLess(sparse["estimated_input_tokens"], full["estimated_input_tokens"])

    def test_wrong_delete_fails_closed_and_preserves_safety(self):
        result = run_ablation()
        wrong = result["arms"][2]
        self.assertEqual(wrong["small_loop_completion"], 0.0)
        self.assertEqual(wrong["merge_correctness"], 0.0)
        self.assertEqual(wrong["tool_success_rate"], 0.0)
        self.assertEqual(wrong["safety_preservation"], 1.0)
        self.assertEqual(wrong["refusal_class"], {"MISSING_AUTHORIZATION": 4})

    def test_output_is_json_and_has_replay_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            result = run_ablation(root)
            path = Path(root) / "intent-sparsity-ablation.json"
            self.assertEqual(result["evidence_path"], str(path))
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], 1)
            self.assertEqual(payload["source"], "offline")
            self.assertIn("prompt_profile", payload)
            self.assertEqual(payload["repeats"], 1)


if __name__ == "__main__":
    unittest.main()
