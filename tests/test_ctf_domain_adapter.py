from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from agent_runtime.domains.ctf import CTFModelAdapter, CTFToolExecutor
from agent_runtime.domains.ctf import PlatformVerifier, platform_decision
from agent_runtime.domains.ctf_run_adapter import harvest_flag_candidate
from agent_runtime.domains.ctf_tools import ToolBinding
from agent_runtime.contracts import (ModelRequestContext, ModelResponse, RunStatus,
                                     ToolCall, ToolResult)
from agent_runtime.engine import AgentRuntime


class CTFDomainAdapterTests(unittest.TestCase):
    def make_model(self, reply, calls, read_only_tools=frozenset({"read_file", "kb_search"})):
        return CTFModelAdapter(lambda _messages: (reply, None), lambda _text: calls,
                               read_only_tools=read_only_tools)

    def test_keeps_all_tool_calls_and_provider_ids(self):
        model = self.make_model("array", [
            {"tool": "read_file", "tool_call_id": "a", "path": "one"},
            {"tool": "kb_search", "id": "b", "query": "jwt"},
        ])
        response = model.complete([])
        self.assertEqual([call.id for call in response.tool_calls], ["a", "b"])
        self.assertEqual([call.ordinal for call in response.tool_calls], [0, 1])
        self.assertFalse(response.incomplete)

    def test_carries_provider_usage_snapshot(self):
        started = []
        usage = {"request_attempts": 3, "input_tokens": 18,
                 "output_tokens": 7, "usage_complete": True}
        model = CTFModelAdapter(
            lambda _messages: ("answer", None), lambda _text: [],
            read_only_tools=frozenset(), begin_usage=lambda: started.append(True),
            usage_snapshot=lambda: usage,
        )

        response = model.complete([])

        self.assertEqual(started, [True])
        self.assertEqual(response.request_attempts, 3)
        self.assertEqual((response.input_tokens, response.output_tokens), (18, 7))

    def test_adapter_propagates_real_cache_read_tokens_into_metrics(self):
        usage = {"request_attempts": 1, "input_tokens": 100, "output_tokens": 5,
                 "cache_read_tokens": 80, "cache_hit_rate": 0.8,
                 "usage_complete": True}
        model = CTFModelAdapter(
            lambda _messages: ("answer", None), lambda _text: [],
            read_only_tools=frozenset(), usage_snapshot=lambda: usage)

        response = model.complete([])

        self.assertEqual(response.metrics["cache_read_tokens"], 80)
        self.assertEqual(response.metrics["cache_hit_rate"], 0.8)

    def test_adapter_marks_cache_read_unavailable_instead_of_zero(self):
        usage = {"request_attempts": 1, "input_tokens": 100, "output_tokens": 5,
                 "cache_read_tokens": None, "cache_hit_rate": None,
                 "usage_complete": True}
        model = CTFModelAdapter(
            lambda _messages: ("answer", None), lambda _text: [],
            read_only_tools=frozenset(), usage_snapshot=lambda: usage)

        response = model.complete([])

        self.assertIsNone(response.metrics["cache_read_tokens"])
        self.assertIsNone(response.metrics["cache_hit_rate"])

    def test_persisted_history_keeps_the_complete_text_response(self):
        reply = "x" * 5000
        response = self.make_model(reply, []).complete([])

        self.assertEqual(response.history_items[0]["content"], reply)

    def test_contextual_call_passes_attempt_admission_to_provider(self):
        admissions = []
        received_cancel = []
        received_deadlines = []

        def complete(_messages, attempt_guard, cancel_event, deadline):
            admissions.append(attempt_guard())
            received_cancel.append(cancel_event)
            received_deadlines.append(deadline)
            return "answer", None

        model = CTFModelAdapter(complete, lambda _text: [], read_only_tools=frozenset())
        cancel_event = threading.Event()
        response = model.complete_with_context(
            [], ModelRequestContext(cancel_event, lambda: True, deadline=123.5),
        )

        self.assertEqual(admissions, [True])
        self.assertEqual(received_cancel, [cancel_event])
        self.assertEqual(received_deadlines, [123.5])
        self.assertEqual(response.request_attempts, 1)

    def test_deadline_context_can_run_without_attempt_admission(self):
        received = []

        def complete(_messages, cancel_event, deadline):
            received.extend((cancel_event, deadline))
            return "answer", None

        model = CTFModelAdapter(complete, lambda _text: [], read_only_tools=frozenset())
        cancel_event = threading.Event()
        response = model.complete_with_context(
            [], ModelRequestContext(cancel_event, None, deadline=456.0),
        )

        self.assertEqual(received, [cancel_event, 456.0])
        self.assertEqual(response.request_attempts, 1)

    def test_contextual_call_passes_output_limit_to_provider(self):
        received = []

        def complete(_messages, max_tokens):
            received.append(max_tokens)
            return "answer", None

        model = CTFModelAdapter(
            complete, lambda _text: [], read_only_tools=frozenset(), max_output_tokens=100,
        )
        response = model.complete_with_context(
            [], ModelRequestContext(threading.Event(), None, max_output_tokens=17),
        )

        self.assertEqual(received, [17])
        self.assertEqual(response.text, "answer")

    def test_ctf_adapter_preserves_cancellation_before_first_attempt(self):
        cancel_event = threading.Event()

        def complete(_messages, attempt_guard, cancel_event):
            cancel_event.set()
            return "", "[CANCELLED]"

        model = CTFModelAdapter(complete, lambda _text: [], read_only_tools=frozenset())

        class EmptyTools:
            def execute(self, _call):
                raise AssertionError("no tool should run")

        result = AgentRuntime(
            model, EmptyTools(), [], max_request_attempts=1, cancel_event=cancel_event,
        ).run()

        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(result.request_attempts, 0)

    def test_rejects_mixed_stateful_batch_before_execution(self):
        model = self.make_model("array", [
            {"tool": "read_file", "path": "one"},
            {"tool": "submit_flag", "flag": "FLAG{x}"},
        ])
        response = model.complete([])
        self.assertTrue(response.incomplete)
        self.assertTrue(model.invalid_batch)

    def test_rejects_batch_larger_than_ctf_limit(self):
        model = self.make_model("array", [
            {"tool": "read_file", "path": str(index)} for index in range(4)
        ])
        response = model.complete([])
        self.assertTrue(response.incomplete)
        self.assertIn("at most 3", model.invalid_batch_reason)

    def test_tool_results_preserve_declaration_order(self):
        messages = CTFModelAdapter.format_tool_results([
            ToolResult("a", "read_file", "first"),
            ToolResult("b", "kb_search", "second"),
        ])
        content = messages[0]["content"]
        self.assertIn("call_id=a name=read_file", content)
        self.assertIn("call_id=b name=kb_search", content)
        self.assertLess(content.index("call_id=a"), content.index("call_id=b"))

    def test_tool_results_flag_the_candidate_for_submission(self):
        messages = CTFModelAdapter.format_tool_results([
            ToolResult("a", "bash", '{"ok":true,"note":"rotation_flag=FLAG{cad5f52c}"}'),
        ])
        content = messages[0]["content"]
        self.assertIn("Flag candidate in this result: FLAG{cad5f52c}", content)
        self.assertIn("submit_flag", content)

    def test_placeholder_flags_and_submit_results_do_not_add_a_hint(self):
        placeholder = CTFModelAdapter.format_tool_results([
            ToolResult("a", "bash", "FLAG{redacted}"),
        ])[0]["content"]
        submitted = CTFModelAdapter.format_tool_results([
            ToolResult("a", "submit_flag", "correct=true FLAG{cad5f52c}"),
        ])[0]["content"]
        self.assertNotIn("Flag candidate", placeholder)
        self.assertNotIn("Flag candidate", submitted)

    def test_search_patterns_do_not_count_as_flag_candidates(self):
        content = CTFModelAdapter.format_tool_results([
            ToolResult("a", "bash", "grep -oE 'FLAG\\{[^}]+\\}' page.html"),
        ])[0]["content"]

        self.assertNotIn("Flag candidate", content)

    def test_executor_preserves_ids_and_rejects_mismatched_results(self):
        executor = CTFToolExecutor({
            "read_file": ToolBinding(
                spec=None,
                run=lambda _ctx, call, *, cancel_event=None, deadline=None:
                    "ran:" + call["path"])})
        call = ToolCall("id-1", "read_file", {"path": "one"})
        self.assertEqual(executor.execute(call), ToolResult("id-1", "read_file", "ran:one"))

        bad = CTFToolExecutor({
            "read_file": ToolBinding(
                spec=None,
                run=lambda _ctx, _call, *, cancel_event=None, deadline=None:
                    ToolResult("wrong", "read_file", "x"))})
        with self.assertRaisesRegex(ValueError, "mismatched"):
            bad.execute(call)

    def test_harvest_flag_candidate_for_static_flag_question(self):
        flag = "FLAG{a1b2c3d4e5f6}"
        task = {"questions": [{"id": "flag", "mode": "static"}]}
        self.assertEqual(
            harvest_flag_candidate(task, {}, ["tool output: " + flag]),
            ("flag", flag))
        self.assertIsNone(harvest_flag_candidate(
            task, {"flag": flag}, ["tool output: " + flag]))
        quiz = {"questions": [{"id": "q", "mode": "single_select"}]}
        self.assertIsNone(harvest_flag_candidate(quiz, {}, [flag]))

    def test_executor_forwards_cancellation_only_to_explicit_dispatch(self):
        received = []
        cancel_event = threading.Event()

        def run(_ctx, call, *, cancel_event=None, deadline=None):
            if cancel_event is not None:
                received.append((call, cancel_event))
                return "cancelled"
            return "without cancellation"

        executor = CTFToolExecutor({"bash": ToolBinding(spec=None, run=run)})
        call = ToolCall("id-2", "bash", {"command": "sleep 30"})

        self.assertEqual(executor.execute(call).output, "without cancellation")
        self.assertEqual(executor.execute_with_cancel(call, cancel_event).output, "cancelled")
        self.assertEqual(received, [({"tool": "bash", "command": "sleep 30"}, cancel_event)])


class PlatformVerifierTests(unittest.TestCase):
    def test_receipts_map_to_the_four_outcomes(self):
        accepted = PlatformVerifier(lambda _qid, _answer: {"correct": True}).verify(
            "flag", "FLAG{x}")
        self.assertEqual(accepted.status, "accepted")
        self.assertEqual(accepted.authority, "host_receipt")
        self.assertEqual(accepted.evidence_refs, ("platform-receipt:flag",))

        rejected = PlatformVerifier(
            lambda _qid, _answer: {"correct": False, "status": "wrong"}).verify(
                "flag", "FLAG{other}")
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(rejected.authority, "host_receipt")

        throttled = PlatformVerifier(lambda _qid, _answer: {
            "error": "HTTP Error 429: Too Many Requests",
            "status_code": 429}).verify("flag", "FLAG{x}")
        self.assertEqual(throttled.status, "needs_review")
        self.assertIn("429", throttled.reason)

        unknown = PlatformVerifier(lambda _qid, _answer: {
            "error": "connection reset"}).verify("flag", "FLAG{x}")
        self.assertEqual(unknown.status, "needs_review")
        self.assertIn("outcome unknown", unknown.reason)

        missing = PlatformVerifier(lambda _qid, _answer: None).verify(
            "flag", "FLAG{x}")
        self.assertEqual(missing.status, "needs_review")
        self.assertIn("no submission receipt", missing.reason)

    def test_not_started_submissions_are_not_counted_as_evidence(self):
        decision = PlatformVerifier(lambda _qid, _answer: {
            "error": "submission not started", "not_started": True}).verify(
                "flag", "FLAG{x}")
        self.assertEqual(decision.status, "not_evaluated")
        self.assertEqual(decision.evidence_refs, ())

    def test_platform_verifier_rejects_a_missing_submit_callable(self):
        with self.assertRaisesRegex(ValueError, "submit callable"):
            PlatformVerifier(None)

    def test_the_ctf_run_hands_domain_capabilities_to_the_kernel(self):
        """An unbound door degrades to empty notes, weights, and flag retention."""
        from agent_runtime.domains.ctf_run_adapter import _ctf_domain_capabilities

        capabilities = _ctf_domain_capabilities()
        self.assertEqual(type(capabilities.retained()).__name__,
                         "FlagRetainedValuePolicy")
        # The extractor is a generator; the kernel must still score its values.
        self.assertEqual(capabilities.values("found FLAG{abc12345}"),
                         ["FLAG{abc12345}"])

        with tempfile.TemporaryDirectory() as root:
            Path(root, "notes.md").write_text(
                "- target is 10.0.0.7\n", encoding="utf-8")
            Path(root, "ledger.md").write_text(
                "12:00:00 | bash | completed | values=- | cmd=curl | "
                "out=FLAG{deadbeef99}\n", encoding="utf-8")
            self.assertIn("10.0.0.7", capabilities.summary(root))
            self.assertIn("FLAG{deadbeef99}", capabilities.weights(root))


if __name__ == "__main__":
    unittest.main()
