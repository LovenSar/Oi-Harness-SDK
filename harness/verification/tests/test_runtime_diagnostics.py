from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from oi_core.contracts import RuntimeEvent  # noqa: E402
from oi_core.observability import trace_stream  # noqa: E402
from oi_core.storage import SQLiteRuntimeStore  # noqa: E402
from oi_core.contracts import ModelRequestContext, ModelResponse  # noqa: E402
from oi_core.engine.adapters import RuntimeHooks  # noqa: E402
from oi_core.engine.runtime import AgentRuntime  # noqa: E402
from oi_core.errors import ModelErrorKind, ModelRequestError  # noqa: E402
from oi_core.model_capabilities import CapabilitySource, ModelCapabilities  # noqa: E402
from oi_core.observability.diagnostics import RuntimeDiagnostics  # noqa: E402
from oi_core.observability import trace_reader as tui_diagnostics  # noqa: E402
from oi_core.observability.trace_reader import TraceReader  # noqa: E402
from harness.tools.web_chat.model import OpenAIChatAdapter  # noqa: E402


DIAGNOSTIC_KINDS = frozenset({
    "runtime_config", "phase_timing", "control_decision", "budget_snapshot",
    "model_attempt", "model_retry", "diagnostics_summary",
})


class _UnusedTools:
    def execute(self, call):
        raise AssertionError("the text-only test model should not call tools")


class _NoDiagnosticPolicyRead:
    @property
    def version(self):
        raise AssertionError("diagnostics-disabled runs must not inspect policy metadata")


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


class _CapabilityAwareTextModel(_BudgetedTextModel):
    def __init__(self):
        self.capabilities_seen = []

    def complete_with_context(self, messages, request_context):
        self.capabilities_seen.append(request_context.capabilities)
        return super().complete_with_context(messages, request_context)


class _RecordingBudgetedTextModel(_BudgetedTextModel):
    def __init__(self):
        self.requests = []

    def complete_with_context(self, messages, request_context):
        self.requests.append([dict(message) for message in messages])
        return super().complete_with_context(messages, request_context)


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


def _runtime(*, diagnostics: bool, events: list, model=None, messages=None, **options):
    defaults = {"max_turns": 1}
    defaults.update(options)
    return AgentRuntime(
        model or _TextModel(), _UnusedTools(),
        (messages if messages is not None else
         [{"role": "user", "content": "private-prompt-marker"}]),
        hooks=RuntimeHooks(on_event=events.append),
        diagnostics=diagnostics,
        **defaults,
    )


class RuntimeDiagnosticsTests(unittest.TestCase):
    def test_diagnostics_can_be_disabled_without_changing_existing_events(self):
        enabled_events = []
        disabled_events = []
        enabled = _runtime(diagnostics=True, events=enabled_events).run()
        disabled = _runtime(
            diagnostics=False, events=disabled_events,
            policy=_NoDiagnosticPolicyRead()).run()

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

    def test_diagnostics_do_not_change_budget_or_request_history(self):
        enabled_events = []
        disabled_events = []
        enabled_model = _RecordingBudgetedTextModel()
        disabled_model = _RecordingBudgetedTextModel()
        enabled = _runtime(
            diagnostics=True, events=enabled_events, model=enabled_model,
            max_model_tokens=100)
        disabled = _runtime(
            diagnostics=False, events=disabled_events, model=disabled_model,
            max_model_tokens=100)

        enabled_result = enabled.run()
        disabled_result = disabled.run()

        self.assertEqual(enabled_result.status, disabled_result.status)
        self.assertEqual(enabled.request_budget.attempts_used,
                         disabled.request_budget.attempts_used)
        self.assertEqual(enabled.request_budget.tokens_used,
                         disabled.request_budget.tokens_used)
        self.assertEqual(enabled.messages, disabled.messages)
        self.assertEqual(enabled_model.requests, disabled_model.requests)
        self.assertFalse(any(event.kind in DIAGNOSTIC_KINDS
                             for event in disabled_events))

    def test_runtime_config_reports_used_configuration_without_sensitive_text(self):
        events = []
        model = _CapabilityAwareTextModel()
        capabilities = ModelCapabilities(
            context_window_tokens=4096, max_output_tokens=64,
            supports_tools=True, parallel_tool_calls=False,
            supports_reasoning=True, supports_streaming=True,
            source=CapabilitySource.DECLARED,
        )
        runtime = _runtime(
            diagnostics=True, events=events, model=model,
            model_capabilities=capabilities,
            policy=SimpleNamespace(version="policy.v3"),
            deadline=time.monotonic() + 30,
            minimum_context_output_tokens=8,
        )

        result = runtime.run()

        self.assertEqual(result.status.value, "completed")
        self.assertEqual(model.capabilities_seen, [capabilities])
        config = next(event.payload for event in events
                      if event.kind == "runtime_config")
        self.assertEqual(config["tool_registry_count"], len(runtime.tool_specs))
        self.assertEqual(config["policy_version"], "policy.v3")
        self.assertEqual(config["model_capability_source"], "declared")
        self.assertEqual(config["model_supports_tools"], True)
        self.assertEqual(config["model_parallel_tool_calls"], False)
        self.assertEqual(config["model_supports_reasoning"], True)
        self.assertEqual(config["model_supports_streaming"], True)
        self.assertEqual(config["model_context_window_tokens"], 4096)
        self.assertEqual(config["model_max_output_tokens"], 64)
        self.assertEqual(config["minimum_context_output_tokens"], 8)
        self.assertGreaterEqual(config["deadline_remaining_seconds"], 0)
        self.assertLessEqual(config["deadline_remaining_seconds"], 30)
        self.assertNotIn("private-prompt-marker", repr(config))

    def test_runtime_config_omits_unsafe_policy_and_assumed_capability_values(self):
        events = []
        capabilities = ModelCapabilities(
            source=CapabilitySource.ASSUMED,
            assumed_fields=(
                "supports_tools", "parallel_tool_calls", "supports_reasoning",
                "supports_streaming", "max_output_tokens", "context_window_tokens",
            ),
        )
        runtime = _runtime(
            diagnostics=True, events=events,
            policy=SimpleNamespace(
                version="https://example.invalid/?token=synthetic-policy-marker"),
            model_capabilities=capabilities,
        )

        runtime.run()

        config = next(event.payload for event in events
                      if event.kind == "runtime_config")
        for field in (
                "policy_version", "model_supports_tools",
                "model_parallel_tool_calls", "model_supports_reasoning",
                "model_supports_streaming", "model_context_window_tokens",
                "model_max_output_tokens"):
            self.assertNotIn(field, config)
        self.assertEqual(config["model_capability_source"], "assumed")
        self.assertNotIn("synthetic-policy-marker", repr(events))

    def test_runtime_config_treats_default_model_capability_values_as_unknown(self):
        events = []
        runtime = _runtime(
            diagnostics=True, events=events,
            model_capabilities=ModelCapabilities(),
        )

        runtime.run()

        config = next(event.payload for event in events
                      if event.kind == "runtime_config")
        self.assertEqual(config["model_capability_source"], "assumed")
        for field in (
                "model_supports_tools", "model_parallel_tool_calls",
                "model_supports_reasoning", "model_supports_streaming",
                "model_context_window_tokens", "model_max_output_tokens"):
            self.assertNotIn(field, config)

    def test_tui_projection_and_export_filter_roles_and_sensitive_markers(self):
        role_marker = "synthetic-untrusted-role-marker"
        body_marker = "synthetic-private-body-marker"
        policy_marker = "synthetic-private-policy-marker"
        raw_events = [
            {
                "seq": 1, "time": 123.5, "run_id": "r1", "turn_id": "t1",
                "turn": 1, "kind": "runtime_config", "summary": body_marker,
                "data": {
                    "tool_registry_count": 7,
                    "policy_version": "policy.v3",
                    "model_supports_tools": True,
                    "text": body_marker,
                },
            },
            {
                "seq": 2, "time": 124.0, "run_id": "r1", "turn_id": "t1",
                "turn": 1, "kind": "model_started", "summary": body_marker,
                "data": {
                    "message_count": 5,
                    "role_counts": {
                        "system": 1, "developer": 1, "user": True,
                        "assistant": 0, "tool": -1, role_marker: 99,
                        body_marker: 1,
                    },
                    "text": body_marker,
                },
            },
            {
                "seq": 3, "time": 124.5, "run_id": "r1", "turn_id": "t1",
                "turn": 1, "kind": "model_retry", "summary": body_marker,
                "data": {
                    "scope": "kernel", "request": 1, "attempt": 1,
                    "next_attempt": 2, "retries_remaining": 1,
                    "delay_seconds": 0.0, "error_category": "server",
                    "error": body_marker,
                },
            },
            {
                "seq": 4, "time": 125.0, "run_id": "r1", "turn_id": "t1",
                "turn": 1, "kind": "runtime_config", "summary": body_marker,
                "data": {
                    "policy_version": f"https://example.invalid/?token={policy_marker}",
                    "text": body_marker,
                },
            },
            {
                "seq": 5, "time": 125.5, "run_id": "r1", "turn_id": "t1",
                "turn": 1, "kind": "model_retry", "summary": body_marker,
                "data": {
                    "scope": "adapter", "request": 1, "attempt": 1,
                    "next_attempt": 2, "retries_remaining": 99,
                    "delay_seconds": 0.1, "error_category": "server",
                },
            },
        ]

        projected = [tui_diagnostics._project_event(event) for event in raw_events]

        self.assertEqual(projected[0]["data"], {
            "tool_registry_count": 7, "policy_version": "policy.v3",
            "model_supports_tools": True,
        })
        self.assertEqual(projected[1]["data"]["role_counts"], {
            "system": 1, "developer": 1, "assistant": 0,
        })
        self.assertEqual(projected[2]["data"], {
            "scope": "kernel", "request": 1, "attempt": 1,
            "next_attempt": 2, "retries_remaining": 1,
            "delay_seconds": 0.0, "error_category": "server",
        })
        self.assertEqual(projected[3]["data"], {})
        self.assertNotIn("retries_remaining", projected[4]["data"])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "runtime.sqlite3"
            database.touch()
            target = root / "trace.jsonl"
            page = {"available": True, "session_id": "s1",
                    "events": raw_events, "cursor": 5, "has_more": False}
            reader = TraceReader(database, "s1")
            with mock.patch.object(tui_diagnostics, "runtime_trace_page",
                                   return_value=page):
                self.assertEqual(reader.export(target), 5)
            exported = target.read_text(encoding="utf-8")
        for marker in (role_marker, body_marker, policy_marker):
            self.assertNotIn(marker, exported)

    def test_tui_policy_version_uses_core_identifier_filter_in_export(self):
        def event(seq, policy_version):
            return {
                "seq": seq, "time": float(seq), "run_id": "r1",
                "turn_id": "t1", "turn": 1, "kind": "runtime_config",
                "data": {"policy_version": policy_version},
            }

        raw_events = [event(1, "policy.v3"), event(2, "credential-marker")]
        projected = [tui_diagnostics._project_event(item) for item in raw_events]

        self.assertEqual(projected[0]["data"], {"policy_version": "policy.v3"})
        self.assertEqual(projected[1]["data"], {})
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / "runtime.sqlite3"
            database.touch()
            target = root / "trace.jsonl"
            page = {"available": True, "session_id": "s1",
                    "events": raw_events, "cursor": 2, "has_more": False}
            reader = TraceReader(database, "s1")
            with mock.patch.object(tui_diagnostics, "runtime_trace_page",
                                   return_value=page):
                self.assertEqual(reader.export(target), 2)
            exported = target.read_text(encoding="utf-8")
        self.assertIn('"policy_version":"policy.v3"', exported)
        self.assertNotIn("credential-marker", exported)

    def test_core_deadline_seconds_allow_multiday_but_keep_timing_bounds(self):
        captured = []
        diagnostics = RuntimeDiagnostics(
            lambda kind, **payload: captured.append((kind, payload)))

        diagnostics.emit("runtime_config", deadline_remaining_seconds=172_800)
        diagnostics.emit("runtime_config", deadline_remaining_seconds=1_000_000_000_001)
        diagnostics.emit("runtime_config", deadline_remaining_seconds=10 ** 400)
        diagnostics.emit(
            "model_retry", scope="kernel", request=1, attempt=1,
            next_attempt=2, delay_seconds=172_800)
        diagnostics.emit(
            "phase_timing", phase="turn_prepare", duration_seconds=172_800)

        self.assertEqual(captured[0][1], {"deadline_remaining_seconds": 172_800})
        self.assertNotIn("deadline_remaining_seconds", captured[1][1])
        self.assertNotIn("deadline_remaining_seconds", captured[2][1])
        self.assertNotIn("delay_seconds", captured[3][1])
        self.assertNotIn("duration_seconds", captured[4][1])

    def test_tui_deadline_projection_bounds_huge_integers_without_overflow(self):
        def event(seq, deadline_seconds):
            return {
                "seq": seq, "time": float(seq), "run_id": "r1",
                "turn_id": "t1", "turn": 1, "kind": "runtime_config",
                "data": {"deadline_remaining_seconds": deadline_seconds},
            }

        projected = [tui_diagnostics._project_event(item) for item in (
            event(1, 172_800), event(2, 1_000_000_000_000),
            event(3, 1_000_000_000_001), event(4, 10 ** 400),
        )]

        self.assertEqual(projected[0]["data"]["deadline_remaining_seconds"], 172_800.0)
        self.assertEqual(projected[1]["data"]["deadline_remaining_seconds"], 1e12)
        self.assertNotIn("deadline_remaining_seconds", projected[2]["data"])
        self.assertNotIn("deadline_remaining_seconds", projected[3]["data"])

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

        with mock.patch("harness.tools.web_chat.model._sleep_with_cancel"), \
                mock.patch("harness.tools.web_chat.model.request_bytes",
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

    def test_nonstreaming_and_empty_stream_responses_have_no_ttft(self):
        success = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        nonstreaming = OpenAIChatAdapter(
            base_url="http://example.invalid/v1", model="test-model",
            api_key="", timeout=1, stream=False)
        with mock.patch("harness.tools.web_chat.model.request_bytes", return_value=(
                200, {"content-type": "application/json"},
                json.dumps(success).encode("utf-8"))):
            blocking_response = nonstreaming.complete(
                [{"role": "user", "content": "private-prompt-marker"}])
        self.assertIsNone(blocking_response.metrics["ttft_seconds"])
        self.assertIsNone(nonstreaming.last_ttft)

        empty_stream = OpenAIChatAdapter(
            base_url="http://example.invalid/v1", model="test-model",
            api_key="", timeout=1, stream=True)
        empty_chunk = {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 0},
        }
        with mock.patch.object(empty_stream, "_stream_chunks",
                               return_value=iter([empty_chunk])):
            empty_response = empty_stream.complete(
                [{"role": "user", "content": "private-prompt-marker"}])
        self.assertEqual(empty_response.text, "")
        self.assertIsNone(empty_response.metrics["ttft_seconds"])
        self.assertIsNone(empty_stream.last_ttft)

    def test_stream_ttft_uses_first_content_or_tool_output_chunk_time(self):
        content_adapter = OpenAIChatAdapter(
            base_url="http://example.invalid/v1", model="test-model",
            api_key="", timeout=1, stream=True)
        content_chunks = [
            {"choices": [{"delta": {}}]},
            {"choices": [{"delta": {"content": "first"}}]},
        ]
        with mock.patch.object(content_adapter, "_stream_chunks",
                               return_value=iter(content_chunks)), \
                mock.patch("harness.tools.web_chat.model.time.monotonic",
                           side_effect=[100.0, 100.1, 100.25, 100.5]):
            content_response = content_adapter.complete(
                [{"role": "user", "content": "private-prompt-marker"}])
        self.assertAlmostEqual(content_response.metrics["ttft_seconds"], 0.25)

        tool_adapter = OpenAIChatAdapter(
            base_url="http://example.invalid/v1", model="test-model",
            api_key="", timeout=1, stream=True)
        tool_chunk = {
            "choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_1",
                "function": {"name": "read_file", "arguments": "{}"},
            }]}}],
        }
        with mock.patch.object(tool_adapter, "_stream_chunks",
                               return_value=iter([tool_chunk])), \
                mock.patch("harness.tools.web_chat.model.time.monotonic",
                           side_effect=[200.0, 200.35, 200.5]):
            tool_response = tool_adapter.complete(
                [{"role": "user", "content": "private-prompt-marker"}])
        self.assertEqual(len(tool_response.tool_calls), 1)
        self.assertAlmostEqual(tool_response.metrics["ttft_seconds"], 0.35)

    def test_kernel_retry_is_separate_from_adapter_attempts(self):
        events = []
        model = _KernelRetryModel()
        runtime = _runtime(
            diagnostics=True, events=events, model=model,
            max_turns=2, max_request_attempts=3)

        with mock.patch("oi_core.engine.loop.time.sleep"):
            result = runtime.run()

        self.assertEqual(result.status.value, "completed")
        retries = [event.payload for event in events if event.kind == "model_retry"]
        self.assertEqual(len(retries), 1)
        self.assertEqual(retries[0]["scope"], "kernel")
        self.assertEqual(retries[0]["retries_remaining"], 7)
        logical = [event.payload for event in events
                   if event.kind == "model_attempt"
                   and event.payload.get("scope") == "logical"]
        self.assertEqual([item["phase"] for item in logical],
                         ["started", "failed", "started", "completed"])

    def test_adapter_retry_cannot_claim_kernel_retries_remaining(self):
        emitted = []
        diagnostics = RuntimeDiagnostics(
            lambda kind, **payload: emitted.append((kind, payload)))

        diagnostics.emit(
            "model_retry", scope="adapter", request=1, attempt=1,
            next_attempt=2, retries_remaining=99, delay_seconds=0.1,
            error_category="server")

        self.assertEqual(len(emitted), 1)
        self.assertNotIn("retries_remaining", emitted[0][1])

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
