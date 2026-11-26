"""Direct tests for the CTF run-limit resolution in ctf_config."""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_runtime.domains import ctf_config


class TurnLimitTests(unittest.TestCase):
    def test_task_value_beats_process_default(self):
        self.assertEqual(
            ctf_config.turn_limit({"max_turns": 7}, max_turns=50), 7)

    def test_environment_value_beats_task_value(self):
        with patch.dict(os.environ, {"CTFY_EVAL_MAX_TURNS": "3"}):
            self.assertEqual(
                ctf_config.turn_limit({"max_turns": 10}, max_turns=50), 3)

    def test_zero_cap_disables_the_turn_budget(self):
        self.assertEqual(
            ctf_config.turn_limit({"max_turns": 0}, max_turns=0), 0)

    def test_bool_values_are_skipped(self):
        with patch.dict(os.environ, {"CTFY_EVAL_MAX_TURNS": "true"}):
            self.assertEqual(
                ctf_config.turn_limit({"max_turns": True}, max_turns=50), 50)


class ModelTokenLimitTests(unittest.TestCase):
    def test_task_value_is_used_without_process_config(self):
        self.assertEqual(
            ctf_config.model_token_limit({"max_model_tokens": 123}), 123)

    def test_process_config_takes_precedence(self):
        with patch.dict(os.environ, {"CHAMPION_MAX_MODEL_TOKENS": "456"}):
            self.assertEqual(
                ctf_config.model_token_limit({"max_model_tokens": 123}), 456)

    def test_missing_value_returns_none(self):
        self.assertIsNone(ctf_config.model_token_limit({}))

    def test_negative_or_bool_rejected(self):
        for invalid in (-1, True, "1.5"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                ctf_config.model_token_limit({"max_model_tokens": invalid})


class ContextWindowLimitTests(unittest.TestCase):
    def test_task_value_wins_over_environment(self):
        with patch.dict(os.environ, {"CHAMPION_CONTEXT_WINDOW_TOKENS": "8192"}):
            self.assertEqual(
                ctf_config.context_window_limit({"context_window_tokens": 3072}),
                3072)

    def test_environment_numeric_value_is_used(self):
        with patch.dict(os.environ, {"CHAMPION_CONTEXT_WINDOW_TOKENS": "4096"}):
            self.assertEqual(
                ctf_config.context_window_limit({}), 4096)

    def test_invalid_environment_value_rejected(self):
        for invalid in (0, True, "-2", "1.5"):
            with self.subTest(invalid=invalid), patch.dict(
                    os.environ, {"CHAMPION_CONTEXT_WINDOW_TOKENS": str(invalid)}):
                with self.assertRaises(ValueError):
                    ctf_config.context_window_limit({})

    def test_auto_probe_skipped_under_a_sub_second_deadline(self):
        with patch.dict(os.environ, {
                "CHAMPION_CONTEXT_WINDOW_TOKENS": "auto",
                "CHAMPION_RUN_TIMEOUT_SECONDS": "0.5",
                "CHAMPION_CONTEXT_WINDOW_FALLBACK_TOKENS": ""}):
            self.assertIsNone(
                ctf_config.context_window_limit({"run_timeout_seconds": 0.5}))

    def test_missing_value_returns_none(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CHAMPION_CONTEXT_WINDOW_TOKENS", None)
            os.environ.pop("CHAMPION_CONTEXT_WINDOW_FALLBACK_TOKENS", None)
            self.assertIsNone(ctf_config.context_window_limit({}))


class MergeSettingsTests(unittest.TestCase):
    def test_arrays_objects_and_scalars(self):
        merged = ctf_config.merge_settings([
            {"tools": ["read_file", "bash"], "nested": {"a": 1, "b": 2}, "limit": 1},
            {"Tools": [], "nested": {"b": 3, "c": 4}, "limit": 9,
             "tools": ["bash", "write_file"]},
        ])
        self.assertEqual(merged["tools"], ["read_file", "bash", "write_file"])
        self.assertEqual(merged["nested"], {"a": 1, "b": 3, "c": 4})
        self.assertEqual(merged["limit"], 9)

    def test_policy_first_non_empty_wins(self):
        self.assertEqual(
            ctf_config.resolve_policy_first_non_empty([{}, {"allow": ["read"]}, {"allow": ["bash"]}]),
            {"allow": ["read"]})
        self.assertEqual(ctf_config.resolve_policy_first_non_empty([{}, [], ""]), {})

    def test_merge_has_no_io(self):
        source = Path("agent_runtime/domains/ctf_config.py").read_text(encoding="utf-8")
        merge = source.split("def merge_settings", 1)[1].split("def resolve_policy", 1)[0]
        self.assertNotIn("open(", merge)
        self.assertNotIn("urllib", merge)
        policy = Path("oi_core/policy/_core.py").read_text(encoding="utf-8")
        self.assertIn("def authorize", policy)


if __name__ == "__main__":
    unittest.main()
