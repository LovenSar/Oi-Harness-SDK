from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_runtime.contracts import RuntimeEvent  # noqa: E402
from agent_runtime.observability import trace_stream  # noqa: E402
from agent_runtime.storage import SQLiteRuntimeStore  # noqa: E402
from oi_core.contracts import ModelRequestContext, ModelResponse  # noqa: E402
from oi_core.engine.adapters import RuntimeHooks  # noqa: E402
from oi_core.engine.runtime import AgentRuntime  # noqa: E402
from oi_core.errors import ModelErrorKind, ModelRequestError  # noqa: E402
from tools.web_chat.model import OpenAIChatAdapter  # noqa: E402


DIAGNOSTIC_KINDS = frozenset({
    "runtime_config", "phase_timing", "control_decision", "budget_snapshot",
    "model_attempt", "model_retry", "diagnostics_summary",
})


class _UnusedTools:
    def execute(self, call):
        raise AssertionError("the text-only test model should not call tools")


class _TextModel:
    def complete(self, messages):
        return ModelResponse(text="ok", history_items=({"role": "assistant", "content": "ok"},))

    def format_tool_results(self, results):
        return []


class _BudgetedTextModel(_TextModel):
    output_token_limit = 16

    @staticmethod
    def estimate_request_tokens(messages, output_tokens=0):
        return 2 + output_tokens

    def complete_with_context(self, messages, request_context):
        if request_context.reserve_attempt is not None:
            if not request_context.reserve_attempt():
                raise ModelRequestError(
                    "request budget exhausted", kind=ModelErrorKind.BUDGET_EXCEEDED,
                    retryable=False, request_attempts=0)
        return ModelResponse(
            text="ok", history_items=({"role": "assistant", "content": "ok"},),
            input_tokens=2, output_tokens=3)


class _KernelRetryModel(_BudgetedTextModel):
    def __init__(self):
        self.calls = 0

    def complete_with_context(self, messages, request_context):
        if request_context.reserve_attempt is not None:
            if not request_context.reserve_attempt():
                raise ModelRequestError(
                    "request budget exhausted", kind=ModelErrorKind.BUDGET_EXCEEDED,
                    retryable=False, request_attempts=0)
        self.calls += 1
        if self.calls == 1:
            raise ModelRequestError(
                "rate limited", kind=ModelErrorKind.RATE_LIMIT,
                retryable=True, retry_after=0.0, request_attempts=1)
        return ModelResponse(
            text="ok", history_items=({"role": "assistant", "content": "ok"},),
            input_tokens=2, output_tokens=3)


def _runtime(*, diagnostics: bool, events: list, model=None, **options):
    defaults = {"max_turns": 1}
    defaults.update(options)
    return AgentRuntime(
        model or _TextModel(), _UnusedTools(),
        [{"role": "user", "content": "private-prompt-marker"}],
        hooks=RuntimeHooks(on_event=events.append),
        diagnostics=diagnostics,
        **defaults,
    )


class RuntimeDiagnosticsTests(unittest.TestCase):
    def test_diagnostics_can_be_disabled_without_changing_existing_events(self):
        enabled_events = []
        disabled_events = []
        enabled = _runtime(diagnostics=True, events=enabled_events).run()
        disabled = _runtime(diagnostics=False, events=disabled_events).run()

        self.assertEqual(enabled.status, disabled.status)
        enabled_legacy = [event.kind for event in enabled_events
                          if event.kind not in DIAGNOSTIC_KINDS]
        disabled_legacy = [event.kind for event in disabled_events
                           if event.kind not in DIAGNOSTIC_KINDS]
        self.assertEqual(enabled_legacy, disabled_legacy)
        self.assertTrue(any(event.kind == "runtime_config" for event in enabled_events))
        self.assertFalse(any(event.kind in DIAGNOSTIC_KINDS
                             for event in disabled_events))
        diagnostic_payloads = [event.payload for event in enabled_events
                               if event.kind in DIAGNOSTIC_KINDS]
        self.assertNotIn("private-prompt-marker", repr(diagnostic_payloads))

    def test_diagnostic_sink_failure_does_not_fail_the_run(self):
        events = []
        runtime = _runtime(diagnostics=True, events=events)

        def fail_sink(*args, **kwargs):
            raise OSError("diagnostic sink unavailable")

        runtime._diagnostics._sink = fail_sink
        result = runtime.run()

        self.assertEqual(result.status.value, "completed")
        self.assertGreater(runtime._diagnostics.dropped_events, 0)

    def test_adapter_observer_reports_real_attempts_and_backoff(self):
        adapter = OpenAIChatAdapter(
            base_url="http://example.invalid/v1", model="test-model",
            api_key="", timeout=1, stream=False)
        adapter.retries = 3
        observations = []
        context = ModelRequestContext(
            None, None, max_output_tokens=32,
            on_observation=lambda kind, payload: observations.append((kind, dict(payload))))
        success = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        upstream_error = (503, {"content-type": "application/json"}, b"upstream busy")
        upstream_success = (200, {"content-type": "application/json"},
                            json.dumps(success).encode("utf-8"))

        with mock.patch("tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("tools.web_chat.model.request_bytes",
                           side_effect=[upstream_error, upstream_success]) as request:
            response = adapter.complete_with_context(
                [{"role": "user", "content": "private-prompt-marker"}], context)

        self.assertEqual(response.text, "ok")
        self.assertEqual(request.call_count, 2)
        attempts = [payload["attempt"] for kind, payload in observations
                    if kind == "model_attempt"]
        retries = [payload for kind, payload in observations if kind == "model_retry"]
        self.assertEqual(attempts, [1, 2])
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["error_category"], "server")
        self.assertGreaterEqual(retries[0]["delay_seconds"], 0)
        self.assertNotIn("private-prompt-marker", repr(observations))
        self.assertNotIn("example.invalid", repr(observations))

    def test_kernel_retry_is_separate_from_adapter_attempts(self):
        events = []
        model = _KernelRetryModel()
        runtime = _runtime(
            diagnostics=True, events=events, model=model,
            max_turns=2, max_request_attempts=3)

        result = runtime.run()

        self.assertEqual(result.status.value, "completed")
        retries = [event.payload for event in events if event.kind == "model_retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["scope"], "kernel")
        logical = [event.payload for event in events
                   if event.kind == "model_attempt"
                   and event.payload.get("scope") == "logical"]
        self.assertEqual([item["phase"] for item in logical],
                         ["started", "failed", "started", "completed"])

    def test_budget_events_capture_reservation_settlement_and_remaining(self):
        events = []
        runtime = _runtime(
            diagnostics=True, events=events, model=_BudgetedTextModel(),
            max_model_tokens=100)

        result = runtime.run()

        self.assertEqual(result.status.value, "completed")
        snapshots = [event.payload for event in events
                     if event.kind == "budget_snapshot"]
        reserved = next(item for item in snapshots if item["phase"] == "reserved")
        settled = next(item for item in snapshots if item["phase"] == "settled")
        self.assertGreater(reserved["token_reservation"], 0)
        self.assertGreater(reserved["tokens_reserved"], 0)
        self.assertEqual(settled["tokens_used"], 5)
        self.assertEqual(settled["tokens_remaining"], 95)


class RuntimeTraceRunPagingTests(unittest.TestCase):
    def test_run_filter_from_start_pages_forward_and_resolves_turn_per_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime.sqlite3"
            store = SQLiteRuntimeStore(path)
            try:
                store.create_session("s1", {})

                def append(run_id, event_id, sequence, kind, turn_id, **payload):
                    store.append_event(RuntimeEvent(
                        event_id=event_id, session_id="s1", run_id=run_id,
                        turn_id=turn_id, sequence=sequence, kind=kind, payload=payload))

                store.begin_run("s1", "r1")
                append("r1", "r1-start", 2, "model_started", "shared-turn", turn=1)
                append("r1", "r1-tool", 3, "tool_started", "shared-turn", name="read")
                append("r1", "r1-end", 4, "model_completed", "shared-turn", turn=1)
                store.finish_run("s1", "r1", "completed", {"turns": 1})

                store.begin_run("s1", "r2")
                append("r2", "r2-start", 2, "model_started", "shared-turn", turn=2)
                append("r2", "r2-tool", 3, "tool_started", "shared-turn", name="read")
                append("r2", "r2-end", 4, "model_completed", "shared-turn", turn=2)
                store.finish_run("s1", "r2", "completed", {"turns": 1})

                first = trace_stream.runtime_trace_page(
                    path, "s1", 0, 2, run_id="r1", from_start=True)
                second = trace_stream.runtime_trace_page(
                    path, "s1", first["cursor"], 2, run_id="r1", from_start=True)
                all_runs = trace_stream.runtime_trace_page(
                    path, "s1", 0, 100, from_start=True)

                self.assertEqual([event["run_id"] for event in first["events"]],
                                 ["r1", "r1"])
                self.assertEqual([event["seq"] for event in first["events"]],
                                 sorted(event["seq"] for event in first["events"]))
                self.assertTrue(first["has_more"])
                self.assertTrue(all(event["run_id"] == "r1"
                                    for event in second["events"]))
                tool_turns = {(event["run_id"], event["kind"]): event["turn"]
                              for event in all_runs["events"]
                              if event["kind"] == "tool_started"}
                self.assertEqual(tool_turns[("r1", "tool_started")], 1)
                self.assertEqual(tool_turns[("r2", "tool_started")], 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
