"""B14 可观测性：span 全链路、OTel 可选导出与刹车事件账本。"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from oi_core.contracts import ModelResponse, RunStatus, RuntimeEvent, ToolCall
from oi_core.engine import AgentRuntime
from oi_core.observability.spans import (
    BRAKE_EVENT_KINDS,
    BrakeLedger,
    SpanRecorder,
    export_spans,
    is_brake_event,
    normalize_trace_id,
    otlp_payload,
    replay_brakes,
)
from oi_core.policy import AllowAllPolicy
from oi_core.tools import ToolEffect, ToolSpec


PROBE = ToolSpec("probe", required=("q",), read_only=True, parallel_safe=True,
                 effect=ToolEffect.READ)
SPECS = {"probe": PROBE}


class SpanRecorderTests(unittest.TestCase):
    def test_hierarchy_and_parent_validation(self) -> None:
        recorder = SpanRecorder("trace-abc", id_factory=iter(
            ["root000000000001", "model00000000001", "tool000000000001",
             "tool000000000002"]).__next__)
        root = recorder.start("run")
        model = recorder.start("model_request", root.span_id)
        tool = recorder.start("tool:probe", root.span_id)
        bad_self = recorder.start("ignored", "tool000000000001")
        self.assertEqual(model.parent_span_id, root.span_id)
        self.assertEqual(tool.parent_span_id, root.span_id)
        self.assertEqual(bad_self.parent_span_id, "tool000000000001")
        with self.assertRaises(ValueError):
            recorder.start("orphan", "missing-span-id")
        with self.assertRaises(ValueError):
            recorder.start("second-root")
        finished = recorder.finish(model, status="ok")
        self.assertIsNotNone(finished)
        self.assertIsNone(recorder.finish(model))  # 幂等
        recorder.finish(root)
        recorder.finish(tool)
        spans = recorder.spans()
        self.assertEqual(len(spans), 3)
        self.assertEqual({item.trace_id for item in spans}, {"trace-abc"})
        self.assertEqual(spans[0].name, "run")
        self.assertEqual(spans[0].parent_span_id, "")


class ExportTests(unittest.TestCase):
    def _spans(self):
        recorder = SpanRecorder("trace-xyz")
        root = recorder.start("run")
        child = recorder.start("model_request", root.span_id)
        recorder.finish(child)
        recorder.finish(root, status="error", error="boom")
        return recorder.spans()

    def test_export_skips_without_endpoint_and_never_touches_network(self) -> None:
        spans = self._spans()
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
            result = export_spans(spans)
        self.assertTrue(result["skipped"])
        self.assertEqual(result["exported"], 0)

    def test_export_posts_otlp_json_to_collector(self) -> None:
        spans = self._spans()
        captured = {}

        class Response:
            status = 200
            def close(self):
                captured["closed"] = True

        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["timeout"] = timeout
            return Response()

        result = export_spans(spans, endpoint="http://collector.invalid:4318",
                              headers={"Authorization": "Bearer x"},
                              opener=opener)
        self.assertEqual(result["exported"], 2)
        self.assertEqual(result["error"], "")
        self.assertEqual(captured["url"], "http://collector.invalid:4318/v1/traces")
        self.assertEqual(captured["headers"].get("Authorization"), "Bearer x")
        self.assertEqual(captured["headers"].get("Content-type") or
                         captured["headers"].get("Content-Type"), "application/json")
        resource_spans = captured["body"]["resourceSpans"]
        self.assertEqual(len(resource_spans), 1)
        emitted = resource_spans[0]["scopeSpans"][0]["spans"]
        self.assertEqual({item["name"] for item in emitted}, {"run", "model_request"})
        for item in emitted:
            self.assertEqual(len(item["traceId"]), 32)
            self.assertEqual(len(item["spanId"]), 16)
        root = [item for item in emitted if item["name"] == "run"][0]
        child = [item for item in emitted if item["name"] == "model_request"][0]
        self.assertEqual(child["parentSpanId"], root["spanId"])
        self.assertEqual(root["status"]["code"], 2)
        self.assertEqual(child["status"]["code"], 1)

    def test_export_failure_returns_error_instead_of_raising(self) -> None:
        spans = self._spans()

        def broken_opener(request, timeout):
            raise OSError("collector down")

        result = export_spans(spans, endpoint="http://collector.invalid",
                              opener=broken_opener)
        self.assertEqual(result["exported"], 0)
        self.assertIn("collector down", result["error"])

    def test_export_to_file_and_payload_benchmark(self) -> None:
        recorder = SpanRecorder("bench-trace")
        root = recorder.start("run")
        for index in range(500):
            span = recorder.start(f"tool:{index % 7}", root.span_id)
            recorder.finish(span)
        recorder.finish(root)
        spans = recorder.spans()
        started = time.monotonic()
        payload = otlp_payload(spans)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)  # 500 span 的 OTLP 组装远低于半秒
        self.assertTrue(payload["resourceSpans"])
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "traces.json"
            result = export_spans(spans, file_path=target)
            self.assertEqual(result["exported"], 501)
            written = json.loads(target.read_text(encoding="utf-8"))
            self.assertTrue(written["resourceSpans"])
        self.assertEqual(normalize_trace_id("bench-trace"),
                         normalize_trace_id("bench-trace"))
        self.assertEqual(len(normalize_trace_id("x")), 32)


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": [
            {"id": item.call_id, "name": item.name, "status": item.status,
             "output": item.output} for item in results
        ]},)


class RecordingTools:
    def __init__(self):
        self.calls = []

    def execute(self, call: ToolCall) -> str:
        self.calls.append(call)
        return f"result:{call.name}"


class RuntimeSpanIntegrationTests(unittest.TestCase):
    def test_events_carry_trace_and_span_and_tree_is_closed(self) -> None:
        call = ToolCall("c1", "probe", {"q": "x"})
        history = ({
            "role": "assistant", "content": "",
            "tool_calls": [{"id": call.id, "name": call.name,
                            "arguments": dict(call.arguments)}],
        },)
        model = ScriptedModel(
            ModelResponse(text="", tool_calls=(call,), history_items=history),
            ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},)),
        )
        events: list[RuntimeEvent] = []
        runtime = AgentRuntime(
            model, RecordingTools(), [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=SPECS, trace_id="trace-run-1")
        runtime.add_event_listener(events.append)

        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertTrue(events)
        for event in events:
            payload = dict(event.payload)
            self.assertEqual(payload.get("trace_id"), "trace-run-1")
            self.assertTrue(payload.get("span_id"), event.kind)
            self.assertIn("parent_span_id", payload)
        spans = runtime.span_recorder.spans()
        by_name = {span.name: span for span in spans}
        self.assertIn("run", by_name)
        self.assertIn("model_request", by_name)
        self.assertIn("tool:probe", by_name)
        self.assertEqual(by_name["model_request"].parent_span_id,
                         runtime.root_span_id)
        self.assertEqual(by_name["tool:probe"].parent_span_id,
                         runtime.root_span_id)
        known_ids = {span.span_id for span in spans}
        for span in spans:
            self.assertEqual(span.trace_id, "trace-run-1")
            if span.parent_span_id:
                self.assertIn(span.parent_span_id, known_ids)
        # 事件 span_id 必须都来自这棵 span 树。
        for event in events:
            self.assertIn(event.payload.get("span_id"), known_ids)
        # 运行结束根 span 已收尾（不再留在 open 集合）。
        self.assertNotIn(runtime.root_span_id,
                         runtime.span_recorder.active_span_ids())
        # 默认导出不联网、不抛异常。
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)
            exported = runtime.export_traces()
        self.assertTrue(exported["skipped"])
        self.assertGreaterEqual(len(runtime.span_recorder.spans()), 3)

    def test_cancelled_run_emits_brake_events_replayable(self) -> None:
        cancel = threading.Event()
        cancel.set()
        events: list[RuntimeEvent] = []
        runtime = AgentRuntime(
            ScriptedModel(), RecordingTools(), [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=SPECS, cancel_event=cancel)
        runtime.add_event_listener(events.append)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.CANCELLED)
        ledger = BrakeLedger()
        added = ledger.extend(events)
        self.assertGreaterEqual(added, 1)
        brakes = ledger.replay()
        self.assertTrue(any(record.kind in {"run_stopped", "run_summary"}
                            and record.reason == "cancelled" for record in brakes))
        first = brakes[0].to_dict()
        self.assertTrue(first["span_id"])
        self.assertEqual(first["trace_id"], runtime.trace_id)
        # 重复回放稳定一致。
        self.assertEqual(ledger.to_dicts(), [record.to_dict() for record in brakes])


class BrakeLedgerTests(unittest.TestCase):
    def test_replay_filters_sorts_and_extracts_reason(self) -> None:
        events = [
            SimpleNamespace(sequence=5, kind="run_stopped",
                            payload={"reason": "user cancelled", "trace_id": "t",
                                     "span_id": "s5", "parent_span_id": "s0"}),
            SimpleNamespace(sequence=1, kind="model_request", payload={}),
            SimpleNamespace(sequence=3, kind="budget_exceeded",
                            payload={"error": "token budget exhausted",
                                     "trace_id": "t", "span_id": "s3"}),
            SimpleNamespace(sequence=2, kind="custom_brake",
                            payload={"brake": True, "message": "manual"}),
        ]
        records = replay_brakes(events)
        self.assertEqual([record.kind for record in records],
                         ["custom_brake", "budget_exceeded", "run_stopped"])
        self.assertEqual(records[0].reason, "manual")
        self.assertEqual(records[1].reason, "token budget exhausted")
        self.assertEqual(records[2].reason, "user cancelled")
        self.assertEqual(records[2].parent_span_id, "s0")
        self.assertTrue(is_brake_event("run_waiting_approval"))
        self.assertFalse(is_brake_event("tool_started"))
        self.assertIn("needs_reconciliation", BRAKE_EVENT_KINDS)
        # 输入顺序打乱后重放结果不变。
        self.assertEqual(replay_brakes(reversed(events)), records)


if __name__ == "__main__":
    unittest.main()