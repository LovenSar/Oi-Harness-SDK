"""Anthropic Messages adapter: translation, streaming, thinking budgets."""
from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from harness.tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter
from adapters.model.openai_chat import OpenAIChatAdapter
from oi_core.contracts import ModelResponse, ToolResult
from oi_core.errors import ModelRequestError


def make_adapter(**kwargs) -> AnthropicMessagesAdapter:
    return AnthropicMessagesAdapter(base_url="http://unused/v1", model="m", **kwargs)


class MessageTranslationTests(unittest.TestCase):
    def test_error_flag_follows_each_tool_result_across_history_replay(self):
        adapter = make_adapter()
        results = [
            ToolResult("ok", "check", "failed test count: 0"),
            ToolResult("bad", "check", "partial", "failed", "internal detail"),
            ToolResult("no", "edit", "", "rejected", "read first"),
            ToolResult("skip", "check", "", "not_started", "unavailable"),
            ToolResult("unknown", "edit", "unconfirmed", side_effect_unknown=True),
        ]
        history = json.loads(json.dumps(adapter.format_tool_results(results)))
        payload = adapter._payload(history, None, None)
        self.assertEqual(len(payload["messages"]), 1)
        blocks = payload["messages"][0]["content"]
        self.assertEqual([b["tool_use_id"] for b in blocks], [r.call_id for r in results])
        self.assertNotIn("is_error", blocks[0])
        self.assertTrue(all(b.get("is_error") is True for b in blocks[1:]))
        self.assertEqual([b["content"] for b in blocks], [
            "failed test count: 0", "partial", "read first", "unavailable", "unconfirmed"])
        self.assertNotIn("internal detail", json.dumps(payload))

    def test_native_error_flag_cannot_be_forged_by_text_or_non_boolean_metadata(self):
        adapter = make_adapter()
        for value in [False, 1, "true", None]:
            message = {"role": "tool", "tool_call_id": "id", "content": "is_error: true",
                       "is_error": value}
            _, rows = adapter._convert_messages([message])
            self.assertNotIn("is_error", rows[0]["content"][0])

    def test_replayed_tool_metadata_stays_off_chat_completions_wire(self):
        adapter = OpenAIChatAdapter(base_url="http://unused/v1", model="m", stream=False)
        tool = {"role": "tool", "tool_call_id": "a", "content": "read first"}
        history = [dict(tool, is_error=True)]
        with patch.object(adapter, "_blocking_response", return_value=ModelResponse(text="ok")) as send:
            adapter.complete(history)
        self.assertEqual(send.call_args.args[0]["messages"], [tool])
        self.assertIs(history[0]["is_error"], True)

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


class UsageAndLatencyTests(unittest.TestCase):
    def timed_stream(self, events):
        clock = [0.0]
        def feed(*args, **kwargs):
            for num, item in enumerate(events, 1):
                clock[0] = num * .25
                yield item
            clock[0] += .5  # HTTP teardown is outside the Messages interval.
        adapter = make_adapter()
        adapter._stream_chunks = feed
        with patch("adapters.model.anthropic_messages.time", SimpleNamespace(monotonic=lambda: clock[0])):
            return adapter._stream_response({}, started=0).metrics

    def test_messages_clock_matches_sdk_boundaries_and_keeps_ttft_distinct(self):
        start = {"type": "message_start", "message": {}}
        delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": ""}}
        text = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}}
        end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
        stop = {"type": "message_stop"}
        ping = {"type": "ping"}
        m = self.timed_stream([ping, start, ping, delta, text, end, stop, ping])
        self.assertIs(m["stream_complete"], True)
        self.assertEqual((m["stream_start_ms"], m["stream_ms"], m["first_delta_ms"]), (500, 1250, 500))
        self.assertEqual((m["ttft_seconds"], m["elapsed_seconds"]), (1.25, 2.5))
        silent = self.timed_stream([start, end, stop])
        self.assertEqual(silent["stream_ms"], 500)
        self.assertNotIn("first_delta_ms", silent)
        self.assertIsNone(silent["ttft_seconds"])

    def test_incomplete_or_ambiguous_messages_have_no_comparable_clock(self):
        start = {"type": "message_start", "message": {}}
        end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
        stop = {"type": "message_stop"}
        for parts in ([start, end], [end, stop], [start, stop], [start, start, end, stop],
                      [{"type": "message_start", "message": "bad"}, end, stop],
                      [start, {"type": "message_delta", "delta": "bad"}, end, stop],
                      [start, {"type": "message_delta", "delta": {"stop_reason": True}}, stop],
                      [start, stop, end], [start, end, stop, stop], [end, start, end, stop],
                      [start, end, stop, {"type": "content_block_delta", "delta": {}}],
                      [{"type": "message_start"}, end, stop], [start, end, stop, start]):
            with self.subTest(parts=parts):
                m = self.timed_stream(parts)
                self.assertIs(m["stream_complete"], False)
                self.assertFalse({"stream_start_ms", "stream_ms", "first_delta_ms"} & m.keys())
                self.assertNotIn("delta_counts", m)

    def test_delivery_counts_only_nonempty_visible_and_tool_deltas(self):
        def part(kind, **data):
            return {"type": "content_block_delta", "delta": {"type": kind, **data}}

        parts = [{"type": "message_start", "message": {}},
                 part("text_delta", text=""), part("text_delta", text="字🌍"),
                 part("thinking_delta", thinking="not counted"),
                 part("input_json_delta", partial_json='{"n":'), part("input_json_delta", partial_json="2}"),
                 {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, {"type": "message_stop"}]
        m = self.timed_stream(parts)
        self.assertEqual(m["delta_counts"], dict(text_chunks=1, text_chars=2, tool_chunks=2, tool_chars=7))
        parts[1] = part("text_delta")
        self.assertNotIn("delta_counts", self.timed_stream(parts))
        for malformed in ("not a mapping", ["bad"], 123):
            parts[3] = {"type": "content_block_delta", "delta": malformed}
            with self.assertRaisesRegex(ModelRequestError, "invalid content_block_delta") as error:
                self.timed_stream(parts)
            self.assertFalse(error.exception.retryable)

    @settings(max_examples=40, deadline=None)
    @given(*[st.integers(0, 10**7) for _ in range(3)])
    def test_total_includes_cached_and_created_tokens_once(self, raw, hit, created):
        usage = dict(input_tokens=raw, cache_read_input_tokens=hit, cache_creation_input_tokens=created,
                     output_tokens=3)
        adapter = make_adapter()
        response = adapter._from_message({"usage": usage}, 2.0, False)
        self.assertEqual(response.input_tokens, raw + hit + created)
        self.assertEqual(response.metrics["cache_read_tokens"], hit)
        self.assertIsNone(response.metrics["ttft_seconds"])
        adapter._stream_chunks = lambda *a, **kw: iter([
            {"type": "message_start", "message": {"usage": usage}},
            {"type": "message_delta", "usage": {**usage, "output_tokens": 5}},
            {"type": "message_delta", "usage": {"output_tokens": 8}},
        ])
        streamed = adapter._complete([], None)
        self.assertEqual(streamed.input_tokens, raw + hit + created)
        self.assertEqual(streamed.output_tokens, 8)
        self.assertEqual(streamed.metrics["cache_read_tokens"], hit)
        self.assertEqual(adapter.input_tokens, 2 * (raw + hit + created))
        self.assertIsNone(streamed.metrics["ttft_seconds"])

    def test_uncertain_usage_is_not_a_false_zero(self):
        adapter = make_adapter()
        response = adapter._from_message({"usage": {"input_tokens": 6}}, 0.1, False)
        self.assertEqual(response.input_tokens, 6)
        self.assertNotIn("cache_read_tokens", response.metrics)
        for bad in [True, -1, 1.5, "6", [], 2**65]:
            for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                usage = {"input_tokens": 1, "cache_read_input_tokens": 0, k: bad, "output_tokens": 3}
                response = adapter._from_message({"usage": usage}, 0.1, False)
                self.assertIsNone(response.input_tokens)
                self.assertNotIn("cache_read_tokens", response.metrics)
                self.assertEqual(response.output_tokens, 3)
        self.assertIsNone(adapter._from_message({"usage":{"cache_read_input_tokens":4}}, 1, False).input_tokens)

    def test_revised_final_input_replaces_estimate_and_preserves_omitted_fields(self):
        adapter = make_adapter()
        adapter._stream_chunks = lambda *a, **kw: iter([
            {"type": "message_start", "message": {"usage": {
                "input_tokens": 1128, "cache_creation_input_tokens": 12}}},
            {"type": "message_delta", "usage": {
                "input_tokens": 180, "cache_read_input_tokens": 1280, "output_tokens": 72}},
        ])
        response = adapter._complete([], None)
        self.assertEqual(response.input_tokens, 1472)
        self.assertEqual(response.metrics["cache_read_tokens"], 1280)
        self.assertEqual(response.output_tokens, 72)

    def test_stream_replaced_by_whole_json_does_not_report_latency_as_ttft(self):
        adapter = make_adapter(stream=True)
        body = {"content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 2, "cache_read_input_tokens": 9, "output_tokens": 1}}
        adapter._stream_chunks = lambda *a, **kw: iter([{"__blocking__": body}])
        response = adapter._complete([{"role": "user", "content": "hi"}], None)
        self.assertEqual((response.text, response.input_tokens), ("ok", 11))
        self.assertFalse(response.metrics["stream"])
        self.assertNotIn("stream_complete", response.metrics)
        self.assertIsNone(response.metrics["ttft_seconds"])
        self.assertEqual(response.metrics["cache_read_tokens"], 9)

    def test_ttft_is_the_first_nonempty_output_not_ping_or_header(self):
        for first in [
            {"type":"content_block_start", "content_block":{"type":"tool_use","name":"Read"}},
            {"type":"content_block_start", "content_block":{"type":"text","text":"start"}},
            {"type":"content_block_delta", "delta":{"type":"thinking_delta","thinking":"part"}},
            {"type":"content_block_delta", "delta":{"type":"text_delta","text":"a"}},
            {"type":"content_block_delta", "delta":{"type":"input_json_delta","partial_json":"{}"}},
        ]:
            now = [0]
            def events(*args, **kwargs):
                for i, row in enumerate([
                    {"type":"ping"},
                    {"type":"message_start", "message":{"usage":{"input_tokens":1}}},
                    {"type":"content_block_start","content_block":{"type":"text","text":""}},
                    {"type":"content_block_delta","delta":{"type":"text_delta","text":""}},
                    first, {"type":"message_stop"},
                ], 1):
                    now[0] = i
                    yield row
            adapter = make_adapter()
            adapter._stream_chunks = events
            with patch("adapters.model.anthropic_messages.time", SimpleNamespace(monotonic=lambda:now[0])):
                result = adapter._stream_response({}, started=0)
            self.assertEqual(result.metrics["ttft_seconds"], 5)
            self.assertEqual(result.metrics["elapsed_seconds"], 6)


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
