import unittest

from hypothesis import given, strategies as st
from pydantic import TypeAdapter, ValidationError

from harness.examples.source_review import Read, SPECS, SourceReview, review_sources
from oi_core.contracts import ModelResponse, ToolCall
from oi_core.tools import tool_input_json_schema


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.review = SourceReview({"a.ts": "first\nsecond\nthird"})

    @given(st.integers(1, 100000))
    def test_lines(self, n):
        adapter = TypeAdapter(Read)
        for value in (str(n), n):
            args = adapter.validate_python({"path": "a.ts", "start": value, "end": n})
            self.assertEqual(args["start"], n)
        schema = tool_input_json_schema(SPECS["read_lines"])
        self.assertEqual(schema["properties"]["start"]["type"], "integer")

    def test_reversed_range(self):
        result = self.review.execute(ToolCall("x", "read_lines",
                                              dict(path="a.ts", start=3, end=2)))
        self.assertIn("normalized to 2-3", result.output)
        self.assertTrue(result.output.endswith("2 second\n3 third"))

    def test_invalid(self):
        for val in (True, -1, 0, 1.3, "no"):
            with self.assertRaises(ValidationError):
                TypeAdapter(Read).validate_python({"path": "a.ts", "start": val, "end": 2})
        result = self.review.execute(ToolCall("x", "read_lines",
                                             dict(path="../a.ts", start=1, end=2)))
        self.assertEqual(result.status, "failed")

    def test_only_committed_lines_elided(self):
        args = dict(path="a.ts", start=1, end=2)
        first = self.review.execute(ToolCall("x", "read_lines", args))
        self.assertFalse(self.review.seen)
        self.review.committed([dict(role="tool", content=first.output)])
        args.update(start=2, end=3)
        second = self.review.execute(ToolCall("y", "read_lines", args))
        self.assertNotIn("second", second.output)
        self.assertIn("third", second.output)
        self.review.committed([])
        self.assertIn("second", self.review._read(args))

    def test_page_and_limits(self):
        review = SourceReview({"x": "hit\n" * 200})
        self.assertIn("x:21 ", review._search(dict(query="HIT", page=2)))
        self.assertIn("next start=131", review._read(dict(path="x", start=1, end=200)))

    def test_continuations_keep_previous_citations(self):
        from types import SimpleNamespace
        self.review.seen = {"a.ts": {1, 2}}
        self.review.response(ModelResponse(text="a.ts:3"))
        self.review.event(SimpleNamespace(kind="output_truncated", payload={"stage": "continuation"}))
        self.review.response(ModelResponse(text=" and a.ts:2"))
        self.assertTrue(self.review.citation_errors())
        for invalid in ("a.ts:1-2,999", "a.ts:1,999", "a.ts:1、999-1000", "a.ts:1-100000000000"):
            self.review.response(ModelResponse(text=invalid))
            self.assertTrue(self.review.citation_errors())
        self.review.response(ModelResponse(text="a.ts:1，429 请求"))
        self.assertFalse(self.review.citation_errors())

    def test_index_and_bounded_repair(self):
        review = SourceReview({"a.ts": "// x\nexport function launch() {}"})
        self.assertIn("2:launch", review.index())
        review.response(ModelResponse(text="other.ts:2"))
        self.assertIsNotNone(review.check_answer(None))
        self.assertIsNone(review.check_answer(None))
        self.assertTrue(review.citation_errors())

    def test_runtime_citation_repair(self):
        class Model:
            def set_tool_specs(self, specs):
                self.specs = specs

            def format_tool_results(self, results):
                return tuple(dict(role="tool", content=r.model_content,
                                  tool_call_id=r.call_id) for r in results)

            def complete(self, messages):
                return next(replies)

        call = ToolCall("x", "read_lines", dict(path="a.ts", start="1", end=2))
        replies = iter([ModelResponse(tool_calls=(call,), finish_reason="tool_calls",
                         history_items=(dict(role="assistant", content="", tool_calls=[
                             dict(id=call.id, name=call.name, arguments=dict(call.arguments))]),)), ModelResponse(text="a.ts:3"),
                        ModelResponse(text="a.ts:1-2")])
        result, answer, errors = review_sources(Model(), {"a.ts": "one\ntwo\nthree"}, "check")
        self.assertEqual(result.status.value, "completed", result.error)
        self.assertEqual(result.turns, 3)
        self.assertEqual(result.tool_results[0].status, "completed")
        self.assertEqual(answer, "a.ts:1-2")
        self.assertFalse(errors)
