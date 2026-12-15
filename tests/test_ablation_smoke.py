"""消融实验冒烟测试：结构、配置数与指标非负。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from harness.verification.bench import ablation


class AblationSmokeTests(unittest.TestCase):
    def test_configs_cover_only_meaningful_combinations(self):
        configs = ablation.build_configs()
        self.assertEqual(len(configs), 7)
        names = [config.name for config in configs]
        self.assertEqual(names[0], "all-on")
        self.assertEqual(names[-1], "all-off")
        self.assertEqual(len(set(names)), len(names))
        on = configs[0].switches()
        off = configs[-1].switches()
        self.assertTrue(all(on.values()))
        self.assertFalse(any(off.values()))
        for config in configs[1:-1]:
            self.assertEqual(sum(not value for value in config.switches().values()), 1)

    def test_quick_run_writes_json_and_baseline_succeeds(self):
        with tempfile.TemporaryDirectory() as root:
            code = ablation.main(["--quick", "--out", root])
            self.assertEqual(code, 0)
            files = sorted(Path(root).glob("ablation-*.json"))
            self.assertEqual(len(files), 1)
            payload = json.loads(files[0].read_text(encoding="utf-8"))

        self.assertEqual(payload["schema"], 1)
        self.assertEqual(payload["repeats"], 1)
        self.assertGreaterEqual(len(payload["configs"]), 2)
        baseline = next(item for item in payload["configs"]
                        if item["name"] == "all-on")
        self.assertEqual(baseline["success_rate"], 1.0)
        all_off = next(item for item in payload["configs"]
                       if item["name"] == "all-off")
        self.assertEqual(all_off["success_rate"], 1.0)
        for entry in payload["configs"]:
            self.assertEqual(set(entry["switches"]), set(ablation.FACTORS))
            self.assertEqual(len(entry["repetitions"]), 1)
            for key in ("wall_seconds", "turns", "model_calls", "input_tokens",
                        "output_tokens", "tool_calls", "tool_errors",
                        "compactions", "receipt_events", "events"):
                self.assertGreaterEqual(entry["median"][key], 0)
            self.assertGreater(entry["median"]["turns"], 0)
            self.assertTrue(0.0 <= entry["success_rate"] <= 1.0)
            for run in entry["repetitions"]:
                self.assertIsInstance(run["success"], bool)
                for key in ("wall_seconds", "turns", "input_tokens",
                            "output_tokens", "tool_calls", "tool_errors"):
                    self.assertGreaterEqual(run[key], 0)


if __name__ == "__main__":
    unittest.main()
