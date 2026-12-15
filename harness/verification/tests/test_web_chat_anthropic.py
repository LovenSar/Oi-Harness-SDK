"""Anthropic Messages adapter: translation, streaming, thinking budgets."""
from __future__ import annotations

import unittest

from harness.tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter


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
        adapter._stream_chunks = lambda payload, cancel_event=None: iter([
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


class CitationTests(unittest.TestCase):
    def test_blocking_text_citations_are_collected(self):
        adapter = make_adapter(stream=False)
        adapter._post = lambda payload: {
            "content": [{"type": "text", "text": "quoted", "citations": [
                {"type": "char_location", "document_index": 0, "start": 1,
                 "end": 3, "cited_text": "ab"}]}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 2},
        }

        response = adapter._complete([{"role": "user", "content": "x"}], None)

        self.assertEqual(response.metrics["citations"][0]["cited_text"], "ab")

    def test_streaming_citations_delta_is_collected(self):
        adapter = make_adapter(stream=True)
        adapter._stream_chunks = lambda payload, cancel_event=None: iter([
            {"type": "message_start", "message": {"usage": {"input_tokens": 1}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "q"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "citations_delta",
                       "citation": {"type": "char_location", "cited_text": "ab"}}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
             "usage": {"output_tokens": 2}},
        ])

        response = adapter._complete([{"role": "user", "content": "x"}], None)

        self.assertEqual(response.text, "q")
        self.assertEqual(len(response.metrics["citations"]), 1)


class ContentBlockTests(unittest.TestCase):
    def test_document_blocks_pass_through(self):
        adapter = make_adapter()
        _, converted = adapter._convert_messages([
            {"role": "user", "content": [
                {"type": "document",
                 "source": {"type": "file", "file_id": "f1"}}]}])
        self.assertEqual(converted[0]["content"][0]["type"], "document")
        self.assertEqual(converted[0]["content"][0]["source"]["file_id"], "f1")

    def test_file_block_helper(self):
        block = AnthropicMessagesAdapter.file_block("f1", media_type="text/plain")
        self.assertEqual(block["type"], "document")
        self.assertEqual(block["source"]["file_id"], "f1")
        self.assertEqual(block["source"]["media_type"], "text/plain")


class StaticCapabilityTests(unittest.TestCase):
    def test_official_endpoint_without_catalog_uses_the_static_table(self):
        adapter = make_adapter()
        adapter.model = "claude-opus-5-5-20260101"
        adapter._get_json = lambda path: (_ for _ in ()).throw(RuntimeError("404"))

        capabilities = adapter.discover()

        self.assertEqual(capabilities.context_window_tokens, 200_000)
        self.assertTrue(capabilities.supports_reasoning)
        self.assertIn("static_fallback", capabilities.assumed_fields)

    def test_catalog_wins_over_the_static_table(self):
        adapter = make_adapter()
        adapter.model = "claude-opus-5-5"
        adapter._get_json = lambda path: {"data": [{
            "id": "claude-opus-5-5", "context_window": 1_000_000,
            "max_output_tokens": 128_000}]}

        capabilities = adapter.discover()

        self.assertEqual(capabilities.context_window_tokens, 1_000_000)


class BatchAndFileMethodTests(unittest.TestCase):
    def test_batch_methods_use_batch_paths(self):
        adapter = make_adapter()
        posts: list[str | None] = []
        gets: list[str] = []
        adapter._post = lambda payload, path=None: posts.append(path) or {"id": "b1"}
        adapter._get_json = lambda path: gets.append(path) or {"id": "b1"}

        adapter.create_batch([{"custom_id": "1", "params": {}}])
        adapter.get_batch("b1")
        adapter.list_batches(limit=5)
        adapter.cancel_batch("b1")

        self.assertEqual(posts, ["/messages/batches", "/messages/batches/b1/cancel"])
        self.assertEqual(gets, ["/messages/batches/b1", "/messages/batches?limit=5"])

    def test_upload_file_builds_a_multipart_body(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        adapter = make_adapter()

        class FakeResponse:
            def __init__(self, body):
                self.body = body

            def read(self):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        seen = {}

        def fake_request(method, path, *, body=None, headers=None):
            seen["method"] = method
            seen["path"] = path
            seen["body"] = body
            seen["headers"] = headers
            return FakeResponse(b'{"id": "file_1"}')

        adapter._request_raw = fake_request
        with TemporaryDirectory() as tmp:
            sample = Path(tmp) / "a.txt"
            sample.write_text("hello", encoding="utf-8")
            result = adapter.upload_file(sample, mime_type="text/plain",
                                         purpose="user_data")

        self.assertEqual(result["id"], "file_1")
        self.assertEqual(seen["path"], "/files")
        self.assertIn(b"hello", seen["body"])
        self.assertIn(b"purpose", seen["body"])
        self.assertIn("multipart/form-data", seen["headers"]["Content-Type"])
