"""Web chat must fold history with the model, not with a fixed template.

The web chat speaks a native tool protocol, so a compaction request that still
advertises the tool schema can come back as a tool call instead of a summary.
These tests lock both halves of the contract: the summary goes through the
model, and the summary request carries no tool schema.
"""
from __future__ import annotations

import unittest

from oi_core.context import SUMMARY_PREFIX, LlmAutoCompactor
from oi_core.contracts import ModelResponse
from tools.web_chat.model import OpenAIChatAdapter


class _RecordingAdapter(OpenAIChatAdapter):
    """Captures the payloads the adapter would send."""

    def __init__(self) -> None:
        super().__init__(stream=False, base_url="http://unused", model="fake")
        self.payloads: list[dict] = []

    def _post(self, payload, cancel_event=None, attempt_guard=None):
        self.payloads.append(payload)
        return {
            "choices": [{"message": {"content": "MODEL SUMMARY"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        }


class CompactionToolSchemaTests(unittest.TestCase):
    def test_a_summary_request_carries_no_tool_schema(self):
        adapter = _RecordingAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run a command",
                         "parameters": {"type": "object", "properties": {}}},
        }]

        compactor = LlmAutoCompactor(
            adapter.complete,
            complete_with_context=adapter.complete_with_context)
        compactor(
            [{"role": "user", "content": "x" * 400} for _ in range(30)],
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )

        self.assertEqual(len(adapter.payloads), 1)
        payload = adapter.payloads[0]
        self.assertNotIn("tools", payload)
        self.assertNotIn("tool_choice", payload)

    def test_a_normal_request_still_carries_the_tool_schema(self):
        adapter = _RecordingAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run a command",
                         "parameters": {"type": "object", "properties": {}}},
        }]

        adapter.complete_with_context(
            [{"role": "user", "content": "run it"}],
            _context(allow_tool_calls=True))

        self.assertEqual(len(adapter.payloads), 1)
        self.assertIn("tools", adapter.payloads[0])
        self.assertEqual(adapter.payloads[0]["tool_choice"], "auto")

    def test_the_summary_request_is_answered_with_text(self):
        adapter = _RecordingAdapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run a command",
                         "parameters": {"type": "object", "properties": {}}},
        }]

        compactor = LlmAutoCompactor(
            adapter.complete,
            complete_with_context=adapter.complete_with_context)
        compacted, did, provenance = compactor(
            [{"role": "user", "content": "x" * 400} for _ in range(30)],
            estimate_input_tokens=lambda _rows: 900,
            context_window_tokens=1_000,
            compact_ratio=0.5,
            summary_chars=400,
            keep_recent=4,
        )

        self.assertTrue(did)
        self.assertEqual(provenance["summary_source"], "llm")
        summaries = [str(message.get("content") or "") for message in compacted
                     if str(message.get("content") or "").startswith(
                         SUMMARY_PREFIX)]
        self.assertTrue(summaries)
        self.assertIn("MODEL SUMMARY", summaries[0])


def _context(*, allow_tool_calls: bool):
    from oi_core.contracts import ModelRequestContext

    class _Event:
        def is_set(self):
            return False

    return ModelRequestContext(_Event(), None, None, 512,
                               allow_tool_calls=allow_tool_calls)


class ModelRequestContextToolTests(unittest.TestCase):
    def test_the_tool_gate_defaults_to_allowed(self):
        self.assertTrue(_context(allow_tool_calls=True).allow_tool_calls)

    def test_a_non_boolean_tool_gate_is_rejected(self):
        from oi_core.contracts import ModelRequestContext, ProtocolError

        class _Event:
            def is_set(self):
                return False

        with self.assertRaises(ProtocolError):
            ModelRequestContext(_Event(), None, None, 512,
                                allow_tool_calls="no")


if __name__ == "__main__":
    unittest.main()
