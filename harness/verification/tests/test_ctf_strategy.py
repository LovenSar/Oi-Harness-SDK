from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.domains.ctf_strategy import (
    pick_technique, progress_signature, record_trial, technique_hint, uct_score,
)
from agent_runtime.planner import should_replan
from agent_runtime.state import RuntimeState


class UCTStrategyTests(unittest.TestCase):
    def test_unexplored_techniques_win_before_uct(self):
        techniques = [{"pattern": "a", "confidence": 0.2},
                      {"pattern": "b", "confidence": 0.9}]
        picked, mode = pick_technique({"a": {"n": 3, "reward": 1.0}}, techniques, 5)
        self.assertEqual(picked["pattern"], "b")
        self.assertEqual(mode, "uct")

    def test_uct_favors_high_confidence_after_everything_was_tried(self):
        techniques = [{"pattern": "a", "confidence": 0.2},
                      {"pattern": "b", "confidence": 0.9}]
        trials = {"a": {"n": 1, "reward": 1.0}, "b": {"n": 1, "reward": 0.0}}
        picked, _ = pick_technique(trials, techniques, 5)
        self.assertEqual(picked["pattern"], "b")

    def test_uct_score_rewards_fewer_visits_and_more_turns(self):
        trial = {"conf": 0.5, "n": 1}
        self.assertGreater(uct_score(trial, 10), uct_score(trial, 2))
        self.assertGreater(uct_score({"conf": 0.5, "n": 1}, 10),
                           uct_score({"conf": 0.5, "n": 4}, 10))

    def test_record_trial_keeps_best_bounded_reward(self):
        bb = {"trials": {}}
        saved = []
        record_trial(bb, "sqli", "turn-1", 0.5, save=saved.append)
        record_trial(bb, "sqli", "turn-2", 1.4, save=saved.append)
        record_trial(bb, "sqli", "turn-3", 0.0, save=saved.append)
        trial = bb["trials"]["sqli"]
        self.assertEqual(trial["n"], 3)
        self.assertEqual(trial["reward"], 1.0)
        self.assertEqual(len(saved), 3)

    def test_technique_hint_disappears_when_policy_is_off(self):
        self.assertEqual(technique_hint(None), "")
        self.assertIn("Next suggested technique: sqli",
                      technique_hint("sqli"))


class ProgressSignatureTests(unittest.TestCase):
    def test_signature_tracks_note_and_board_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            notes = Path(directory) / "notes.md"
            notes.write_text("first", encoding="utf-8")
            first = progress_signature({"findings": []}, {"q": "a"}, ["q"], notes)
            second = progress_signature({"findings": []}, {"q": "a"}, ["q"], notes)
            notes.write_text("second", encoding="utf-8")
            third = progress_signature({"findings": [{"type": "url"}]},
                                       {"q": "a"}, ["q"], notes)
        self.assertEqual(first, second)
        self.assertNotEqual(first, third)
        self.assertNotEqual(first[-1], third[-1])


class ReplanThresholdTests(unittest.TestCase):
    def test_replan_stagnation_trigger_and_gap(self):
        state = RuntimeState(turn=10, last_progress_turn=5, last_replan_turn=0)
        self.assertTrue(should_replan(state, 10))
        self.assertFalse(should_replan(state, 2))

    def test_replan_respects_total_budget(self):
        state = RuntimeState(turn=20, last_progress_turn=0, replan_count=3)
        self.assertFalse(should_replan(state, 20))

    def test_replan_can_trigger_on_failures(self):
        state = RuntimeState(turn=10, last_progress_turn=10,
                             last_replan_turn=0, failures=["a", "b", "c"])
        self.assertTrue(should_replan(state, 10))
        state.failures = ["a"]
        self.assertFalse(should_replan(state, 10))


if __name__ == "__main__":
    unittest.main()
