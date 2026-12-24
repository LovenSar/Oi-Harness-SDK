import unittest
from unittest.mock import patch

from hypothesis import given, strategies as st
from pydantic import TypeAdapter, ValidationError

from oi_core import AgentRuntime, CapabilityPolicy
from oi_core.evidence import Read, SPECS, SourceReview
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
        msg = dict(role="tool", tool_call_id="x", content=first.output)
        self.review.committed([msg], [])
        self.assertFalse(self.review.seen)
        self.review.committed([dict(msg, tool_call_id="other")], [first])
        self.assertFalse(self.review.seen)
        self.review.committed([dict(msg, content=first.output + " altered")], [first])
        self.assertFalse(self.review.seen)
        block = dict(type="tool_result", tool_use_id="x",
                     content=[dict(type="text", text=first.output)])
        self.review.committed([dict(role="user", content=[block])], [first])
        self.assertEqual(self.review.seen["a.ts"], {1, 2})
        self.review.committed([msg], [first])
        args.update(start=2, end=3)
        second = self.review.execute(ToolCall("y", "read_lines", args))
        self.assertNotIn("second", second.output)
        self.assertIn("third", second.output)
        self.review.committed([], [first])
        self.assertIn("second", self.review._read(args))

    def test_page_and_limits(self):
        review = SourceReview({"x": "hit\n" * 200})
        self.assertIn("x:21 ", review._search(dict(query="HIT", page=2)))
        self.assertIn("next start=131", review._read(dict(path="x", start=1, end=200)))

    def test_search_pages_count_all_hits_and_deduplicate_terms(self):
        class UnformattablePath(str):
            def __format__(self, spec):
                raise AssertionError("formatted a result outside the requested page")

        review = SourceReview({
            UnformattablePath("a"): "needle\n" * 20,
            "middle": "needle\n" * 9 + "needle other\n" + "other\n" * 10,
            UnformattablePath("z"): "other",
        }, index_allowed=False)
        expected = "41 matches, showing 20; 20/page\n" + "\n".join([
            *(f"middle:{i} needle" for i in range(1, 10)),
            "middle:10 needle other",
            *(f"middle:{i} other" for i in range(11, 21)),
        ])
        self.assertEqual(review._search(dict(query="needle|other", page=2)), expected)
        self.assertEqual(review._search(dict(query="needle|other", page=4)), "41 matches, showing 0; 20/page\n")

    def test_continuations_keep_previous_citations(self):
        replies = iter([ModelResponse(text="part ", finish_reason="length"),
                        ModelResponse(text="two")])

        class Model:
            def complete(self, messages):
                return next(replies)

        rt = AgentRuntime(Model(), tools=object())
        self.assertEqual(rt.run().status.value, "completed")
        self.assertEqual(rt.answer_text, "part two")
        self.review.seen = {"a.ts": {1, 2}}
        self.review.last = "a.ts:3 and a.ts:2"
        self.assertTrue(self.review.citation_errors())
        for invalid in ("a.ts:1 - 999", "a.ts:1-2,999", "a.ts:1,999", "a.ts:1、999-1000", "a.ts:1-100000000000"):
            self.review.last = invalid
            self.assertTrue(self.review.citation_errors())
        self.review.last = "a.ts:1，429 请求"
        self.assertFalse(self.review.citation_errors())

    def test_inline_citation_list(self):
        self.review.seen = {"a.ts": {1, 2}}
        self.review.last = "`a.ts:1`（start）、`:2`（next）、`:3`"
        self.assertEqual(self.review.citation_errors(), ["a.ts:3-3"])
        self.review.last = "`a.ts:1`（start）、`:2`"
        self.assertFalse(self.review.citation_errors())

        self.review.last = "`a.ts:1`（start）、\n`:2`"
        self.assertEqual(list(self.review._refs()), [("a.ts", "1", "1")])

    def test_audit_reuses_refs_per_call_without_crossing_anchor_groups(self):
        review = SourceReview({
            "a.ts": "cacheA.clear()\ncacheA.delete(x)",
            "b.ts": "cacheB.clear()\ncacheB.delete(x)",
        })
        review.seen = {"a.ts": {1, 2}, "b.ts": {1, 2}}
        cases = (
            ("a.ts:1-2 b.ts:1-2 cacheA cacheB", []),
            ("a.ts:1-2 b.ts:999 cacheA cacheB", [
                "b.ts:999-999",
                "核对 cacheB 的 clear 所在函数及条件 b.ts:1",
                "核对 cacheB 的 delete 所在函数及条件 b.ts:2",
            ]),
        )
        with patch.object(review, "_refs", wraps=review._refs) as refs_spy:
            for review_text, expected in cases:
                with self.subTest(review=review_text):
                    refs_spy.reset_mock()
                    review.last = review_text
                    self.assertEqual(review.audit(), expected)
                    self.assertEqual(refs_spy.call_count, 2)

    def test_audit_review_with_no_effective_anchor_group_does_not_rescan_refs(self):
        review = SourceReview({"a.ts": "first"})
        review.seen = {"a.ts": {1}}
        review.last = "a.ts:1"
        self.assertEqual(review.audit(), [])
        with patch.object(review, "_refs", wraps=review._refs) as refs_spy, \
                patch.object(review, "citation_errors", wraps=review.citation_errors) as citation_spy:
            self.assertEqual(review.audit(), [])
            citation_spy.assert_called_once_with()
            self.assertEqual(refs_spy.call_count, 1)

    def test_refs_skip_long_unnumbered_text_and_keep_adjacent_paths(self):
        self.review.last = "中" * 4096 + "。见 a.py:1-2 a.py:1b.py:2"
        self.assertEqual(list(self.review._refs()), [
            ("a.py", "1", "2"), ("a.py", "1", "1"), ("b.py", "2", "2")
        ])

    def test_only_missing_ranges_requested_once(self):
        self.review.seen = {"a.ts": {2}}
        self.review.last = "a.ts:1-3 a.ts:3 a.ts:999"
        self.assertEqual(self.review._missing_reads(), ["a.ts:1-1", "a.ts:3-3"])

    def test_function_label_in_single_source_list(self):
        self.review.last = "a.ts:1、`check` 2、`flush` 循环 3（关闭）"
        self.review.seen = {"a.ts": {1, 2}}
        self.assertEqual(self.review.citation_errors(), ["a.ts:3-3"])
        self.review.last = "a.ts:1、2 秒后再试、`check` 3ms"
        self.assertEqual(list(self.review._refs()), [("a.ts", "1", "1")])

    def test_values_are_not_paths(self):
        self.review.seen = {"a.ts": {1}}
        self.review.last = "deadline:10_000 retries:0 a.ts:1"
        self.assertFalse(self.review.citation_errors())
        self.review.last += " missing.ts:2"
        self.assertTrue(self.review.citation_errors())

    def test_index_and_bounded_repair(self):
        review = SourceReview({"a.ts": "// x\nexport function launch() {}"})
        self.assertIn("2:launch", review.index())
        review.last = "other.ts:2"
        self.assertIsNotNone(review.check_answer(review.audit()))
        self.assertIsNone(review.check_answer(review.audit()))
        self.assertTrue(review.citation_errors())

    def test_missing_cleanup_and_predicate(self):
        review = SourceReview({"a.ts": "cache.clear()\ncache.delete(k)\n"
                               "function prefersLogin() {}\nfunction supportsLogin() {}"})
        review.seen = {"a.ts": {1, 2, 3, 4}}
        review.last = "cache Login a.ts:2-3"
        self.assertEqual(len(review.audit()), 2)
        review.last += " a.ts:1 a.ts:4"
        self.assertFalse(review.audit())

    def test_citing_predicates_alone_does_not_explain_them(self):
        review = SourceReview({"a.ts": """function prefersLogin(s) {
  if (s.origin === 'system' && s.name === Builtins.primary) return true
  return s.mode !== 'guest'
}
function supportsLogin(s) {
  return Boolean(s.endpoint) && prefersLogin(s)
}"""})
        review.seen = {"a.ts": set(range(1, 8))}
        review.last = "prefersLogin supportsLogin a.ts:1-7"
        self.assertEqual(len(review.audit()), 3)
        review.last += " system primary guest endpoint"
        self.assertFalse(review.audit())

    def test_repair_does_not_expand_to_adjacent_maps(self):
        review = SourceReview({"a.ts": "cache.clear()\ncache.delete(k)\n"
                               "other.clear()\nother.delete(k)"})
        review.seen = {"a.ts": set(range(1, 5))}
        review.last = "cache a.ts:2"
        self.assertTrue(review.audit())
        review.last = "cache a.ts:1-2 other a.ts:3"
        self.assertFalse(review.audit())
        review.last = "other a.ts:3"
        self.assertTrue(review.audit())

    def test_unverified_answer_cannot_complete(self):
        class Model:
            def complete(self, messages):
                return ModelResponse(text="a.ts:2")

        runtime = AgentRuntime(Model(), sources={"a.ts": "one"})
        result = runtime.run()
        self.assertEqual(result.status.value, "stop_hook_prevented")
        self.assertEqual(result.turns, 2)
        self.assertTrue(runtime.evidence_errors)

    def test_custom_policy_no_implicit_index(self):
        policy = CapabilityPolicy(set())
        rt = AgentRuntime(object(), sources={"a.ts": "function privateName() {}"},
                          policy=policy)
        self.assertIs(rt.policy, policy)
        self.assertNotIn("privateName", str(rt.messages))
        with self.assertRaises(ValueError):
            AgentRuntime(object(), tools=object(), sources={"a.ts": "text"})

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
        rt = AgentRuntime(Model(), sources={"a.ts": "one\ntwo\nthree"},
                          messages=[dict(role="user", content="check")])
        result = rt.run()
        answer, errors = rt.answer_text, rt.evidence_errors
        self.assertEqual(result.status.value, "completed", result.error)
        self.assertEqual(result.turns, 3)
        self.assertEqual(result.tool_results[0].status, "completed")
        self.assertEqual(answer, "a.ts:1-2")
        self.assertFalse(errors)


class FlowTests(unittest.TestCase):
    SOURCE = """for (const item of items) {
  try { send(item) } catch (failure) {
    // throw fake
    if (item.next && isBusy(failure)) { log("throw fake"); continue }
    if (fatal || locked(failure)) throw failure
    throw original
  }
}"""

    def test_order_and_operator(self):
        review = SourceReview({"queue.ts": self.SOURCE})
        chain, = review.chains
        self.assertEqual((chain.start, chain.end), (2, 7))
        self.assertTrue(chain.covered(chain.hint()))
        for wrong in ("continue", "item.next &&", "throw original"):
            self.assertFalse(chain.covered(chain.hint().replace(wrong, "")))
        self.assertFalse(chain.covered(chain.hint().replace("||", "&&")))
        self.assertFalse(chain.covered(chain.hint().replace("throw failure", "throw failure2")))
        self.assertFalse(chain.covered(chain.hint().replace("throw failure", "throw original")
                                      .replace("else ⇒ throw original", "else ⇒ throw failure")))

    def test_guard_boundaries_and_scope(self):
        review = SourceReview({"queue.ts": self.SOURCE.replace("failure", "e")
                               .replace("item.next && isBusy(e)", "ready")})
        chain, = review.chains
        self.assertFalse(chain.covered(chain.hint().replace("(ready)", "(!ready)")))
        self.assertFalse(chain.covered(chain.hint().replace("throw e", "throw e.code")))
        review.seen = {"queue.ts": set(range(1, 9))}
        review.last = "example queue.ts:1"
        self.assertFalse(review.audit())
        review.last = "queue.ts:1、8"
        self.assertFalse(review.citation_errors())

    def test_same_parameter_does_not_cross_files(self):
        review = SourceReview({"a.ts": self.SOURCE, "b.ts": self.SOURCE})
        review.seen = {"a.ts": set(range(1, 9))}
        review.last = review.chains[0].hint()
        self.assertFalse(review.audit())
        self.assertEqual([c.path for c in review._required], ["a.ts"])

    def test_nested_handler_does_not_leak_exits(self):
        review = SourceReview({"queue.js": "try {} catch (outer) { " + self.SOURCE + " }"})
        self.assertEqual([c.parameter for c in review.chains], ["failure"])
        self.assertFalse(SourceReview({"queue.ts": self.SOURCE}, index_allowed=False).chains)

    def test_omitted_branch_requires_repair(self):
        review = SourceReview({"queue.ts": self.SOURCE})
        review.seen = {"queue.ts": set(range(1, 9))}
        review.last = "queue.ts:2-7 throw failure then throw original"
        self.assertTrue(review.audit())
        review.last = review.chains[0].hint()
        self.assertFalse(review.audit())

    def test_repair_copy_and_new_results(self):
        review = SourceReview({"a.ts": "hello\n" * 100})
        def read(i):
            return review.execute(ToolCall(str(i), "read_lines", dict(path="a.ts", start=i, end=i)))
        results = [read(i) for i in (1, 10, 99)]
        messages = [dict(role="tool", tool_call_id=r.call_id, content=r.output) for r in results]
        review.committed(messages, results)
        review.last = "a.ts:1 a.ts:11"
        review.check_answer(review.audit())
        compact = review.repair_context(messages, results)
        self.assertEqual(compact[:2], messages[:2])
        self.assertNotEqual(compact[-1], messages[-1])
        self.assertEqual(messages[-1]["content"], results[-1].output)
        new = read(80)
        messages.append(dict(role="tool", tool_call_id=new.call_id, content=new.output))
        self.assertEqual(review.repair_context(messages, results + [new])[-1], messages[-1])

    def test_progress_uses_visible_lines_and_never_blocks(self):
        review = SourceReview({"a.ts": "line\n" * 500})
        results = [review.execute(ToolCall(str(i), "read_lines", dict(
            path="a.ts", start=i, end=i+99))) for i in (1, 101, 201, 301)]
        messages = [dict(role="tool", tool_call_id=r.call_id, content=r.output) for r in results]
        review.committed(messages, results)
        call = ToolCall("next", "read_lines", dict(path="a.ts", start=401, end=402))
        output = review.execute(call).output
        self.assertIn("400 行", output)
        self.assertIn("402 line", output)
        review.committed([], results)
        self.assertNotIn("400 行", review.execute(call).output)


class LanguageIndexTests(unittest.TestCase):
    def test_go_receiver_function_and_comment(self):
        review = SourceReview({"job.go": """package service
// func phantom() {}
func (q *Queue) Next() int {
    return 1
}
func tick() {}
"""})
        self.assertEqual(review.index(), "job.go 3-5:Next 6-6:tick")
        self.assertFalse(review.seen)

    def test_java_overloads_annotations_and_contract(self):
        review = SourceReview({"Log.java": """class Log {
    /** Records an event. */
    @Override
    public void record() {}
    public boolean record(int id) { return true; }
}"""})
        self.assertEqual(review.index(), "Log.java 2-4:record 5-5:record")
        review.last = "Log.java:2-4"
        self.assertTrue(review.citation_errors())

    def test_python_async_nested_and_partial_source(self):
        review = SourceReview({"x.py": "class X:\n    async def pull(self):\n        pass"})
        self.assertEqual(review.index(), "x.py 1-3:X 2-3:pull")
        partial = SourceReview({"y.py": "def observe(\n"})
        self.assertIn("1:observe", partial.index())

    def test_no_unrelated_feedback(self):
        review = SourceReview({"a.go": "package a"})
        review.last = "a.go:1"
        feedback = review.check_answer(review.audit()).stop_reason
        self.assertIn("a.go:1", feedback)
        self.assertNotIn("交互", feedback)
        self.assertNotIn("清除点", feedback)

    def test_visible_conditions_use_question_inputs(self):
        review = SourceReview({"s.py": """if enabled and mode != "OPEN":
    mode = "STOP"
if reset and mode == "OPEN":
    mode = "RUN"
"""}, question="OPEN、WAIT")
        output = review._read(dict(path="s.py", start=1, end=4))
        self.assertIn("WAIT→STOP", output)
        self.assertIn("OPEN→RUN", output)
        self.assertNotIn("WAIT→RUN", output)
        self.assertNotIn("WAIT→", review._read(dict(path="s.py", start=1, end=2)))

    def test_callback_exception_from_visible_contract(self):
        review = SourceReview({"Event.java": """/**
 * @param callback notify
 * @throws pkg.Busy if occupied
 */
void emit() {}"""})
        output = review._read(dict(path="Event.java", start=1, end=5))
        self.assertIn("调用时异常", output)
        review.seen = {"Event.java": {1, 2, 3, 4, 5}}
        review.last = "Event.java:1-5"
        self.assertTrue(review.audit())
        review.last += " Busy"
        self.assertFalse(review.audit())

    def test_go_guard_only_for_returned_lines(self):
        review = SourceReview({"q.go": "if ready && open {\n  return\n}"})
        self.assertIn("合取条件", review._read(dict(path="q.go", start=1, end=3)))
        review.seen = {"q.go": {1}}
        self.assertNotIn("合取条件", review._read(dict(path="q.go", start=1, end=3)))

    def test_derived_text_cannot_supply_new_source_lines(self):
        review = SourceReview({"a.py": r'''if ok and mode == "ON":
    mode = "OFF\n5 unseen"
if ok and mode == "OFF":
    mode = "ON"
unseen'''}, question="ON OFF")
        result = review.execute(ToolCall("r", "read_lines", dict(path="a.py", start=1, end=4)))
        review.committed([dict(role="tool", tool_call_id="r", content=result.output)], [result])
        self.assertEqual(review.seen["a.py"], {1, 2, 3, 4})

    def test_go_nested_exit_requires_complete_visible_guard(self):
        review = SourceReview({"order.go": """func ship() int {
    if ready && paid {
        if empty { return 1 }
        return 2
    }
    return 3
}"""})
        self.assertIn("第 4 行 return", review._read(dict(path="order.go", start=1, end=7)))
        review.seen = {"order.go": {3}}
        self.assertNotIn("第 4 行 return", review._read(dict(path="order.go", start=1, end=7)))

    def test_go_guard_with_else_or_fallthrough_is_not_terminal(self):
        for tail in ("work()", "return 2 } else { return 3"):
            source = "func f() int {\nif a {\nif b { return 1 }\n" + tail + "\n}\nreturn 0\n}"
            review = SourceReview({"test.go": source})
            self.assertNotIn("块尾", review._read(dict(path="test.go", start=1, end=7)))
