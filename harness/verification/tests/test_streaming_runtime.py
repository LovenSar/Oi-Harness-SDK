from __future__ import annotations

import threading
import time
import unittest
from typing import Any, Mapping, Sequence
from unittest import mock

from oi_core.contracts import (
    ModelEvent,
    ModelRequestContext,
    ModelResponse,
    RunStatus,
    RuntimeEvent,
    ToolCall,
)
from oi_core.engine import (
    AgentRuntime,
    IncrementalResponseAssembler,
    RuntimeHooks,
    TerminationCategory,
    TerminationReason,
    classify_termination,
    covered_statuses,
)
from oi_core.policy import AllowAllPolicy
from oi_core.tools import ToolEffect, ToolSpec


PROBE = ToolSpec(
    "probe", required=("q",), read_only=True, parallel_safe=True,
    effect=ToolEffect.READ,
)
WRITE = ToolSpec(
    "mutate", required=("q",), read_only=False, parallel_safe=False,
    effect=ToolEffect.WRITE,
)
SPECS: Mapping[str, ToolSpec] = {spec.name: spec for spec in (PROBE, WRITE)}
BASE_SPECS = dict(SPECS)


class StreamingTools:
    """记录执行时刻的小工具；第一次执行 probe 时放行模型线程。"""

    def __init__(self, gate: threading.Event | None = None,
                 on_execute: Any = None, model: Any = None):
        self.executed: list[tuple[str, float]] = []
        self.ran_while_model_blocked: list[bool] = []
        self.gate = gate
        self.on_execute = on_execute
        self.model = model
        self._lock = threading.Lock()

    def execute(self, call: ToolCall) -> str:
        with self._lock:
            self.executed.append((call.id, time.monotonic()))
            self.ran_while_model_blocked.append(
                self.model is not None and not self.model.response_returned)
        if self.on_execute is not None:
            self.on_execute(call)
        if self.gate is not None:
            self.gate.set()
        return f"probe-result:{call.arguments.get('q', '')}"

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return ({
            "role": "user",
            "content": [
                {"id": item.call_id, "name": item.name, "status": item.status,
                 "output": item.output}
                for item in results
            ],
        },)


def _history(*calls: ToolCall) -> tuple[dict[str, Any], ...]:
    return ({
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": dict(call.arguments)}
            for call in calls
        ],
    },)


class StreamingFakeModel:
    """在 complete_with_context 里按 OpenAI 适配器的方式回放流式事件。

    ``midstream_wait`` 为真时，模型线程发完 tool_ready 后要先等工具真的被
    启动才返回最终响应——用来证明只读工具在模型流尚未收尾时就已起跑。
    """

    def __init__(self, gate: threading.Event | None = None,
                 midstream_wait: bool = False):
        self.gate = gate
        self.midstream_wait = midstream_wait
        self.turn = 0
        self.requests: list[Any] = []
        self.events: list[ModelEvent] = []
        self.tool_ran_before_response = False
        self.response_returned = False
        self.response_returned_at = 0.0
        self.tool_started_at = 0.0

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return StreamingTools.format_tool_results(results)

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self.complete_with_context(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext | None) -> ModelResponse:
        self.requests.append(messages)
        self.turn += 1
        emit = getattr(request_context, "on_model_event", None)
        if self.turn == 1:
            if emit is not None:
                emit(ModelEvent("text_delta", text="规划中"))
                emit(ModelEvent("reasoning_delta", text="思考"))
                emit(ModelEvent("tool_delta", payload={
                    "index": 0, "id": "call_1", "name": "probe", "phase": "start"}))
                emit(ModelEvent("tool_delta", payload={
                    "index": 0, "id": "call_1", "name": "probe", "phase": "delta",
                    "arguments_delta": '{"q": "x"}'}))
            if self.midstream_wait and self.gate is not None:
                # 模型响应还没返回，先等提前起跑的工具信号。
                self.tool_ran_before_response = self.gate.wait(timeout=2.0)
                self.tool_started_at = time.monotonic()
            self.response_returned_at = time.monotonic()
            self.response_returned = True
            call = ToolCall("call_1", "probe", {"q": "x"})
            return ModelResponse(
                text="planning",
                tool_calls=(call,),
                history_items=_history(call),
                finish_reason="tool_calls",
            )
        return ModelResponse(
            text="done",
            history_items=({"role": "assistant", "content": "done"},),
        )


def _runtime(model: Any, tools: Any, **kwargs: Any) -> AgentRuntime:
    kwargs.setdefault("policy", AllowAllPolicy())
    kwargs.setdefault("tool_specs", SPECS)
    kwargs.setdefault("max_parallel_tools", 2)
    return AgentRuntime(model, tools, [{"role": "user", "content": "start"}], **kwargs)


class TerminationClassifierTests(unittest.TestCase):
    def test_every_status_has_a_stable_classification(self) -> None:
        statuses = list(RunStatus)
        self.assertEqual(set(covered_statuses()), set(statuses))
        for status in statuses:
            term = classify_termination(status)
            self.assertIsInstance(term.reason, TerminationReason)
            self.assertIsInstance(term.category, TerminationCategory)
            self.assertEqual(term.status, status)
            payload = term.to_dict()
            self.assertEqual(payload["reason"], term.reason.value)
            self.assertEqual(payload["category"], term.category.value)

    def test_cancellation_is_refined_by_phase(self) -> None:
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED, phase="model_stream").reason,
            TerminationReason.ABORTED_STREAMING)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED, phase="model").reason,
            TerminationReason.ABORTED_STREAMING)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED, phase="tool_batch").reason,
            TerminationReason.ABORTED_TOOLS)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED, phase="tools").reason,
            TerminationReason.ABORTED_TOOLS)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED, phase="").reason,
            TerminationReason.CANCELLED)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED, phase="tool_batch",
                                 tombstones=("call_1",)).reason,
            TerminationReason.ABORTED_TOOLS)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED,
                                 tombstones=("call_1",)).reason,
            TerminationReason.TOMBSTONED)

    def test_reason_mapping_matches_claude_code_taxonomy(self) -> None:
        self.assertEqual(
            classify_termination(RunStatus.BUDGET_EXCEEDED).reason,
            TerminationReason.BUDGET_EXCEEDED)
        self.assertEqual(
            classify_termination(RunStatus.BUDGET_EXCEEDED,
                                 error_kind="context_window").reason,
            TerminationReason.PROMPT_TOO_LONG)
        self.assertEqual(
            classify_termination(RunStatus.MODEL_ERROR,
                                 error_kind="context_window").reason,
            TerminationReason.PROMPT_TOO_LONG)
        self.assertEqual(
            classify_termination(RunStatus.MODEL_ERROR,
                                 error_kind="image").reason,
            TerminationReason.IMAGE_ERROR)
        self.assertEqual(
            classify_termination(RunStatus.MODEL_ERROR).reason,
            TerminationReason.MODEL_ERROR)
        self.assertEqual(
            classify_termination(RunStatus.MODEL_ERROR,
                                 error_kind="protocol").reason,
            TerminationReason.PROTOCOL_ERROR)
        self.assertEqual(
            classify_termination(RunStatus.BLOCKED,
                                 blocked_reason="blocking_limit").reason,
            TerminationReason.BLOCKING_LIMIT)
        self.assertEqual(
            classify_termination(RunStatus.STOP_HOOK_PREVENTED,
                                 hook_stopped=True).reason,
            TerminationReason.HOOK_STOPPED)
        self.assertEqual(
            classify_termination(RunStatus.COMPLETED).category,
            TerminationCategory.NORMAL)
        self.assertEqual(
            classify_termination(RunStatus.CANCELLED).category,
            TerminationCategory.USER)
        self.assertEqual(
            classify_termination(RunStatus.COMPLETED,
                                 stop_hook_prevented=True).reason,
            TerminationReason.STOP_HOOK_PREVENTED)

    def test_phase_is_exposed_during_model_request(self) -> None:
        observed: list[str] = []
        runtime: AgentRuntime

        class PhaseModel(StreamingFakeModel):
            def complete_with_context(self, messages, request_context):
                observed.append(runtime._phase)
                return super().complete_with_context(messages, request_context)

        model = PhaseModel()
        runtime = _runtime(model, StreamingTools())
        runtime.add_event_listener(lambda event: None)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertEqual(observed[0], "model_stream")


class OpenAIStreamingEventTests(unittest.TestCase):
    def _chunks(self) -> list[dict[str, Any]]:
        return [
            {"choices": [{"delta": {"content": "he"}}]},
            {"choices": [{"delta": {"content": "llo"}}]},
            {"choices": [{"delta": {"reasoning_content": "想"}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_9",
                "function": {"name": "probe", "arguments": '{"q": "x"'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": '}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 3, "completion_tokens": 5}},
        ]

    def test_openai_adapter_emits_deltas_and_assembler_builds_ready_call(self) -> None:
        from adapters.model.openai_chat import OpenAIChatAdapter

        adapter = OpenAIChatAdapter(base_url="http://127.0.0.1:9/v1",
                                    model="fake", api_key="k", stream=True)
        events: list[ModelEvent] = []
        ctx = ModelRequestContext(None, None, max_output_tokens=32,
                                  on_model_event=events.append)
        with mock.patch.object(adapter, "_stream_chunks",
                               return_value=iter(self._chunks())):
            response = adapter.complete_with_context(
                [{"role": "user", "content": "hi"}], ctx)
        self.assertIsInstance(response, ModelResponse)

        kinds = [event.kind for event in events]
        self.assertIn("text_delta", kinds)
        self.assertIn("reasoning_delta", kinds)
        self.assertIn("tool_delta", kinds)
        text = "".join(event.text for event in events if event.kind == "text_delta")
        self.assertEqual(text, "hello")
        start = [event for event in events
                 if event.kind == "tool_delta"
                 and event.payload.get("phase") == "start"
                 and event.payload.get("name") == "probe"]
        self.assertTrue(start)
        deltas = [event.payload.get("arguments_delta") for event in events
                  if event.kind == "tool_delta"
                  and event.payload.get("phase") == "delta"]
        self.assertEqual("".join(deltas), '{"q": "x"}')

        ready: list[ToolCall] = []
        assembler = IncrementalResponseAssembler(
            lambda event: ready.append(event.payload.get("call"))
            if event.kind == "tool_ready" else None,
            tool_specs=SPECS,
        )
        for event in events:
            if event.kind == "text_delta":
                assembler.feed_text(event.text)
            elif event.kind == "reasoning_delta":
                assembler.feed_reasoning(event.text)
            elif event.kind == "tool_delta":
                payload = event.payload
                if payload.get("phase") == "start":
                    assembler.start_tool(payload["index"],
                                         call_id=payload.get("id", ""),
                                         name=payload.get("name", ""))
                elif payload.get("phase") == "delta":
                    assembler.feed_tool_arguments(
                        payload["index"], payload.get("arguments_delta", ""))
        ready_calls = assembler.ready_calls
        self.assertEqual(len(ready_calls), 1)
        self.assertEqual(ready_calls[0].id, "call_9")
        self.assertEqual(ready_calls[0].name, "probe")
        self.assertEqual(dict(ready_calls[0].arguments), {"q": "x"})
        self.assertEqual(assembler.text, "hello")
        self.assertEqual(assembler.reasoning, "想")

        # reset 丢弃失败尝试的文本/推理/工具块，重放后可重新装配。
        assembler.reset()
        self.assertEqual(assembler.text, "")
        self.assertEqual(assembler.reasoning, "")
        self.assertEqual(assembler.ready_calls, ())
        self.assertEqual(assembler.tool_blocks(), ())
        assembler.feed_text("retry")
        self.assertEqual(assembler.text, "retry")


class RuntimeStreamingIntegrationTests(unittest.TestCase):
    def test_prestart_claims_only_final_read_only_prefix(self) -> None:
        class StatefulTools(StreamingTools):
            def __init__(self, events, snapshots):
                super().__init__()
                self.events = events
                self.snapshots = snapshots
                self.value = 0

            def execute(self, call: ToolCall) -> str:
                with self._lock:
                    if call.name == "mutate":
                        self.snapshots.append(
                            sorted(
                                event.payload["call_id"]
                                for event in self.events
                                if event.kind == "tool_tombstoned"
                            )
                        )
                        self.value = 1
                    return str(self.value)

        def run_case(streamed, final, specs=SPECS):
            class CaseModel(StreamingFakeModel):
                def complete_with_context(
                    self, messages: Sequence[Mapping[str, Any]],
                    request_context: ModelRequestContext | None,
                ) -> ModelResponse:
                    if self.turn:
                        return super().complete_with_context(messages, request_context)
                    self.turn += 1
                    for call in streamed:
                        payload = {"index": call.ordinal, "id": call.id, "name": call.name}
                        request_context.on_model_event(
                            ModelEvent("tool_delta", payload={**payload, "phase": "start"})
                        )
                        payload = {
                            **payload, "phase": "delta", "arguments_delta": '{"q":"x"}'
                        }
                        request_context.on_model_event(ModelEvent("tool_delta", payload=payload))
                    return ModelResponse(
                        text="", tool_calls=final, history_items=_history(*final),
                        finish_reason="tool_calls",
                    )

            events, snapshots = [], []
            tools = StatefulTools(events, snapshots)
            model = CaseModel()
            runtime = _runtime(model, tools, tool_specs=specs)
            runtime.add_event_listener(events.append)
            self.assertEqual(runtime.run().status, RunStatus.COMPLETED)

            def call_ids(kind):
                return tuple(
                    event.payload["call_id"] for event in events if event.kind == kind
                )

            outputs = tuple(
                item["output"]
                for message in model.requests[-1]
                if message["role"] == "user" and isinstance(message["content"], list)
                for item in message["content"]
            )
            return (
                call_ids("tool_call_prestarted"),
                call_ids("tool_call_prestart_consumed"),
                outputs, snapshots,
            )

        p0 = ToolCall("c0", "probe", {"q": "x"}, ordinal=0)
        p1 = ToolCall("c1", "probe", {"q": "x"}, ordinal=1)
        p2 = ToolCall("c2", "probe", {"q": "x"}, ordinal=2)
        w0 = ToolCall("c0", "mutate", {"q": "x"}, ordinal=0)
        w1 = ToolCall("c1", "mutate", {"q": "x"}, ordinal=1)
        safe_specs = dict(SPECS)
        safe_specs["mutate"] = ToolSpec(
            "mutate", required=("q",), effect=ToolEffect.WRITE, concurrent_safe=True
        )
        cases = [
            ("write-read", (w0, p1), (w0, p1), ((), (), ("1", "1")), False),
            ("out-of-order", (p1, w0), (w0, p1), ((), (), ("1", "1")), False),
            ("final-replacement", (p0, p1), (w0, p1), (("c0", "c1"), (), ("1", "1")), False),
            ("read-write-read", (p0, w1, p2), (p0, w1, p2),
             (("c0",), ("c0",), ("0", "1", "1")), False),
            ("concurrent-safe-write", (w0,), (w0,), ((), (), ("1",)), True),
        ]

        for name, streamed, final, expected, safe in cases:
            with self.subTest(name=name):
                specs = safe_specs if safe else SPECS
                started, consumed, outputs, snapshots = run_case(streamed, final, specs)
                self.assertEqual((started, consumed, outputs), expected)
                if name == "final-replacement":
                    self.assertEqual(snapshots, [["c0", "c1"]])

    def test_before_tool_hook_skips_prestart(self) -> None:
        from oi_core.contracts import ToolHookDecision

        for mode in ("reject", "rewrite"):
            with self.subTest(mode=mode):
                model = StreamingFakeModel()
                order = []

                def before(ctx):
                    order.append("hook")
                    if mode == "reject":
                        return ToolHookDecision(False, "blocked")
                    return ToolHookDecision(True, arguments={"q": "rewritten"})

                def on_execute(call):
                    order.append(call.arguments["q"])

                tools = StreamingTools(on_execute=on_execute)
                runtime = _runtime(
                    model, tools, hooks=RuntimeHooks(before_tool=before)
                )
                events = []
                runtime.add_event_listener(events.append)
                self.assertEqual(runtime.run().status, RunStatus.COMPLETED)
                self.assertEqual(order, ["hook"] if mode == "reject" else ["hook", "rewritten"])
                self.assertFalse(any(event.kind == "tool_call_prestarted" for event in events))
                item = next(
                    item for msg in model.requests[-1]
                    if msg["role"] == "user" and isinstance(msg["content"], list)
                    for item in msg["content"]
                )
                self.assertEqual(item["status"], "rejected" if mode == "reject" else "completed")
                if mode == "rewrite":
                    self.assertEqual(item["output"], "probe-result:rewritten")

    def test_stream_reset_clears_assembler_and_emits_event(self) -> None:
        runtime = _runtime(StreamingFakeModel(), StreamingTools())
        assembler = IncrementalResponseAssembler(tool_specs=SPECS)
        assembler.feed_text("stale-partial")
        runtime._current_assembler = assembler
        events: list[RuntimeEvent] = []
        runtime.add_event_listener(events.append)

        runtime._on_model_stream_event(ModelEvent("stream_reset"))

        self.assertEqual(assembler.text, "")
        self.assertIn("model_stream_reset", [event.kind for event in events])

    def test_readonly_tool_starts_before_model_response_returns(self) -> None:
        gate = threading.Event()
        model = StreamingFakeModel(gate=gate, midstream_wait=True)
        tools = StreamingTools(gate=gate, model=model)
        events: list[RuntimeEvent] = []
        runtime = _runtime(model, tools, max_parallel_tools=2)
        runtime.add_event_listener(events.append)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        # 核心证据：工具在模型流还没收尾时就已执行。
        self.assertTrue(model.tool_ran_before_response)
        self.assertEqual(tools.ran_while_model_blocked, [True])
        self.assertEqual([call_id for call_id, _ in tools.executed], ["call_1"])
        kinds = [event.kind for event in events]
        self.assertIn("model_text_delta", kinds)
        self.assertIn("model_reasoning_delta", kinds)
        self.assertIn("model_tool_call_delta", kinds)
        self.assertIn("tool_call_ready", kinds)
        self.assertIn("tool_call_prestarted", kinds)
        self.assertIn("tool_call_prestart_consumed", kinds)
        text_events = [event for event in events if event.kind == "model_text_delta"]
        joined = "".join(str(event.payload.get("text", "")) for event in text_events)
        self.assertIn("规划中", joined)
        # 工具结果进入第二轮请求，且只执行一次。
        self.assertEqual(len(model.requests), 2)
        self.assertIn("probe-result:x", str(model.requests[1]))
        self.assertEqual(runtime.termination_for(result).reason,
                         TerminationReason.COMPLETED)

    def test_rejected_response_tombstones_prestarted_tool_without_leak(self) -> None:
        gate = threading.Event()

        class BadModel(StreamingFakeModel):
            def complete_with_context(self, messages, request_context):
                self.turn = 1
                emit = getattr(request_context, "on_model_event", None)
                assert emit is not None
                emit(ModelEvent("tool_delta", payload={
                    "index": 0, "id": "call_1", "name": "probe", "phase": "start"}))
                emit(ModelEvent("tool_delta", payload={
                    "index": 0, "id": "call_1", "name": "probe", "phase": "delta",
                    "arguments_delta": '{"q": "x"}'}))
                self.tool_ran_before_response = gate.wait(timeout=2.0)
                self.response_returned_at = time.monotonic()
                # 协议违例：带工具调用却缺失 assistant 历史。
                return ModelResponse(text="", tool_calls=(
                    ToolCall("call_1", "probe", {"q": "x"}),), history_items=())

        model = BadModel(gate=gate)
        tools = StreamingTools(gate=gate, model=model)
        events: list[RuntimeEvent] = []
        runtime = _runtime(model, tools)
        runtime.add_event_listener(events.append)

        result = runtime.run()

        self.assertNotEqual(result.status, RunStatus.COMPLETED)
        self.assertTrue(model.tool_ran_before_response)
        # 工具确实提前跑过一次，但结果必须被墓碑废弃且绝不进消息。
        self.assertEqual([call_id for call_id, _ in tools.executed], ["call_1"])
        self.assertFalse(any(message.get("role") == "tool"
                             for message in result.messages))
        self.assertNotIn("probe-result:x", str(result.messages))
        tombstoned = [event for event in events if event.kind == "tool_tombstoned"]
        self.assertTrue(tombstoned)
        self.assertEqual(tombstoned[0].payload.get("reason"), "response_rejected")
        termination = runtime.termination_for(result)
        self.assertIn("call_1", termination.tombstones)
        self.assertIn(termination.reason, (TerminationReason.PROTOCOL_ERROR,
                                           TerminationReason.TOMBSTONED))

    def test_non_parallel_tool_never_prestarts(self) -> None:
        class WriteModel:
            def __init__(self) -> None:
                self.turn = 0

            def complete(self, messages):
                self.turn += 1
                if self.turn == 1:
                    call = ToolCall("w1", "mutate", {"q": "x"})
                    return ModelResponse(
                        text="write", tool_calls=(call,),
                        history_items=_history(call), finish_reason="tool_calls")
                return ModelResponse(text="done", history_items=(
                    {"role": "assistant", "content": "done"},))

            def complete_with_context(self, messages, request_context):
                emit = getattr(request_context, "on_model_event", None)
                if self.turn == 0 and emit is not None:
                    emit(ModelEvent("tool_delta", payload={
                        "index": 0, "id": "w1", "name": "mutate",
                        "phase": "start"}))
                    emit(ModelEvent("tool_delta", payload={
                        "index": 0, "id": "w1", "name": "mutate", "phase": "delta",
                        "arguments_delta": '{"q": "x"}'}))
                return self.complete(messages)

            @staticmethod
            def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
                return StreamingTools.format_tool_results(results)

        events: list[RuntimeEvent] = []
        tools = StreamingTools()
        runtime = _runtime(WriteModel(), tools)
        runtime.add_event_listener(events.append)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertEqual([call_id for call_id, _ in tools.executed], ["w1"])
        kinds = [event.kind for event in events]
        self.assertIn("tool_call_ready", kinds)
        self.assertNotIn("tool_call_prestarted", kinds)
        self.assertNotIn("tool_call_prestart_consumed", kinds)


if __name__ == "__main__":
    unittest.main()