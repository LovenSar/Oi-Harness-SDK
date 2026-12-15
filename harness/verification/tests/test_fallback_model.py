"""Fallback model configuration and runtime switching."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from adapters.ctf import champion_agent
from oi_core.contracts import ModelResponse, RunStatus
from oi_core.engine import AgentRuntime
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.policy import AllowAllPolicy


class _Tools:
    def execute(self, call):
        raise AssertionError("no tool call expected")


class _Primary:
    def __init__(self):
        self.calls = 0

    def complete(self, _messages):
        self.calls += 1
        raise ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT,
                                retryable=True)


class _Backup:
    def __init__(self):
        self.calls = 0

    def complete(self, _messages):
        self.calls += 1
        return ModelResponse(
            text="done", tool_calls=(),
            history_items=({"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(_results):
        return ()


class FallbackConfigTests(unittest.TestCase):
    def test_default_fallback_targets_the_local_balance_gateway(self):
        environ = champion_agent._fallback_environ()
        self.assertEqual(environ["LLM_BASE_URL"], "http://127.0.0.1:3425")
        self.assertEqual(environ["LLM_MODEL"], "group/auto-balance")
        self.assertTrue(environ["LLM_API_KEY"])

    def test_fallback_threshold_is_configurable_by_environment(self):
        root = Path(__file__).resolve().parents[3]
        environment = dict(os.environ)
        environment["LLM_FALLBACK_THRESHOLD"] = "5"
        output = subprocess.check_output(
            [sys.executable, "-c",
             "from adapters.ctf import champion_agent; print(champion_agent.LLM_FALLBACK_THRESHOLD)"],
            cwd=str(root), env=environment, text=True)
        self.assertEqual(output.strip(), "5")

    def test_invalid_threshold_uses_default_and_non_positive_is_clamped(self):
        root = Path(__file__).resolve().parents[3]
        for raw_value, expected in (("invalid", "3"), ("0", "1"), ("-2", "1")):
            environment = dict(os.environ)
            environment["LLM_FALLBACK_THRESHOLD"] = raw_value
            with self.subTest(raw_value=raw_value):
                output = subprocess.check_output(
                    [sys.executable, "-c",
                     "from adapters.ctf import champion_agent; print(champion_agent.LLM_FALLBACK_THRESHOLD)"],
                    cwd=str(root), env=environment, text=True)
                self.assertEqual(output.strip(), expected)

    def test_broker_entries_are_removed_from_the_fallback_overlay(self):
        with mock.patch.dict(os.environ, {
                "CORTEX_AGENT_URL": "http://broker.example",
                "CORTEX_AGENT_TOKEN": "secret"}, clear=False):
            environ = champion_agent._fallback_environ()
        self.assertNotIn("CORTEX_AGENT_URL", environ)
        self.assertNotIn("CORTEX_AGENT_TOKEN", environ)


class FallbackSwitchTests(unittest.TestCase):
    def test_a_connection_failure_switches_to_the_fallback_model(self):
        primary = _Primary()
        backup = _Backup()
        result = AgentRuntime(
            primary, _Tools(), [{"role": "user", "content": "hi"}],
            policy=AllowAllPolicy(), fallback_model=backup,
            fallback_threshold=1).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(primary.calls, 1)
        self.assertEqual(backup.calls, 1)

    def test_without_fallback_the_run_stops_as_before(self):
        primary = _Primary()
        result = AgentRuntime(
            primary, _Tools(), [{"role": "user", "content": "hi"}],
            policy=AllowAllPolicy()).run()
        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(primary.calls, 1)


if __name__ == "__main__":
    unittest.main()
