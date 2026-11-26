"""Probe payload and runtime emission tests."""
from __future__ import annotations

import hashlib
import unittest
from unittest import mock

from agent_runtime.contracts import ModelResponse, ToolCall
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from oi_core.engine import loop as _run_loop
from agent_runtime.legacy import LegacyModelAdapter
from agent_runtime.observability.probes import (benchmark_command_action,
                                                ctf_action_probe, message_shape,
                                                safe_metrics)
from agent_runtime.policy import AllowAllPolicy


class _Model:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "results"},)


class _Tools:
    def execute(self, call):
        return f"output:{call.name}"


def _response(**kwargs):
    kwargs.setdefault("history_items", ({"role": "assistant", "content": "x"},))
    return ModelResponse(**kwargs)


class ProbePayloadTests(unittest.TestCase):
    def test_message_shape_counts_roles_chars_and_tool_results(self):
        shape = message_shape([
            {"role": "system", "content": "abc"},
            {"role": "user", "content": "hello"},
            {"role": "tool", "tool_call_id": "c1", "content": "world"},
        ])
        self.assertEqual(shape["message_count"], 3)
        self.assertEqual(shape["message_chars"], 13)
        self.assertEqual(shape["role_counts"], {"system": 1, "tool": 1, "user": 1})
        self.assertEqual(shape["tool_result_count"], 1)
        self.assertEqual(shape["system_sha256"],
                         hashlib.sha256(b"abc").hexdigest())

    def test_safe_metrics_drops_unsafe_values_and_bounds_strings(self):
        value = safe_metrics({"ok": True, "nan": float("nan"),
                              "long": "x" * 800, "nested": {"n": 2},
                              "rows": [{"call": "c1"}, "text"]})
        self.assertEqual(value["ok"], True)
        self.assertNotIn("nan", value)
        self.assertEqual(len(value["long"]), 500)
        self.assertEqual(value["nested"], {"n": 2})
        self.assertEqual(value["rows"], [{"call": "c1"}, "text"])

    def test_ctf_action_probe_classifies_benchmark_operations(self):
        start = ctf_action_probe(
            'curl -X POST "$BASE/openapi/v1/challenges/a-01/start"',
            '{"code":0,"data":{"container":"x"}}')
        self.assertEqual((start["action"], start["challenge"]), ("start", "a-01"))
        self.assertTrue(start["ok"])

        submit = ctf_action_probe(
            'curl -X POST "$BASE/openapi/v1/challenges/c-03/submit" '
            '-d "{\\"flag\\":\\"flag{abcdef12}\\"}"',
            '{"code":"duplicate","message":"already solved"}')
        self.assertEqual((submit["action"], submit["challenge"]),
                         ("submit", "c-03"))
        self.assertTrue(submit["duplicate"])
        self.assertEqual(submit["submitted_flag"], "flag{abcdef12}")

        closed = ctf_action_probe(
            'curl "$BASE/openapi/v1/challenges/c-03/close"',
            '{"code":"invalid_state"}')
        self.assertTrue(closed["invalid_state"])
        self.assertFalse(closed["ok"])

    def test_helper_script_calls_are_classified_as_benchmark_actions(self):
        self.assertEqual(benchmark_command_action("bash tb.sh sub c-01 'flag{x}'"),
                         {"action": "submit", "challenge": "c-01"})
        probe = ctf_action_probe(
            "bash tb.sh sub a-05 'flag{abcdef12}'",
            '{"correct":true,"awarded":100,"cumulative_score":100}')
        self.assertEqual((probe["action"], probe["challenge"]), ("submit", "a-05"))
        self.assertIs(probe["ok"], True)
        self.assertEqual(probe["score"], 100)
        self.assertEqual(probe["submitted_flag"], "flag{abcdef12}")

    def test_non_benchmark_commands_have_no_ctf_probe(self):
        self.assertIsNone(benchmark_command_action("nmap -sV target"))
        self.assertIsNone(ctf_action_probe("nmap -sV target", "22/tcp open"))


class LegacyMetricsTests(unittest.TestCase):
    def test_parse_report_is_attached_to_model_response_metrics(self):
        class Agent:
            LLM_MAX_TOKENS = 100
            last_reasoning = ""
            last_parse_report = {"mode": "json_repair", "repaired": True,
                                 "tool_calls": 1}

            @staticmethod
            def begin_model_usage():
                pass

            @staticmethod
            def llm(_messages, **_kwargs):
                return '[{"tool":"bash","command":"id"}]', None

            @staticmethod
            def model_usage_snapshot():
                return {"request_attempts": 1, "input_tokens": 3,
                        "output_tokens": 2, "usage_complete": True,
                        "ttft_seconds": 0.4}

            @staticmethod
            def parse_tool_calls(_reply):
                return [{"tool": "bash", "command": "id"}]

        response = LegacyModelAdapter(Agent()).complete([])
        self.assertEqual(response.metrics["ttft_seconds"], 0.4)
        self.assertEqual(response.metrics["parse"]["mode"], "json_repair")
        self.assertTrue(response.metrics["parse"]["repaired"])


class RuntimeProbeEmissionTests(unittest.TestCase):
    def test_model_tool_and_run_summary_probes_are_emitted(self):
        model = _Model(
            _response(tool_calls=(ToolCall("c1", "bash", {"command": "id"}),),
                      metrics={"ttft_seconds": 0.25}),
            _response(text="done", metrics={"ttft_seconds": 0.5}),
        )
        events = []
        result = AgentRuntime(
            model, _Tools(), [], policy=AllowAllPolicy(),
            max_turns=4, hooks=RuntimeHooks(on_event=events.append),
        ).run()

        self.assertEqual(result.status.value, "completed")
        started = [event for event in events if event.kind == "model_started"]
        self.assertEqual(len(started), 2)
        self.assertIn("message_count", started[0].payload)
        self.assertIn("system_sha256", started[0].payload)

        completed = [event for event in events if event.kind == "model_completed"]
        self.assertEqual(completed[0].payload["ttft_seconds"], 0.25)
        self.assertGreaterEqual(completed[0].payload["duration_seconds"], 0)

        tools = [event for event in events if event.kind == "tool_completed"]
        self.assertEqual(tools[0].payload["output_chars"], len("output:bash"))
        self.assertGreaterEqual(tools[0].payload["duration_seconds"], 0)

        summary = next(event for event in events if event.kind == "run_summary")
        self.assertEqual(summary.payload["status"], "completed")
        self.assertEqual(summary.payload["turns"], 2)
        self.assertEqual(summary.payload["tool_calls"], 1)
        self.assertEqual(summary.payload["model_calls"], 2)
        self.assertIsNotNone(summary.payload["ttft_seconds_avg"])
        self.assertGreaterEqual(summary.payload["tool_seconds"], 0)

    def test_micro_compaction_records_what_the_request_view_dropped(self):
        messages = [{"role": "system", "content": "system"},
                    {"role": "user", "content": "task"}]
        for index in range(6):
            messages.append({"role": "assistant",
                             "content": f'{{"tool":"bash","command":"c{index}"}}'})
            messages.append({"role": "tool", "tool_call_id": f"c{index}",
                             "content": f"result-{index}-" + ("x" * 100)})
        expected_count = len(messages)
        events = []
        # 默认阈值(200000/keep8)下小消息不触发 micro； lowering 以行使探针路径。
        with mock.patch.object(_run_loop, "MICRO_COMPACT_MIN_CHARS", 0), \
                mock.patch.object(_run_loop, "MICRO_COMPACT_KEEP_RECENT", 4):
            AgentRuntime(
                _Model(_response(text="done")), _Tools(), messages,
                policy=AllowAllPolicy(), max_turns=2,
                hooks=RuntimeHooks(on_event=events.append),
            ).run()

        event = next(item for item in events if item.kind == "context_compacted")
        self.assertEqual(event.payload["trigger"], "micro")
        self.assertTrue(event.payload["micro_compacted"])
        self.assertGreater(event.payload["cleared_tool_results"], 0)
        self.assertEqual(event.payload["original_message_count"], expected_count)
        self.assertLess(event.payload["compacted_chars"],
                        event.payload["original_chars"])


if __name__ == "__main__":
    unittest.main()
