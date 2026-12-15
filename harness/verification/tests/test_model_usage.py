"""Model request usage and retry admission contract tests."""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("model_usage_agent", ROOT / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

from agent_runtime.domains.ctf_usage import UsageMeter


class ModelUsageTests(unittest.TestCase):
    def tearDown(self):
        agent.end_model_usage()
        agent._reset_usage_totals()

    def test_llm_usage_is_recorded_for_result_metrics(self):
        response = {"choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7}}
        with patch.dict(os.environ, {"LLM_API_KEY": "test", "LLM_MODEL": "test",
                                     "LLM_BASE_URL": "https://model.invalid/v1"}), \
                patch.object(agent, "request_json", return_value=response):
            content, error = agent._llm_once([], 100, 10)

        self.assertIsNone(error)
        self.assertEqual(content, "ok")
        self.assertEqual(agent._usage_totals(), {"input_tokens": 11, "output_tokens": 7})

    def test_usage_snapshot_counts_retries_and_keeps_missing_dimensions_unknown(self):
        calls = []

        def model_once(*_args):
            calls.append(True)
            if len(calls) == 1:
                agent._record_usage({"usage": {"prompt_tokens": 5}})
                return "", agent.LLMFailure("busy", kind="server", retryable=True)
            agent._record_usage({"usage": {"prompt_tokens": 7, "completion_tokens": 3}})
            return "answer", None

        with patch.object(agent, "_llm_once", side_effect=model_once), \
                patch.object(agent.time, "sleep"):
            agent.begin_model_usage()
            reply, error = agent.llm([])
            usage = agent.model_usage_snapshot()

        self.assertEqual((reply, error), ("answer", None))
        self.assertEqual(len(calls), 2)
        self.assertEqual(usage["request_attempts"], 2)
        self.assertEqual(usage["input_tokens"], 12)
        self.assertIsNone(usage["output_tokens"])
        self.assertFalse(usage["usage_complete"])

    def test_attempt_guard_stops_retry_before_another_provider_call(self):
        provider_calls = []
        admissions = iter((True, False))

        def model_once(*_args):
            provider_calls.append(True)
            return "", agent.LLMFailure("busy", kind="server", retryable=True)

        with patch.object(agent, "LLM_RETRIES", 3), \
                patch.object(agent, "_llm_once", side_effect=model_once), \
                patch.object(agent.time, "sleep"):
            agent.begin_model_usage()
            reply, error = agent.llm([], attempt_guard=lambda: next(admissions))

        usage = agent.model_usage_snapshot()
        self.assertEqual(reply, "")
        self.assertEqual(error.kind, "budget_exceeded")
        self.assertEqual(len(provider_calls), 1)
        self.assertEqual(usage["request_attempts"], 1)

    def test_run_deadline_bounds_retry_wait_and_prevents_late_provider_calls(self):
        provider_calls = []
        waits = []
        clock = [0.0]

        class CancelEvent:
            @staticmethod
            def is_set():
                return False

            def wait(self, duration):
                waits.append(duration)
                clock[0] += duration
                return False

        def model_once(*_args):
            provider_calls.append(True)
            return "", agent.LLMFailure("busy", kind="server", retryable=True)

        with patch.object(agent, "LLM_RETRIES", 5), \
                patch.object(agent, "_llm_once", side_effect=model_once), \
                patch.object(agent.time, "monotonic", side_effect=lambda: clock[0]):
            agent.begin_model_usage()
            reply, error = agent.llm(
                [], cancel_event=CancelEvent(), attempt_guard=lambda: True, deadline=2.5,
            )

        usage = agent.model_usage_snapshot()
        self.assertEqual(reply, "")
        self.assertEqual(error.kind, "deadline_exceeded")
        self.assertEqual(len(provider_calls), 2)
        self.assertEqual(waits, [1, 1.5])
        self.assertEqual(usage["request_attempts"], 2)

    def test_run_deadline_caps_each_provider_http_timeout(self):
        received_timeouts = []

        def model_once(_messages, _max_tokens, timeout):
            received_timeouts.append(timeout)
            return "answer", None

        with patch.object(agent, "LLM_TIMEOUT", 60), \
                patch.object(agent, "_llm_once", side_effect=model_once), \
                patch.object(agent.time, "monotonic", return_value=100):
            agent.begin_model_usage()
            reply, error = agent.llm([], deadline=102.5)

        self.assertEqual((reply, error), ("answer", None))
        self.assertEqual(received_timeouts, [2.5])

    def test_two_successful_attempts_derive_ttft_from_transport_timing(self):
        timings = iter([
            {"request_started_at": 20.0, "headers_at": 20.1, "first_byte_at": 20.4,
             "ended_at": 21.0, "status_code": 200,
             "request_bytes": 120, "response_bytes": 340},
            {"request_started_at": 30.0, "headers_at": 30.2, "first_byte_at": 30.9,
             "ended_at": 31.5, "status_code": 200,
             "request_bytes": 130, "response_bytes": 350},
        ])

        def transport(*_args, **_kwargs):
            agent.current_timing().update(next(timings))
            return {"choices": [{"message": {"content": "ok"},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2}}

        with patch.dict(os.environ, {"LLM_API_KEY": "test", "LLM_MODEL": "test",
                                     "LLM_BASE_URL": "https://model.invalid/v1"}), \
                patch.object(agent, "request_json", side_effect=transport):
            first_reply, first_error = agent.llm([], 100, 10)
            first = agent.model_usage_snapshot()
            second_reply, second_error = agent.llm([], 100, 10)
            second = agent.model_usage_snapshot()

        self.assertEqual((first_reply, first_error), ("ok", None))
        self.assertEqual((second_reply, second_error), ("ok", None))
        self.assertAlmostEqual(first["ttft_seconds"], 0.4)
        self.assertAlmostEqual(second["ttft_seconds"], 0.9)
        self.assertEqual(first["provider_status"], 200)
        self.assertEqual(second["provider_status"], 200)
        self.assertEqual(first["finish_reason"], "stop")
        self.assertEqual(first["model"], "test")
        self.assertEqual(first["request_bytes"], 120)
        self.assertEqual(second["response_bytes"], 350)
        self.assertEqual(len(first["attempts"]), 1)
        self.assertEqual(len(second["attempts"]), 1)

    def test_merge_model_timing_accumulates_metrics_and_keeps_first_ttft(self):
        agent.begin_model_usage()
        first = {"request_started_at": 5.0, "first_byte_at": 5.25,
                 "status_code": 200, "request_bytes": 10, "response_bytes": 100,
                 "finish_reason": "length", "model": "m1"}
        second = {"request_started_at": 7.0, "first_byte_at": 9.0,
                  "status_code": 500, "request_bytes": 20, "response_bytes": 200,
                  "finish_reason": "stop", "model": "m2"}
        for timing in (first, second):
            agent._begin_usage_attempt()
            agent._finish_usage_attempt()
            agent._merge_model_timing(timing)

        usage = agent.model_usage_snapshot()
        self.assertEqual(usage["request_attempts"], 2)
        self.assertEqual(usage["ttft_seconds"], 0.25)
        self.assertEqual(usage["request_bytes"], 30)
        self.assertEqual(usage["response_bytes"], 300)
        self.assertEqual(usage["provider_status"], 500)
        self.assertEqual(usage["finish_reason"], "stop")
        self.assertEqual(usage["model"], "m2")
        self.assertEqual(len(usage["attempts"]), 2)

    def test_retry_wait_seconds_accumulate_across_backoff_sleeps(self):
        calls = []

        def model_once(*_args):
            calls.append(True)
            if len(calls) < 3:
                return "", agent.LLMFailure("busy", kind="server", retryable=True)
            return "answer", None

        with patch.object(agent, "LLM_RETRIES", 4), \
                patch.object(agent, "_llm_once", side_effect=model_once), \
                patch.object(agent.time, "sleep"):
            agent.begin_model_usage()
            reply, error = agent.llm([])

        usage = agent.model_usage_snapshot()
        self.assertEqual((reply, error), ("answer", None))
        self.assertEqual(len(calls), 3)
        self.assertEqual(usage["retry_wait_seconds"], 3.0)
        self.assertIsInstance(usage["duration_seconds"], float)
        self.assertGreaterEqual(usage["duration_seconds"], 0.0)

    def test_snapshot_without_requests_keeps_timing_defaults(self):
        agent.begin_model_usage()
        usage = agent.model_usage_snapshot()

        self.assertEqual(usage["request_attempts"], 0)
        self.assertIsNone(usage["input_tokens"])
        self.assertIsNone(usage["output_tokens"])
        self.assertFalse(usage["usage_complete"])
        self.assertIsNone(usage["duration_seconds"])
        self.assertIsNone(usage["ttft_seconds"])
        self.assertEqual(usage["retry_wait_seconds"], 0.0)
        self.assertIsNone(usage["finish_reason"])
        self.assertIsNone(usage["provider_status"])
        self.assertIsNone(usage["model"])
        self.assertEqual(usage["request_bytes"], 0)
        self.assertEqual(usage["response_bytes"], 0)
        self.assertEqual(usage["attempts"], [])

    def test_model_usage_contexts_do_not_mix_between_threads(self):
        results = {}
        barrier = threading.Barrier(2)

        def collect(name, tokens):
            agent.begin_model_usage()
            agent._begin_usage_attempt()
            barrier.wait(timeout=2)
            agent._record_usage({"usage": {"prompt_tokens": tokens,
                                            "completion_tokens": tokens + 1}})
            agent._finish_usage_attempt()
            results[name] = agent.model_usage_snapshot()

        workers = [threading.Thread(target=collect, args=("a", 4)),
                   threading.Thread(target=collect, args=("b", 9))]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=2)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual((results["a"]["input_tokens"], results["a"]["output_tokens"]),
                         (4, 5))
        self.assertEqual((results["b"]["input_tokens"], results["b"]["output_tokens"]),
                         (9, 10))

    def test_separate_usage_meters_keep_totals_isolated(self):
        first = UsageMeter()
        second = UsageMeter()
        first.begin()
        first.begin_attempt()
        first.record_usage({"usage": {"prompt_tokens": 40, "completion_tokens": 4}})
        first.finish_attempt()
        second.begin()
        second.begin_attempt()
        second.record_usage({"usage": {"prompt_tokens": 70, "completion_tokens": 7}})
        second.finish_attempt()

        self.assertEqual(first.totals(), {"input_tokens": 40, "output_tokens": 4})
        self.assertEqual(second.totals(), {"input_tokens": 70, "output_tokens": 7})
        self.assertEqual(first.summary()["input_tokens"], 40)
        self.assertEqual(second.summary()["input_tokens"], 70)

class ParseReportTests(unittest.TestCase):
    def test_parse_report_identifies_direct_json(self):
        response = '[{"tool":"bash","command":"id"}]'

        calls = agent.parse_tool_calls(response)
        report = agent.last_parse_report

        self.assertEqual(calls, [{"tool": "bash", "command": "id"}])
        self.assertEqual(report["mode"], "json")
        self.assertEqual(report["tool_calls"], 1)
        self.assertEqual(report["source_chars"], len(response))
        self.assertFalse(report["repaired"])
        self.assertFalse(report["has_markdown_fence"])
        self.assertFalse(report["has_dsml"])
        self.assertFalse(report["unknown_tool"])

    def test_parse_report_flags_escape_repair_for_over_escaped_json(self):
        response = r'[{"tool": "bash", "command": "echo \$HOME"}]'

        calls = agent.parse_tool_calls(response)
        report = agent.last_parse_report

        self.assertEqual(calls, [{"tool": "bash", "command": "echo $HOME"}])
        self.assertEqual(report["mode"], "json_repair")
        self.assertTrue(report["repaired"])
        self.assertEqual(report["tool_calls"], 1)
        self.assertEqual(report["source_chars"], len(response))
        self.assertFalse(report["has_dsml"])


if __name__ == "__main__":
    unittest.main()
