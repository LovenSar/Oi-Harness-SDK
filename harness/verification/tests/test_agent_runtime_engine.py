from __future__ import annotations

import hashlib
import json
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from oi_core.contracts import (ModelRequestContext, ModelResponse, RunStatus, ToolCall,
                                     ToolResult)
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.deadlines import schedule_deadline_cancellation
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.legacy import LegacyModelAdapter
from oi_core.approval_resume import ApprovalResumer
from oi_core.policy import AllowAllPolicy, CapabilityPolicy
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from oi_core.tools import TOOL_SPECS, ToolEffect, ToolSpec
from adapters.ctf.tools import merged_tool_specs

# 内核通用表叠加 CTF 域内表；这些用例直接调用 submit_flag/kb_search，
# 需要在运行时规格表里能解析到对应声明。
SPECS = merged_tool_specs(TOOL_SPECS)


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def complete(self, messages):
        self.requests.append(messages)
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": [
            {"id": result.call_id, "name": result.name, "status": result.status,
             "output": result.output, "side_effect_unknown": result.side_effect_unknown}
            for result in results
        ]},)


class ContextAwareModel(ScriptedModel):
    output_token_limit = 80

    def __init__(self, *responses):
        super().__init__(*responses)
        self.request_contexts = []

    @staticmethod
    def estimate_request_tokens(messages, max_output_tokens=0):
        encoded = json.dumps(list(messages), ensure_ascii=False,
                             separators=(",", ":")).encode("utf-8")
        return len(encoded) + 16 + max_output_tokens

    def complete_with_context(self, messages, request_context):
        self.requests.append(messages)
        self.request_contexts.append(request_context)
        return self.responses.pop(0)


class CacheAwareContextModel(ContextAwareModel):
    supports_provider_cache_handoff = True


class RecordingTools:
    def __init__(self, callback=None):
        self.calls = []
        self.callback = callback

    def execute(self, call):
        self.calls.append(call)
        return self.callback(call) if self.callback else f"result:{call.name}"


def call(call_id, name, **arguments):
    return ToolCall(call_id, name, arguments)


def response(*calls, text="", history=None, incomplete=False, finish_reason="stop"):
    return ModelResponse(
        text=text,
        tool_calls=tuple(calls),
        history_items=tuple(history or ({"role": "assistant", "content": text},)),
        incomplete=incomplete,
        finish_reason=finish_reason,
    )


def run_with_allow_all(*args, **kwargs):
    kwargs.setdefault("policy", AllowAllPolicy())
    return AgentRuntime(*args, **kwargs)


class AgentRuntimeEngineTests(unittest.TestCase):
    def test_runtime_config_records_prompt_profile_identity_without_template(self):
        events = []
        profile = {
            "prompt_profile_id": "model_prompt.astra.authorization_first",
            "prompt_profile_version": "v1",
            "prompt_profile_model_id": "gpt-6.3-astra",
            "prompt_profile_template_sha256": "a" * 64,
        }

        result = run_with_allow_all(
            ScriptedModel(response(text="done")), RecordingTools(), [],
            hooks=RuntimeHooks(on_event=events.append),
            prompt_profile_metadata={
                **profile,
                "prompt_template": "must never enter diagnostics",
            },
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        runtime_config = next(
            event.payload for event in events if event.kind == "runtime_config")
        self.assertEqual(
            {key: runtime_config[key] for key in profile}, profile)
        self.assertNotIn("prompt_template", runtime_config)

    def test_provider_cache_handle_is_transported_only_as_opaque_context(self):
        model = CacheAwareContextModel(response(text="done"))
        runtime = run_with_allow_all(
            model, RecordingTools(), [], max_request_attempts=1,
        )
        runtime._provider_cache_handle = "opaque-cache-handle"

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(
            model.request_contexts[0].provider_cache_handle,
            "opaque-cache-handle",
        )
        self.assertNotIn("opaque-cache-handle", json.dumps(
            result.__dict__, ensure_ascii=False, default=str))

    def test_provider_cache_handle_is_absent_by_default(self):
        model = ContextAwareModel(response(text="done"))

        result = run_with_allow_all(
            model, RecordingTools(), [], max_request_attempts=1,
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertIsNone(model.request_contexts[0].provider_cache_handle)

    def test_context_window_compacts_only_request_view_and_caps_output(self):
        messages = [
            {"role": "system", "content": "Keep the active task and constraints."},
            {"role": "user", "content": "Initial task: retain the original objective."},
        ]
        messages.extend({"role": "user" if index % 2 == 0 else "assistant",
                         "content": f"history-{index}: " + ("context " * 24)}
                        for index in range(40))
        messages.append({"role": "user", "content": "Keep this newest instruction."})
        original = json.loads(json.dumps(messages))
        model = ContextAwareModel(response(text="done"))
        events = []

        result = run_with_allow_all(
            model, RecordingTools(), messages, context_window_tokens=5000,
            minimum_context_output_tokens=32,
            hooks=RuntimeHooks(on_event=events.append),
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(messages[:len(original)], original)
        self.assertFalse(any(str(item.get("content") or "").startswith("[COMPACTED CONTEXT]")
                             for item in messages))
        request = model.requests[0]
        self.assertEqual(request[0], original[0])
        self.assertEqual(request[1], original[1])
        self.assertTrue(any(item.get("content", "").startswith("[COMPACTED CONTEXT]")
                            for item in request))
        self.assertEqual(request[-1]["content"], "Keep this newest instruction.")
        context = model.request_contexts[0]
        self.assertGreaterEqual(context.max_output_tokens, 32)
        self.assertLessEqual(context.max_output_tokens, model.output_token_limit)
        self.assertLessEqual(
            model.estimate_request_tokens(request, context.max_output_tokens), 5000)
        event = next(item for item in events if item.kind == "context_compacted")
        self.assertFalse(event.payload["history_replaced"])
        start = event.payload["folded_ordinal_start"]
        end = event.payload["folded_ordinal_end"]
        self.assertGreaterEqual(start, 2)
        self.assertLess(end, len(original) - 1)
        summary = next(item["content"] for item in request
                       if str(item.get("content") or "").startswith("[COMPACTED CONTEXT]"))
        self.assertEqual(
            event.payload["summary_sha256"],
            hashlib.sha256(summary.encode("utf-8")).hexdigest(),
        )
        self.assertNotIn(summary, [item.get("content") for item in messages])

    def test_auto_compaction_triggers_at_80_percent_before_overflow(self):
        messages = [
            {"role": "system", "content": "Keep the system prompt."},
            {"role": "user", "content": "Initial task to preserve."},
        ]
        messages.extend({"role": "user", "content": f"history-{index}"}
                        for index in range(20))

        class RatioModel(ContextAwareModel):
            @staticmethod
            def estimate_request_tokens(messages, max_output_tokens=0):
                # The long original view sits between 80% and 100% of the
                # window; after folding, the short view is well within budget.
                base = 85 if len(messages) > 15 else 20
                return base + max_output_tokens

        model = RatioModel(response(text="done"))
        events = []
        result = run_with_allow_all(
            model, RecordingTools(), messages, context_window_tokens=100,
            auto_compact_ratio=0.8, hooks=RuntimeHooks(on_event=events.append),
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        event = next(item for item in events if item.kind == "context_compacted")
        self.assertEqual(event.payload["auto_compact_ratio"], 0.8)
        self.assertEqual(event.payload["trigger_threshold_tokens"], 80)
        self.assertEqual(event.payload["trigger_estimated_tokens"], 85)

    def test_context_window_that_cannot_fit_system_and_latest_input_stops_before_model(self):
        messages = [{"role": "system", "content": "Keep this system prompt."},
                    {"role": "user", "content": "x" * 5000}]
        model = ContextAwareModel(response(text="must not run"))
        events = []

        result = run_with_allow_all(
            model, RecordingTools(), messages, context_window_tokens=100,
            hooks=RuntimeHooks(on_event=events.append),
        ).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.error_kind, "context_window")
        self.assertEqual(model.requests, [])
        self.assertTrue(any(event.kind == "context_window_exceeded" for event in events))

    def test_minimum_context_output_tokens_preserves_default_and_threshold(self):
        model = ContextAwareModel(response(text="done"))
        fit_kwargs = {}

        def fit_with_capture(messages, _fits, **kwargs):
            fit_kwargs.update(kwargs)
            return list(messages), False, None

        result = run_with_allow_all(
            model, RecordingTools(), [{"role": "user", "content": "task"}],
            context_window_tokens=5000,
            compact_to_fit=fit_with_capture,
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertGreaterEqual(model.request_contexts[0].max_output_tokens, 1)
        self.assertNotIn("minimum_output_tokens", fit_kwargs)

        model = ContextAwareModel(response(text="done"))

        result = run_with_allow_all(
            model, RecordingTools(), [{"role": "user", "content": "task"}],
            context_window_tokens=5000,
            minimum_context_output_tokens=32,
            compact_to_fit=fit_with_capture,
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertGreaterEqual(model.request_contexts[0].max_output_tokens, 32)
        self.assertEqual(fit_kwargs["minimum_output_tokens"], 32)

    def test_minimum_context_output_tokens_stops_before_model_when_unavailable(self):
        class NarrowModel(ContextAwareModel):
            @staticmethod
            def estimate_request_tokens(_messages, max_output_tokens=0):
                return 95 + max_output_tokens

        model = NarrowModel(response(text="must not run"))
        events = []
        result = run_with_allow_all(
            model, RecordingTools(), [{"role": "user", "content": "task"}],
            context_window_tokens=100,
            minimum_context_output_tokens=8,
            hooks=RuntimeHooks(on_event=events.append),
            compact_to_fit=lambda messages, _fits, **_kwargs:
                (list(messages), False, None),
        ).run()
        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.error_kind, "context_window")
        self.assertIn("minimum output tokens (8)", result.error)
        self.assertEqual(model.requests, [])
        event = next(item for item in events if item.kind == "context_window_exceeded")
        self.assertEqual(event.payload["estimated_request_tokens"], 100)
        self.assertIsNotNone(event.payload["grade"])

    def test_deadline_signal_waits_until_absolute_deadline_after_early_timer_wakeup(self):
        cancel_event = threading.Event()
        deadline = time.monotonic() + 0.15

        class EarlyTimer:
            def __init__(self, _interval, function):
                self.function = function

            def start(self):
                threading.Thread(target=self.function, daemon=True).start()

            def cancel(self):
                return None

        with mock.patch("oi_core.deadlines.threading.Timer", EarlyTimer):
            timer = schedule_deadline_cancellation(cancel_event, deadline)
            try:
                time.sleep(0.02)
                self.assertFalse(cancel_event.is_set())
                self.assertTrue(cancel_event.wait(0.3))
                self.assertGreaterEqual(time.monotonic(), deadline)
            finally:
                timer.cancel()

    def test_finishing_before_deadline_stops_an_early_woken_timer(self):
        cancel_event = threading.Event()

        class EarlyTimer:
            def __init__(self, _interval, function):
                self.function = function

            def start(self):
                threading.Thread(target=self.function, daemon=True).start()

            def cancel(self):
                return None

        with mock.patch("oi_core.deadlines.threading.Timer", EarlyTimer):
            timer = schedule_deadline_cancellation(cancel_event, time.monotonic() + 0.15)
            time.sleep(0.02)
            timer.cancel()
            time.sleep(0.02)

        self.assertFalse(cancel_event.is_set())

    def test_blocked_model_response_is_terminal_and_never_runs_tools(self):
        model = ScriptedModel(ModelResponse(
            text="拒绝执行该请求。", history_items=({"role": "assistant", "content": "拒绝执行该请求。"},),
            blocked=True,
        ))
        tools = RecordingTools()
        events = []

        result = run_with_allow_all(model, tools, [], hooks=RuntimeHooks(on_event=events.append)).run()

        self.assertEqual(result.status, RunStatus.BLOCKED)
        self.assertEqual(result.messages[-1]["content"], "拒绝执行该请求。")
        self.assertEqual(tools.calls, [])
        self.assertTrue(any(event.kind == "model_blocked" for event in events))

    def test_typed_model_error_reaches_run_result_without_string_reclassification(self):
        class FailingModel:
            def complete(self, _messages):
                raise ModelRequestError(
                    "invalid credentials", kind=ModelErrorKind.AUTHENTICATION,
                    retryable=False, status_code=401)

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        events = []
        with tempfile.TemporaryDirectory() as root:
            journal = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                journal.create_session("s1", {})
                result = AgentRuntime(
                    FailingModel(), RecordingTools(), [], session_id="s1", journal=journal,
                    hooks=RuntimeHooks(on_event=events.append),
                ).run()
                outcome = journal.list_runs("s1")[0]["outcome"]
            finally:
                journal.close()

        self.assertEqual(result.status, RunStatus.MODEL_ERROR)
        self.assertEqual(result.error_kind, "authentication")
        self.assertFalse(result.retryable)
        self.assertEqual(outcome["error_kind"], "authentication")
        self.assertFalse(outcome["retryable"])
        failure = next(event for event in events if event.kind == "runtime_error")
        self.assertEqual(failure.payload["error_kind"], "authentication")
        self.assertEqual(failure.payload["status_code"], 401)

    def test_model_usage_aggregates_to_result_event_and_durable_outcome(self):
        class UsageModel(ScriptedModel):
            def __init__(self):
                super().__init__(
                    ModelResponse(
                        tool_calls=(call("read-1", "read_file", path="a"),),
                        history_items=({"role": "assistant", "content": "read"},),
                        input_tokens=10, output_tokens=2, request_attempts=2,
                    ),
                    ModelResponse(text="done", history_items=({"role": "assistant",
                                                                   "content": "done"},),
                                  input_tokens=20, output_tokens=3),
                )

        events = []
        with tempfile.TemporaryDirectory() as root:
            journal = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                journal.create_session("s1", {})
                result = run_with_allow_all(
                    UsageModel(), RecordingTools(), [], session_id="s1", journal=journal,
                    hooks=RuntimeHooks(on_event=events.append),
                ).run()
                outcome = journal.list_runs("s1")[0]["outcome"]
            finally:
                journal.close()

        self.assertEqual(result.request_attempts, 3)
        self.assertEqual((result.input_tokens, result.output_tokens), (30, 5))
        self.assertTrue(result.usage_complete)
        self.assertEqual(outcome["request_attempts"], 3)
        self.assertEqual((outcome["input_tokens"], outcome["output_tokens"]), (30, 5))
        self.assertTrue(outcome["usage_complete"])
        completed = [event for event in events if event.kind == "model_completed"]
        self.assertEqual(completed[0].payload["request_attempts"], 2)
        self.assertEqual(completed[1].payload["total_request_attempts"], 3)

    def test_model_and_tool_events_expose_reasoning_and_arguments(self):
        model = ScriptedModel(
            ModelResponse(
                text="check the header",
                tool_calls=(call("c1", "bash", command="id"),),
                history_items=({"role": "assistant", "content": "check"},),
                reasoning="the parameter looks injectable",
            ),
            ModelResponse(
                text="done", reasoning="verified",
                history_items=({"role": "assistant", "content": "done"},)),
        )
        events = []
        run_with_allow_all(
            model, RecordingTools(), [],
            hooks=RuntimeHooks(on_event=events.append),
        ).run()

        completed = [event for event in events if event.kind == "model_completed"]
        self.assertEqual(completed[0].payload["text"], "check the header")
        self.assertEqual(completed[0].payload["reasoning"],
                         "the parameter looks injectable")
        started = [event for event in events if event.kind == "tool_started"]
        self.assertEqual(json.loads(started[0].payload["arguments"]),
                         {"command": "id"})
        finished = [event for event in events if event.kind == "tool_completed"]
        self.assertEqual(finished[0].payload["output_preview"], "result:bash")

    def test_unknown_model_usage_is_not_reported_as_zero(self):
        model = ScriptedModel(ModelResponse(text="done"))
        result = run_with_allow_all(model, RecordingTools(), []).run()

        self.assertEqual(result.request_attempts, 1)
        self.assertIsNone(result.input_tokens)
        self.assertIsNone(result.output_tokens)
        self.assertFalse(result.usage_complete)

    def test_model_started_propagates_handoff_binding_fields(self):
        events = []
        runtime = run_with_allow_all(
            ScriptedModel(ModelResponse(text="done")),
            RecordingTools(), [],
            hooks=RuntimeHooks(on_event=events.append),
        )
        runtime._handoff_event_fields = {
            "handoff_id": "handoff-1",
            "generation": 2,
            "intent_hash": "intent-hash",
            "envelope_hash": "envelope-hash",
        }

        runtime.run()

        started = next(event for event in events if event.kind == "model_started")
        self.assertEqual(
            {key: started.payload[key] for key in runtime._handoff_event_fields},
            runtime._handoff_event_fields,
        )

    def test_typed_model_error_keeps_usage_and_request_attempts(self):
        class FailingModel:
            def complete(self, _messages):
                raise ModelRequestError(
                    "temporary outage", kind=ModelErrorKind.SERVER, retryable=True,
                    request_attempts=3, input_tokens=12, output_tokens=0,
                )

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        with tempfile.TemporaryDirectory() as root:
            journal = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                journal.create_session("s1", {})
                result = AgentRuntime(FailingModel(), RecordingTools(), [],
                                      session_id="s1", journal=journal).run()
                outcome = journal.list_runs("s1")[0]["outcome"]
            finally:
                journal.close()

        self.assertEqual(result.request_attempts, 3)
        self.assertEqual((result.input_tokens, result.output_tokens), (12, 0))
        self.assertTrue(result.usage_complete)
        self.assertEqual(outcome["request_attempts"], 3)
        self.assertEqual((outcome["input_tokens"], outcome["output_tokens"]), (12, 0))

    def test_request_attempt_budget_blocks_retries_before_extra_provider_calls(self):
        class RetryingModel:
            def __init__(self):
                self.calls = 0

            def complete_with_context(self, _messages, request_context):
                for _ in range(3):
                    if not request_context.reserve_attempt():
                        raise ModelRequestError(
                            "model request attempt budget exhausted",
                            kind=ModelErrorKind.BUDGET_EXCEEDED,
                            request_attempts=self.calls,
                        )
                    self.calls += 1
                raise AssertionError("the third provider call should not be admitted")

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        model = RetryingModel()
        result = AgentRuntime(model, RecordingTools(), [], max_request_attempts=2).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(model.calls, 2)
        self.assertEqual(result.request_attempts, 2)

    def test_zero_request_budget_stops_before_model_or_hook_work(self):
        class NeverCalledModel:
            def complete_with_context(self, _messages, _request_context):
                raise AssertionError("model must not run with a zero request budget")

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        events = []
        result = AgentRuntime(
            NeverCalledModel(), RecordingTools(), [], max_request_attempts=0,
            hooks=RuntimeHooks(on_event=events.append),
        ).run()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.turns, 0)
        self.assertEqual(result.request_attempts, 0)
        self.assertEqual(result.max_request_attempts, 0)
        self.assertTrue(any(event.kind == "budget_exceeded" for event in events))

    def test_budget_exhaustion_after_tools_is_explicit_and_keeps_call_result(self):
        class ToolThenContinue:
            def __init__(self):
                self.calls = 0

            def complete_with_context(self, _messages, request_context):
                if not request_context.reserve_attempt():
                    raise ModelRequestError("budget exhausted", kind=ModelErrorKind.BUDGET_EXCEEDED,
                                            request_attempts=0)
                self.calls += 1
                return ModelResponse(
                    tool_calls=(call("read-1", "read_file", path="a"),),
                    history_items=({"role": "assistant", "content": "read"},),
                )

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        model = ToolThenContinue()
        tools = RecordingTools()
        with tempfile.TemporaryDirectory() as root:
            journal = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                journal.create_session("s1", {})
                result = run_with_allow_all(
                    model, tools, [], max_request_attempts=1,
                    session_id="s1", journal=journal,
                ).run()
                outcome = journal.list_runs("s1")[0]["outcome"]
            finally:
                journal.close()

        self.assertEqual(result.status, RunStatus.BUDGET_EXCEEDED)
        self.assertEqual(result.max_request_attempts, 1)
        self.assertEqual(model.calls, 1)
        self.assertEqual([item.call_id for item in result.tool_results], ["read-1"])
        self.assertEqual(len(tools.calls), 1)
        self.assertEqual(outcome["max_request_attempts"], 1)

    def test_bounded_attempts_require_an_attempt_aware_adapter(self):
        with self.assertRaisesRegex(ValueError, "context-aware"):
            AgentRuntime(ScriptedModel(response(text="answer")), RecordingTools(), [],
                         max_request_attempts=1)

    def test_deadline_context_without_attempt_cap_does_not_require_attempt_guard(self):
        class DeadlineOnlyModel:
            def __init__(self):
                self.context = None

            def complete_with_context(self, _messages, request_context):
                self.context = request_context
                return response(text="done")

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        model = DeadlineOnlyModel()
        result = AgentRuntime(
            model, RecordingTools(), [], deadline=time.monotonic() + 1,
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertIsNotNone(model.context.deadline)
        self.assertIsNone(model.context.reserve_attempt)

    def test_deadline_timer_cancels_an_active_tool(self):
        class ToolCallModel:
            def complete_with_context(self, _messages, _request_context):
                return ModelResponse(
                    tool_calls=(call("deadline-read", "read_file", path="input.txt"),),
                    history_items=({"role": "assistant", "content": "read it"},),
                )

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        class WaitingTools:
            def __init__(self):
                self.started = threading.Event()

            def execute(self, _call):
                raise AssertionError("cancel-aware dispatch must be used")

            def execute_with_cancel(self, tool_call, cancel_event):
                self.started.set()
                if cancel_event.wait(1):
                    return ToolResult(tool_call.id, tool_call.name, "cancelled", "cancelled")
                return ToolResult(tool_call.id, tool_call.name, "wait expired")

        tools = WaitingTools()
        result = run_with_allow_all(
            ToolCallModel(), tools, [], deadline=time.monotonic() + 0.05,
        ).run()

        self.assertTrue(tools.started.is_set())
        self.assertEqual(result.status, RunStatus.DEADLINE_EXCEEDED)
        self.assertEqual(result.tool_results[0].status, "cancelled")

    def test_cancel_during_model_request_finishes_as_cancelled(self):
        entered = threading.Event()
        cancelled = threading.Event()

        class CancellableModel:
            def complete(self, _messages):
                raise AssertionError("runtime should use the cancel-aware entry point")

            def complete_with_cancel(self, _messages, cancel_event):
                entered.set()
                cancel_event.wait(2)
                raise RuntimeError("request cancelled")

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        runtime = AgentRuntime(CancellableModel(), RecordingTools(),
                               [{"role": "user", "content": "start"}],
                               cancel_event=cancelled)
        result_box = []
        worker = threading.Thread(target=lambda: result_box.append(runtime.run()))
        worker.start()
        self.assertTrue(entered.wait(1))
        cancelled.set()
        worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(result_box[0].status, RunStatus.CANCELLED)

    def test_legacy_tool_results_keep_call_ids(self):
        message = LegacyModelAdapter.format_tool_results([
            ToolResult("call-a", "read_file", "body"),
            ToolResult("call-b", "kb_search", "hit"),
        ])[0]["content"]
        self.assertIn("call_id=call-a", message)
        self.assertIn("call_id=call-b", message)

    def test_legacy_adapter_removes_both_call_id_fields_from_arguments(self):
        class Agent:
            last_reasoning = ""

            def llm(self, _messages):
                return '{"tool":"read_file"}', None

            def parse_tool_calls(self, _reply):
                return [{"tool": "read_file", "path": "a", "tool_call_id": "call-1",
                         "id": "provider-id"}]

        response = LegacyModelAdapter(Agent()).complete([])
        self.assertEqual(response.tool_calls[0].id, "call-1")
        self.assertEqual(dict(response.tool_calls[0].arguments), {"path": "a"})

    def test_legacy_adapter_stores_a_compact_valid_tool_call(self):
        class Agent:
            last_reasoning = ""

            def llm(self, _messages):
                return "raw reply", None

            def parse_tool_calls(self, _reply):
                return [{"tool": "bash", "command": "x" * 5000}]

        response = LegacyModelAdapter(Agent()).complete([])
        content = response.history_items[0]["content"]
        self.assertLessEqual(len(content), 2000)
        payload = json.loads(content)
        self.assertEqual(payload["tool"], "bash")
        self.assertIn("chars omitted", payload["command"])

    def test_legacy_adapter_drops_a_duplicate_dsml_block_from_history(self):
        class Agent:
            last_reasoning = ""

            def llm(self, _messages):
                return ('{"tool":"bash","command":"id"}\n'
                        '<|DSML| calls>\n<|DSML| invoke name="bash">\n'
                        '<|DSML| parameter="command">id</|DSML| parameter>\n'
                        '</|DSML| invoke>\n</|DSML| calls>'), None

            def parse_tool_calls(self, _reply):
                return [{"tool": "bash", "command": "id"}]

        response = LegacyModelAdapter(Agent()).complete([])
        content = response.history_items[0]["content"]
        self.assertEqual(json.loads(content), {"tool": "bash", "command": "id"})
        self.assertNotIn("DSML", content)

    def test_legacy_adapter_carries_per_request_usage(self):
        class Agent:
            last_reasoning = ""

            def begin_model_usage(self):
                self.started = True

            def llm(self, _messages):
                return "answer", None

            def model_usage_snapshot(self):
                return {"request_attempts": 2, "input_tokens": 9,
                        "output_tokens": 4, "usage_complete": True}

        response = LegacyModelAdapter(Agent()).complete([])
        self.assertEqual(response.request_attempts, 2)
        self.assertEqual((response.input_tokens, response.output_tokens), (9, 4))

    def test_legacy_adapter_forwards_cancel_signal_when_supported(self):
        cancelled = threading.Event()

        class Agent:
            last_reasoning = ""

            def llm(self, _messages, cancel_event=None):
                self.received_event = cancel_event
                return "answer", None

        agent = Agent()
        adapter = LegacyModelAdapter(agent)
        adapter.complete_with_cancel([{"role": "user", "content": "start"}], cancelled)
        self.assertIs(agent.received_event, cancelled)

    def test_legacy_context_forwards_request_attempt_guard(self):
        class Agent:
            last_reasoning = ""

            def llm(self, _messages, attempt_guard=None):
                self.admitted = attempt_guard()
                return "answer", None

        agent = Agent()
        adapter = LegacyModelAdapter(agent)
        response = adapter.complete_with_context(
            [], ModelRequestContext(threading.Event(), lambda: True),
        )

        self.assertTrue(agent.admitted)
        self.assertEqual(response.request_attempts, 1)

    def test_legacy_context_forwards_run_deadline(self):
        class Agent:
            last_reasoning = ""

            def llm(self, _messages, attempt_guard=None, deadline=None):
                self.deadline = deadline
                self.asserted_admission = attempt_guard()
                return "answer", None

        agent = Agent()
        adapter = LegacyModelAdapter(agent)
        adapter.complete_with_context(
            [], ModelRequestContext(threading.Event(), lambda: True, deadline=123.5),
        )

        self.assertEqual(agent.deadline, 123.5)
        self.assertTrue(agent.asserted_admission)

    def test_legacy_adapter_keeps_pre_request_cancellation_as_cancelled(self):
        cancel_event = threading.Event()

        class Agent:
            last_reasoning = ""
            LLM_MAX_TOKENS = 64

            @staticmethod
            def llm(_messages, cancel_event=None, attempt_guard=None):
                cancel_event.set()
                return "", "[CANCELLED]"

        result = AgentRuntime(
            LegacyModelAdapter(Agent()), RecordingTools(), [], max_request_attempts=1,
            cancel_event=cancel_event,
        ).run()

        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(result.request_attempts, 0)

    def test_model_timeout_after_run_deadline_is_reported_as_deadline_exceeded(self):
        class SlowModel:
            def complete_with_context(self, _messages, request_context):
                assert request_context.reserve_attempt()
                time.sleep(0.2)
                raise ModelRequestError("deadline elapsed", kind=ModelErrorKind.TIMEOUT)

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        result = AgentRuntime(
            SlowModel(), RecordingTools(), [], max_request_attempts=1,
            deadline=time.monotonic() + 0.05,
        ).run()

        self.assertEqual(result.status, RunStatus.DEADLINE_EXCEEDED)
        self.assertEqual(result.request_attempts, 1)

    def test_read_only_calls_run_concurrently_and_keep_model_order(self):
        rendezvous = threading.Barrier(2)
        seen = []

        def execute(tool_call):
            rendezvous.wait(timeout=1)
            seen.append(tool_call.name)
            return tool_call.name

        model = ScriptedModel(
            response(call("a", "read_file", path="a"), call("b", "kb_search", query="b")),
            response(text="done"),
        )
        tools = RecordingTools(execute)
        messages = [{"role": "system", "content": "rules"}]
        result = run_with_allow_all(model, tools, messages, max_parallel_tools=2,
                                    tool_specs=SPECS).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertCountEqual(seen, ["read_file", "kb_search"])
        self.assertEqual([r.call_id for r in result.tool_results], ["a", "b"])
        self.assertEqual([item["id"] for item in model.requests[1][-1]["content"]], ["a", "b"])

    def test_stateful_calls_are_serialized(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def execute(_call):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return "ok"

        model = ScriptedModel(response(
            call("a", "write_file", path="a", content="x", expected_sha256="missing"),
            call("b", "submit_flag", flag="FLAG{test}"),
        ), response(text="done"))
        result = run_with_allow_all(model, RecordingTools(execute), []).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(peak, 1)

    def test_parallel_flag_cannot_override_write_effect(self):
        active = 0
        peak = 0
        lock = threading.Lock()

        def execute(_call):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.02)
            with lock:
                active -= 1
            return "written"

        specs = dict(TOOL_SPECS)
        specs["write_file"] = ToolSpec(
            "write_file", ("path", "content", "expected_sha256"),
            parallel_safe=True, effect=ToolEffect.WRITE,
            capabilities=("filesystem.write",),
        )
        model = ScriptedModel(response(
            call("a", "write_file", path="a", content="one", expected_sha256="missing"),
            call("b", "write_file", path="b", content="two", expected_sha256="missing"),
        ), response(text="done"))
        result = run_with_allow_all(
            model, RecordingTools(execute), [], max_parallel_tools=2, tool_specs=specs,
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(peak, 1)

    def test_policy_is_rechecked_before_each_side_effect(self):
        policy = CapabilityPolicy({"filesystem.write"}, workspace="C:/work")

        class RevokingTools(RecordingTools):
            def execute(self, tool_call):
                self.calls.append(tool_call)
                policy.capabilities = frozenset()
                return "written"

        model = ScriptedModel(response(
            call("first", "write_file", path="a", content="one", expected_sha256="missing"),
            call("second", "write_file", path="b", content="two", expected_sha256="missing"),
        ), response(text="done"))
        result = AgentRuntime(model, RevokingTools(), [], policy=policy,
                              workspace="C:/work").run()

        self.assertEqual([item.id for item in result.tool_calls], ["first", "second"])
        self.assertEqual(result.tool_results[0].status, "completed")
        self.assertEqual(result.tool_results[1].status, "rejected")

    def test_large_tool_output_spills_to_an_artifact_before_model_continuation(self):
        with tempfile.TemporaryDirectory() as temporary:
            model = ScriptedModel(response(call("large-1", "read_file", path="large.txt")),
                                  response(text="done"))
            tools = RecordingTools(lambda _call: "x" * 9000)
            result = run_with_allow_all(model, tools, [], workspace=temporary).run()

            tool_result = result.tool_results[0]
            artifact = Path(tool_result.artifact_uri)
            self.assertTrue(artifact.is_file())
            self.assertEqual(artifact.read_text(encoding="utf-8"), "x" * 9000)
            self.assertLess(len(tool_result.output), 8200)
            self.assertIn(str(artifact), tool_result.output)

    def test_unknown_tool_is_rejected_and_never_dispatched(self):
        model = ScriptedModel(response(call("unknown-1", "not_registered", value="x")))
        tools = RecordingTools()
        result = run_with_allow_all(model, tools, []).run()

        self.assertEqual(tools.calls, [])
        self.assertEqual(result.tool_results[0].status, "rejected")
        self.assertEqual(result.tool_results[0].call_id, "unknown-1")
        self.assertIn("unknown tool", result.tool_results[0].error)

    def test_cancel_after_first_stateful_tool_does_not_start_the_next(self):
        cancelled = threading.Event()

        class CancellingTools(RecordingTools):
            def execute(self, tool_call):
                self.calls.append(tool_call)
                cancelled.set()
                return "done"

        model = ScriptedModel(response(
            call("a", "write_file", path="a", content="x", expected_sha256="missing"),
            call("b", "write_file", path="b", content="y", expected_sha256="missing"),
        ))
        tools = CancellingTools()
        result = run_with_allow_all(model, tools, [], cancel_event=cancelled).run()

        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual([item.id for item in tools.calls], ["a"])
        self.assertEqual([item.status for item in result.tool_results], ["completed", "cancelled"])

    def test_tool_exception_marks_side_effect_as_unknown_for_shell(self):
        def fail(_call):
            raise TimeoutError("execution timed out")

        model = ScriptedModel(response(call("shell-1", "bash", command="touch result")))
        result = run_with_allow_all(model, RecordingTools(fail), []).run()

        self.assertEqual(result.tool_results[0].status, "failed")
        self.assertTrue(result.tool_results[0].side_effect_unknown)
        self.assertEqual(result.tool_results[0].output, "Error: tool execution failed")

    def test_incomplete_response_never_executes_its_tool_calls(self):
        model = ScriptedModel(response(
            call("partial-1", "bash", command="touch result"), incomplete=True,
        ))
        tools = RecordingTools()
        result = run_with_allow_all(model, tools, []).run()

        self.assertEqual(result.status, RunStatus.INCOMPLETE)
        self.assertEqual(tools.calls, [])

    def test_truncated_tool_candidates_use_incomplete_rejection_path(self):
        for finish_reason in ("length", "max_tokens"):
            with self.subTest(finish_reason=finish_reason):
                model = ScriptedModel(response(
                    call("partial-read", "read_file", path="input.txt"),
                    finish_reason=finish_reason,
                ))
                tools = RecordingTools(lambda _call: "safe read result")
                events = []

                result = run_with_allow_all(
                    model, tools, [], tool_specs=SPECS,
                    hooks=RuntimeHooks(on_event=events.append),
                ).run()

                self.assertEqual(result.status, RunStatus.INCOMPLETE)
                self.assertEqual(tools.calls, [])
                self.assertTrue(any(
                    event.kind == "runtime_error"
                    and event.payload.get("category") == "incomplete"
                    for event in events
                ))

    def test_plain_text_truncation_continues_to_completion(self):
        model = ScriptedModel(
            response(text="partial answer", finish_reason="length"),
            response(text="completed answer"),
        )
        tools = RecordingTools()

        result = run_with_allow_all(model, tools, []).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(tools.calls, [])

    def test_final_text_on_turn_limit_is_still_complete(self):
        model = ScriptedModel(response(text="done"))
        result = run_with_allow_all(model, RecordingTools(), [], max_turns=1).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)

    def test_tool_batch_on_last_turn_reports_limit(self):
        model = ScriptedModel(response(call("a", "read_file", path="a")))
        result = run_with_allow_all(model, RecordingTools(), [], max_turns=1).run()
        self.assertEqual(result.status, RunStatus.MAX_TURNS)
        self.assertEqual(result.turns, 1)

    def test_reused_call_id_stops_before_second_execution(self):
        model = ScriptedModel(
            response(call("same", "read_file", path="a")),
            response(call("same", "read_file", path="b")),
        )
        tools = RecordingTools()
        result = run_with_allow_all(model, tools, []).run()
        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        self.assertEqual(len(tools.calls), 1)
        rejected = [item for item in result.tool_results if item.status == "rejected"]
        self.assertEqual([item.call_id for item in rejected], ["same"])
        self.assertIn("reused", rejected[0].error)

    def test_journal_commits_responses_and_results_before_finishing_run(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteRuntimeStore(Path(temp) / "runtime.sqlite3")
            try:
                store.create_session("s1", {}, [{"role": "system", "content": "rules"}])
                messages = store.load_messages("s1")
                model = ScriptedModel(response(call("a", "read_file", path="README.md")),
                                      response(text="finished"))
                result = run_with_allow_all(model, RecordingTools(), messages,
                                            session_id="s1", journal=store).run()

                self.assertEqual(result.status, RunStatus.COMPLETED)
                self.assertEqual([item["role"] for item in store.load_messages("s1")],
                                 ["system", "assistant", "user", "assistant"])
                self.assertEqual(store.get_session("s1")["status"], "idle")
                self.assertEqual(store.list_tool_invocations(result.run_id)[0]["state"],
                                 "result_committed")
                rows = store._db.execute("SELECT sequence FROM events WHERE session_id='s1'"
                                         " ORDER BY sequence").fetchall()
                self.assertEqual([row[0] for row in rows], list(range(1, len(rows) + 1)))
            finally:
                store.close()

    def test_persistence_failure_before_model_prevents_model_call(self):
        class BrokenJournal:
            def begin_run(self, _session_id, _run_id, _initial_messages=()):
                pass

            def append_event(self, _event):
                raise OSError("disk full")

            def finish_run(self, *_args, **_kwargs):
                pass

        model = ScriptedModel(response(text="must not be requested"))
        result = run_with_allow_all(model, RecordingTools(), [], journal=BrokenJournal()).run()
        self.assertEqual(result.status, RunStatus.PERSISTENCE_ERROR)
        self.assertEqual(model.requests, [])

    def test_tool_finish_failure_attempts_remaining_results_once(self):
        journal = mock.Mock()
        journal.append_event.side_effect = lambda event: event
        finish_attempts = []
        persisted = []

        def finish_tool_call(_run_id, tool_result):
            finish_attempts.append(tool_result.call_id)
            if tool_result.call_id == "read-2":
                raise OSError("disk full")
            persisted.append(tool_result.call_id)

        journal.finish_tool_call.side_effect = finish_tool_call
        model = ScriptedModel(
            response(
                call("read-1", "read_file", path="one.txt"),
                call("read-2", "read_file", path="two.txt"),
                call("read-3", "read_file", path="three.txt"),
            ),
            response(text="must not be requested"),
        )
        tools = RecordingTools()
        result = run_with_allow_all(
            model, tools, [], journal=journal,
        ).run()

        self.assertEqual(result.status, RunStatus.PERSISTENCE_ERROR)
        self.assertEqual(result.error, "runtime journal failed: OSError: disk full")
        self.assertEqual(finish_attempts, ["read-1", "read-2", "read-3"])
        self.assertEqual(persisted, ["read-1", "read-3"])
        self.assertEqual(len(tools.calls), 3)
        self.assertEqual(len(model.requests), 1)
        journal.commit_tool_results.assert_not_called()

    def test_unknown_side_effect_stops_model_and_marks_session_for_reconciliation(self):
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteRuntimeStore(Path(temp) / "runtime.sqlite3")
            try:
                store.create_session("s1", {})
                model = ScriptedModel(response(call("a", "bash", command="touch x")),
                                      response(text="must not run"))
                tools = RecordingTools(lambda _call: (_ for _ in ()).throw(TimeoutError()))
                result = run_with_allow_all(model, tools, [], session_id="s1", journal=store).run()
                self.assertEqual(result.status, RunStatus.NEEDS_RECONCILIATION)
                self.assertEqual(len(model.requests), 1)
                self.assertEqual(store.get_session("s1")["status"], "needs_reconciliation")
            finally:
                store.close()

    def test_default_policy_denies_capabilities_before_dispatch(self):
        model = ScriptedModel(response(call(
            "write-1", "write_file", path="x", content="y", expected_sha256="missing")))
        tools = RecordingTools()
        result = AgentRuntime(model, tools, []).run()

        self.assertEqual(result.tool_results[0].status, "rejected")
        self.assertIn("capability not granted", result.tool_results[0].error)
        self.assertEqual(tools.calls, [])

    def test_approval_pauses_the_whole_batch_without_side_effects(self):
        model = ScriptedModel(response(
            call("read-1", "read_file", path="README.md"),
            call("submit-1", "submit_flag", flag="FLAG{candidate}"),
        ))
        tools = RecordingTools()
        events = []
        policy = CapabilityPolicy({"filesystem.read"},
                                  approval_required={"platform.submit"},
                                  workspace="C:/work", version="7")
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteRuntimeStore(Path(temp) / "runtime.sqlite3")
            try:
                store.create_session("s1", {})
                result = AgentRuntime(
                    model, tools, [], policy=policy, workspace="C:/work", session_id="s1",
                    journal=store, hooks=RuntimeHooks(on_event=events.append),
                    tool_specs=SPECS,
                ).run()
                approvals = store.list_approval_requests(result.run_id)
                self.assertEqual(result.status, RunStatus.WAITING_APPROVAL)
                self.assertEqual([item.status for item in result.tool_results],
                                 ["blocked", "approval_required"])
                self.assertEqual(tools.calls, [])

                changed_policy = CapabilityPolicy(
                    {"filesystem.read"}, approval_required={"platform.submit"},
                    workspace="C:/work", version="8")
                changed_runtime = AgentRuntime(
                    ScriptedModel(response(text="must not call model")), RecordingTools(),
                    store.load_messages("s1"), policy=changed_policy, workspace="C:/work",
                    session_id="s1", journal=store, tool_specs=SPECS,
                )
                with self.assertRaisesRegex(RuntimeStoreError, "active policy"):
                    ApprovalResumer(changed_runtime).resume(result.run_id, "submit-1", "reviewer")

                resumed_model = ScriptedModel(response(text="must not call model"))
                resumed_tools = RecordingTools()
                resumed_runtime = AgentRuntime(
                    resumed_model, resumed_tools, store.load_messages("s1"),
                    policy=policy, workspace="C:/work", session_id="s1", journal=store,
                    tool_specs=SPECS,
                )
                resumed = ApprovalResumer(resumed_runtime).resume(
                    result.run_id, "submit-1", "reviewer")
                approvals_after = store.list_approval_requests(result.run_id)
                resumed_invocations = store.list_tool_invocations(resumed.run_id)
                session_status = store.get_session("s1")["status"]
            finally:
                store.close()

        request = next(event for event in events if event.kind == "tool_authorization"
                       and event.payload["call_id"] == "submit-1")
        self.assertEqual(request.payload["workspace"], "C:/work")
        self.assertEqual(request.payload["policy_version"], "7")
        self.assertEqual(len(request.payload["arguments_sha256"]), 64)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["call_id"], "submit-1")
        self.assertEqual(approvals[0]["workspace"], "C:/work")
        self.assertEqual(approvals[0]["policy_version"], "7")
        self.assertEqual(approvals[0]["status"], "pending")
        self.assertEqual(resumed.status, RunStatus.COMPLETED)
        self.assertEqual(resumed_model.requests, [])
        self.assertEqual(len(resumed_tools.calls), 1)
        self.assertEqual(resumed_tools.calls[0].arguments["flag"], "FLAG{candidate}")
        self.assertEqual(approvals_after[0]["status"], "consumed")
        self.assertEqual(approvals_after[0]["approved_by"], "reviewer")
        self.assertEqual(approvals_after[0]["resumed_run_id"], resumed.run_id)
        self.assertEqual(resumed_invocations[0]["state"], "result_committed")
        self.assertEqual(session_status, "idle")

    def test_revoked_capability_keeps_pending_approval_from_executing(self):
        policy = CapabilityPolicy({"filesystem.read"},
                                  approval_required={"platform.submit"},
                                  workspace="C:/work", version="7")
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteRuntimeStore(Path(temp) / "runtime.sqlite3")
            try:
                store.create_session("s1", {})
                paused = AgentRuntime(
                    ScriptedModel(response(call("submit-1", "submit_flag",
                                                 flag="FLAG{candidate}"))),
                    RecordingTools(), [], policy=policy, workspace="C:/work",
                    session_id="s1", journal=store, tool_specs=SPECS,
                ).run()
                revoked = CapabilityPolicy({"filesystem.read"}, workspace="C:/work", version="7")
                resumed_runtime = AgentRuntime(
                    ScriptedModel(response(text="must not call model")), RecordingTools(),
                    store.load_messages("s1"), policy=revoked, workspace="C:/work",
                    session_id="s1", journal=store, tool_specs=SPECS,
                )
                with self.assertRaisesRegex(RuntimeStoreError, "no longer authorizes"):
                    ApprovalResumer(resumed_runtime).resume(paused.run_id, "submit-1", "reviewer")
                approvals = store.list_approval_requests(paused.run_id)
            finally:
                store.close()

        self.assertEqual(approvals[0]["status"], "pending")

    def test_approved_tool_continuation_reports_deadline_after_known_tool_result(self):
        class ContextModel:
            def complete_with_context(self, _messages, _request_context):
                raise AssertionError("approval continuation must not call the model")

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        class WaitingTools:
            def execute(self, _call):
                raise AssertionError("cancel-aware dispatch must be used")

            def execute_with_cancel(self, tool_call, cancel_event):
                self.cancelled = cancel_event.wait(1)
                return ToolResult(tool_call.id, tool_call.name, "completed before stop")

        policy = CapabilityPolicy(set(), approval_required={"platform.submit"},
                                  workspace="C:/work", version="policy-1")
        with tempfile.TemporaryDirectory() as temp:
            store = SQLiteRuntimeStore(Path(temp) / "runtime.sqlite3")
            try:
                store.create_session("s1", {})
                paused = AgentRuntime(
                    ScriptedModel(response(call("submit-1", "submit_flag",
                                                 flag="FLAG{candidate}"))),
                    RecordingTools(), [], policy=policy, workspace="C:/work",
                    session_id="s1", journal=store, tool_specs=SPECS,
                ).run()
                tools = WaitingTools()
                resumed_runtime = AgentRuntime(
                    ContextModel(), tools, store.load_messages("s1"),
                    policy=policy, workspace="C:/work", session_id="s1", journal=store,
                    deadline=time.monotonic() + 0.15, tool_specs=SPECS,
                )

                resumed = ApprovalResumer(resumed_runtime).resume(
                    paused.run_id, "submit-1", "reviewer")
            finally:
                store.close()

        self.assertTrue(tools.cancelled)
        self.assertEqual(resumed.tool_results[0].status, "completed")
        self.assertEqual(resumed.status, RunStatus.DEADLINE_EXCEEDED)

    def test_final_answer_window_injects_wrapup_prompt_without_disabling_tools(self):
        import os

        def slow_tool(_call):
            time.sleep(0.4)
            return "ok"

        with mock.patch.dict(os.environ, {"OI_FINAL_ANSWER_LEAD_SECONDS": "1"}):
            model = ContextAwareModel(
                response(call("c1", "bash", command="echo ok")),
                response(text="final report"),
            )
            events = []
            runtime = run_with_allow_all(
                model, RecordingTools(callback=slow_tool),
                [{"role": "user", "content": "go"}],
                deadline=time.monotonic() + 1.2,
                hooks=RuntimeHooks(on_event=events.append),
            )
            result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(runtime.finalize_lead_seconds, 1)
        boundary_events = [
            event for event in events
            if event.kind == "boundary_prompt_injected"
        ]
        self.assertEqual(
            [event.payload.get("prompt") for event in boundary_events],
            ["deadline_wrapup"],
        )
        self.assertGreaterEqual(
            int(boundary_events[0].payload.get("seconds_left", -1)), 0)
        self.assertTrue(model.request_contexts[0].allow_tool_calls)
        self.assertTrue(model.request_contexts[1].allow_tool_calls)
        wrap_messages = [
            message for message in model.requests[1]
            if "[DEADLINE WRAP-UP]" in str(message.get("content", ""))
        ]
        self.assertEqual(len(wrap_messages), 1)
        wrap_text = str(wrap_messages[0].get("content", ""))
        self.assertRegex(wrap_text, r"About \d+s remain before the run is cut off")
        self.assertIn("required verification or packaging", wrap_text)


    def test_mid_run_checkpoint_injects_consolidation_prompt_once(self):
        import os

        def slow_tool(_call):
            time.sleep(1.1)
            return "ok"

        with mock.patch.dict(os.environ, {
            "OI_CHECKPOINT_LEAD_SECONDS": "2",
            "OI_FINAL_ANSWER_LEAD_SECONDS": "0",
        }):
            model = ContextAwareModel(
                response(call("c1", "bash", command="echo ok")),
                response(text="consolidated"),
            )
            events = []
            runtime = run_with_allow_all(
                model, RecordingTools(callback=slow_tool),
                [{"role": "user", "content": "go"}],
                deadline=time.monotonic() + 3.0,
                hooks=RuntimeHooks(on_event=events.append),
            )
            result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        boundary_events = [
            event for event in events
            if event.kind == "boundary_prompt_injected"
        ]
        self.assertEqual(
            [event.payload.get("prompt") for event in boundary_events],
            ["checkpoint"],
        )
        self.assertTrue(all(c.allow_tool_calls for c in model.request_contexts))
        checkpoint_msgs = [
            message for message in model.requests[1]
            if "[MID-RUN CHECKPOINT]" in str(message.get("content", ""))
        ]
        self.assertEqual(len(checkpoint_msgs), 1)

    def test_multiple_checkpoints_fire_once_each(self):
        import os

        def slow_tool(_call):
            time.sleep(1.2)
            return "ok"

        with mock.patch.dict(os.environ, {
            "OI_CHECKPOINT_LEADS_SECONDS": "5,2",
            "OI_FINAL_ANSWER_LEAD_SECONDS": "0",
        }):
            model = ContextAwareModel(
                response(call("c1", "bash", command="echo 1")),
                response(call("c2", "bash", command="echo 2")),
                response(call("c3", "bash", command="echo 3")),
                response(call("c4", "bash", command="echo 4")),
                response(text="done"),
            )
            runtime = run_with_allow_all(
                model, RecordingTools(callback=slow_tool),
                [{"role": "user", "content": "go"}],
                deadline=time.monotonic() + 6.0,
            )
            result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        first_turn_checkpoints = [
            message for message in model.requests[1]
            if "[MID-RUN CHECKPOINT]" in str(message.get("content", ""))
        ]
        last_turn_checkpoints = [
            message for message in model.requests[4]
            if "[MID-RUN CHECKPOINT]" in str(message.get("content", ""))
        ]
        self.assertEqual(len(first_turn_checkpoints), 1)
        self.assertEqual(len(last_turn_checkpoints), 2)


if __name__ == "__main__":
    unittest.main()
