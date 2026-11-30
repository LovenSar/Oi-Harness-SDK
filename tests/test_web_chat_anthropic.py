"""Anthropic Messages adapter: translation, streaming, thinking budgets."""
from __future__ import annotations

import unittest

from tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter


def make_adapter(**kwargs) -> AnthropicMessagesAdapter:
    return AnthropicMessagesAdapter(base_url="http://unused/v1", model="m", **kwargs)


class MessageTranslationTests(unittest.TestCase):
    def test_system_is_split_and_tool_messages_become_tool_results(self):
        adapter = make_adapter()
        system, converted = adapter._convert_messages([
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "bash", "arguments": "{\"command\":\"ls\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "a.txt"},
        ])
        self.assertEqual(system, ["be brief"])
        self.assertEqual([item["role"] for item in converted],
                         ["user", "assistant", "user"])
        self.assertEqual(converted[1]["content"][0]["type"], "tool_use")
        self.assertEqual(converted[1]["content"][0]["input"], {"command": "ls"})
        self.assertEqual(converted[2]["content"][0]["type"], "tool_result")
        self.assertEqual(converted[2]["content"][0]["tool_use_id"], "c1")

    def test_consecutive_same_role_is_merged(self):
        adapter = make_adapter()
        _, converted = adapter._convert_messages([
            {"role": "user", "content": "one"},
            {"role": "user", "content": "two"},
        ])
        self.assertEqual(len(converted), 1)
        self.assertEqual(len(converted[0]["content"]), 2)

    def test_tools_use_input_schema(self):
        adapter = make_adapter()
        adapter.tool_schemas = [{
            "type": "function",
            "function": {"name": "bash", "description": "run",
                         "parameters": {"type": "object",
                                        "properties": {"command": {"type": "string"}},
                                        "required": ["command"]}}}]
        tools = adapter._anthropic_tools()
        self.assertEqual(tools[0]["name"], "bash")
        self.assertIn("input_schema", tools[0])


class ResponseTests(unittest.TestCase):
    BODY = {
        "id": "msg_1", "type": "message", "role": "assistant",
        "stop_reason": "tool_use",
        "content": [
            {"type": "thinking", "thinking": "need a file"},
            {"type": "text", "text": "let me check"},
            {"type": "tool_use", "id": "tu_1", "name": "read_file",
             "input": {"path": "a.txt"}},
        ],
        "usage": {"input_tokens": 12, "output_tokens": 7},
    }

    def test_blocking_message_is_translated(self):
        adapter = make_adapter(stream=False)
        adapter._post = lambda payload: dict(self.BODY)

        response = adapter._complete([{"role": "user", "content": "hi"}], None)

        self.assertEqual(response.text, "let me check")
        self.assertEqual(response.reasoning, "need a file")
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(response.input_tokens, 12)
        self.assertEqual(response.output_tokens, 7)
        self.assertEqual(response.tool_calls[0].name, "read_file")
        self.assertEqual(response.tool_calls[0].arguments, {"path": "a.txt"})

    def test_streaming_events_are_accumulated(self):
        adapter = make_adapter(stream=True)
        adapter._stream_chunks = lambda payload: iter([
            {"type": "message_start",
             "message": {"usage": {"input_tokens": 9, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "thinking"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "thinking_delta", "thinking": "think"}},
            {"type": "content_block_start", "index": 1,
             "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "text_delta", "text": "hel"}},
            {"type": "content_block_delta", "index": 1,
             "delta": {"type": "text_delta", "text": "lo"}},
            {"type": "content_block_start", "index": 2,
             "content_block": {"type": "tool_use", "id": "tu_1", "name": "bash"}},
            {"type": "content_block_delta", "index": 2,
             "delta": {"type": "input_json_delta",
                       "partial_json": "{\"command\":"}},
            {"type": "content_block_delta", "index": 2,
             "delta": {"type": "input_json_delta", "partial_json": "\"ls\"}"}},
            {"type": "message_delta",
             "delta": {"stop_reason": "tool_use"},
             "usage": {"input_tokens": 9, "output_tokens": 5}},
        ])
        deltas = []
        adapter.on_delta = lambda stream, text: deltas.append((stream, text))

        response = adapter._complete([{"role": "user", "content": "hi"}], None)

        self.assertEqual(response.text, "hello")
        self.assertEqual(response.reasoning, "think")
        self.assertEqual(response.finish_reason, "tool_calls")
        self.assertEqual(response.tool_calls[0].arguments, {"command": "ls"})
        self.assertEqual(response.output_tokens, 5)
        self.assertEqual(deltas[:2], [("reasoning", "think"), ("content", "hel")])


class ThinkingBudgetTests(unittest.TestCase):
    def test_effort_maps_to_a_budget_smaller_than_max_tokens(self):
        adapter = make_adapter()
        payload = adapter._payload([{"role": "user", "content": "hi"}],
                                   16384, "high")
        self.assertEqual(payload["thinking"]["budget_tokens"], 8192)

    def test_budget_is_skipped_when_max_tokens_is_too_small(self):
        adapter = make_adapter()
        payload = adapter._payload([{"role": "user", "content": "hi"}], 64, "high")
        self.assertNotIn("thinking", payload)

    def test_auto_effort_sends_no_thinking(self):
        adapter = make_adapter()
        payload = adapter._payload([{"role": "user", "content": "hi"}], 4096, "auto")
        self.assertNotIn("thinking", payload)


if __name__ == "__main__":
    unittest.main()
