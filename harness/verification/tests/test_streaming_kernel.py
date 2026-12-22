"""E1 流式内核原语验收：有界背压、流式工具执行、增量装配、事件流驱动。

覆盖：
- A12：gap/overflow/closed 信号带内保序，关键帧不丢，信用窗口反压阻塞与唤醒；
- A10/A16：四阶段 queued→executing→completed→yielded，按请求顺序产出，
  进度旁路，墓碑不泄漏，流式回退废弃未产出槽位；
- A11：增量 tool 参数 JSON 收齐即校验并产出 ToolCall，畸形 fail-closed；
- A1：RunEventStream 逐事件消费、暂停/恢复、取消、结束与 result。
"""
from __future__ import annotations

import json
import threading
import time
import unittest

from hypothesis import given, settings, strategies as st

from oi_core.contracts import (
    ModelEvent,
    ModelResponse,
    ProtocolError,
    RunStatus,
    RuntimeEvent,
    ToolCall,
    ToolResult,
)
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.engine.streaming import (
    BoundedEventFeed,
    EventStreamState,
    FeedSignal,
    IncrementalResponseAssembler,
    RunEventStream,
    StreamingProgress,
    StreamingToolExecutor,
    TombstoneCall,
    ToolPhase,
    tombstones_from,
    yieldable_results,
)
from oi_core.tools import ToolSpec

PROBE_SPECS = {
    "probe": ToolSpec(name="probe", required=("q",), read_only=True,
                      parallel_safe=True),
}


def _result(call: ToolCall, output: str = "ok") -> ToolResult:
    return ToolResult(call.id, call.name, output)


class BoundedFeedTests(unittest.TestCase):
    def test_gap_signal_records_dropped_noncritical_frames(self) -> None:
        feed = BoundedEventFeed(capacity=3, hard_limit=10, credit_window=3)
        for index in range(3):
            self.assertEqual(feed.publish({"n": index}), "delivered")
        # 第 4 帧触发淘汰最旧帧，gap 信号先于新帧入队。
        self.assertEqual(feed.publish({"n": 3}), "delivered")
        items = feed.drain()
        self.assertEqual(items[0], {"n": 1})
        self.assertEqual(items[1], {"n": 2})
        gap = items[2]
        self.assertIsInstance(gap, FeedSignal)
        self.assertEqual(gap.kind, "gap")
        self.assertEqual(gap.dropped, 1)
        self.assertEqual(items[3], {"n": 3})
        stats = feed.stats()
        self.assertEqual(stats.dropped, 1)
        self.assertEqual(stats.gaps, 1)
        self.assertFalse(stats.overflowed)

    def test_critical_frames_never_dropped(self) -> None:
        feed = BoundedEventFeed(capacity=2, hard_limit=5, credit_window=2)
        feed.publish("a")
        feed.publish("critical-1", critical=True)
        feed.publish("b")
        feed.publish("critical-2", critical=True)
        items = feed.drain()
        self.assertIn("critical-1", items)
        self.assertIn("critical-2", items)

    def test_hard_limit_overflow_closes_source_lost(self) -> None:
        feed = BoundedEventFeed(capacity=2, hard_limit=3, credit_window=2)
        feed.publish("a")
        feed.publish("b")
        feed.publish("c")  # 达到硬上限 → overflow 关闭
        self.assertTrue(feed.closed)
        self.assertEqual(feed.close_reason, "source_lost")
        self.assertEqual(feed.publish("late"), "closed")
        items = feed.drain()
        overflow = [item for item in items if isinstance(item, FeedSignal)
                    and item.kind == "overflow"]
        self.assertEqual(len(overflow), 1)
        self.assertEqual(overflow[0].reason, "source_lost")
        self.assertEqual(overflow[0].dropped, 3)
        self.assertTrue(feed.stats().overflowed)

    def test_blocking_publish_applies_credit_backpressure(self) -> None:
        feed = BoundedEventFeed(capacity=10, hard_limit=20, credit_window=2)
        outcomes: list[str] = []

        def producer() -> None:
            for index in range(3):
                outcomes.append(feed.publish(index, block=True))

        thread = threading.Thread(target=producer)
        thread.start()
        time.sleep(0.15)
        # 信用窗口 2 用完后，生产端阻塞，第三帧未投递。
        self.assertEqual(len(outcomes), 2)
        self.assertTrue(thread.is_alive())
        self.assertEqual(feed.take(timeout=0.1), 0)
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outcomes, ["delivered", "delivered", "delivered"])
        self.assertGreaterEqual(feed.stats().backpressure_waits, 1)

    def test_blocking_publish_timeout_and_close_wakeups(self) -> None:
        feed = BoundedEventFeed(capacity=5, hard_limit=10, credit_window=1)
        self.assertEqual(feed.publish("a", block=True), "delivered")
        self.assertEqual(feed.publish("b", block=True, timeout=0.05),
                         "backpressure_timeout")
        outcomes: list[str] = []
        waiter = threading.Thread(
            target=lambda: outcomes.append(feed.publish("c", block=True)))
        waiter.start()
        time.sleep(0.1)
        self.assertTrue(waiter.is_alive())
        feed.close("finished")
        waiter.join(timeout=2.0)
        self.assertEqual(outcomes, ["closed"])

    def test_abort_check_stops_blocking_publish(self) -> None:
        flag = threading.Event()
        feed = BoundedEventFeed(capacity=5, hard_limit=10, credit_window=1,
                                abort_check=flag.is_set)
        feed.publish("a", block=True)
        flag.set()
        self.assertEqual(feed.publish("b", block=True), "aborted")

    @settings(max_examples=40, deadline=None)
    @given(st.lists(st.tuples(st.booleans(), st.booleans()), min_size=1, max_size=40))
    def test_property_critical_never_dropped_and_counts_consistent(
            self, ops: list[tuple[bool, bool]]) -> None:
        feed = BoundedEventFeed(capacity=4, hard_limit=8, credit_window=4)
        published_critical: list[str] = []
        delivered: list[str] = []
        for index, (is_critical, consume) in enumerate(ops):
            if feed.closed:
                break
            item = f"e{index}"
            outcome = feed.publish(item, critical=is_critical)
            if is_critical and outcome == "delivered":
                published_critical.append(item)
            if consume:
                entry = feed.take(timeout=0.0)
                if isinstance(entry, str):
                    delivered.append(entry)
        while True:
            entry = feed.take(timeout=0.0)
            if entry is None:
                break
            if isinstance(entry, str):
                delivered.append(entry)
        for item in published_critical:
            self.assertIn(item, delivered)
        stats = feed.stats()
        self.assertLessEqual(stats.taken, stats.published)


class StreamingToolExecutorTests(unittest.TestCase):
    def test_four_phases_and_request_order_yield(self) -> None:
        transitions: list[tuple[str, str]] = []
        executor = StreamingToolExecutor(
            max_workers=3,
            on_transition=lambda cid, phase: transitions.append((cid, phase.value)))
        gates = {name: threading.Event() for name in ("a", "b", "c")}
        calls = [ToolCall(id=name, name="probe", arguments={"q": name}, ordinal=i)
                 for i, name in enumerate(("a", "b", "c"))]

        def runner(name: str):
            def run() -> ToolResult:
                gates[name].wait(timeout=2.0)
                return _result(calls[0] if name == "a" else
                               calls[1] if name == "b" else calls[2], f"out-{name}")
            return run

        for call in calls:
            executor.enqueue(call, runner(call.id), start_immediately=True)
        self.assertEqual(executor.phase_of("a"), ToolPhase.EXECUTING)
        # 后两个先完成也不能越过队首 a 产出。
        gates["c"].set()
        gates["b"].set()
        time.sleep(0.1)
        self.assertEqual(executor.poll_ready(), [])
        gates["a"].set()
        executor.wait_all(timeout=2.0)
        results = executor.poll_ready()
        self.assertEqual([item.output for item in results], ["out-a", "out-b", "out-c"])
        self.assertEqual(executor.phase_of("a"), ToolPhase.YIELDED)
        pairs = dict((cid, phase) for cid, phase in transitions if cid == "a")
        self.assertIn(ToolPhase.EXECUTING.value, [p for _, p in transitions])
        self.assertIn((ToolPhase.COMPLETED.value), [p for cid, p in transitions if cid == "a"])
        self.assertIn((ToolPhase.YIELDED.value), [p for cid, p in transitions if cid == "a"])
        self.assertTrue(pairs)
        executor.close()

    def test_eager_start_before_other_calls_arrive(self) -> None:
        started = threading.Event()
        executor = StreamingToolExecutor(max_workers=2)
        call = ToolCall(id="fast", name="probe", arguments={"q": "x"})
        release = threading.Event()

        def run() -> ToolResult:
            started.set()
            release.wait(timeout=2.0)
            return _result(call, "early")

        executor.enqueue(call, run, start_immediately=True)
        self.assertTrue(started.wait(timeout=1.0), "安全工具应在入队时立即起跑")
        release.set()
        self.assertEqual(executor.next_ready(timeout=2.0).output, "early")
        executor.close()

    def test_progress_bypasses_order_barrier(self) -> None:
        seen: list[StreamingProgress] = []
        executor = StreamingToolExecutor(max_workers=2, on_progress=seen.append)
        slow = ToolCall(id="slow", name="probe", arguments={"q": "1"})
        fast = ToolCall(id="fast", name="probe", arguments={"q": "2"})
        gate = threading.Event()
        executor.enqueue(slow, lambda: (gate.wait(timeout=2.0), _result(slow, "s"))[1])
        executor.enqueue(fast, lambda: _result(fast, "f"))
        executor.start("slow")
        executor.start("fast")
        self.assertTrue(executor.progress("slow", "half way"))
        self.assertFalse(executor.progress("missing", "x"))
        self.assertEqual(seen[0].call_id, "slow")
        self.assertEqual(seen[0].text, "half way")
        self.assertEqual(executor.progress_of("slow"), ("half way",))
        gate.set()
        self.assertTrue(executor.wait_all(timeout=2.0))
        items = executor.poll_ready()
        self.assertEqual([item.call_id for item in items], ["slow", "fast"])
        executor.close()

    def test_discard_marks_tombstone_and_never_leaks_result(self) -> None:
        executor = StreamingToolExecutor(max_workers=2)
        running = ToolCall(id="run", name="probe", arguments={"q": "r"})
        queued = ToolCall(id="queued", name="probe", arguments={"q": "q"})
        gate = threading.Event()
        queued_ran = threading.Event()

        def run_queued() -> ToolResult:
            queued_ran.set()
            return _result(queued, "should-not-run")

        executor.enqueue(running, lambda: (gate.wait(timeout=2.0), _result(running, "late"))[1])
        executor.enqueue(queued, run_queued)
        executor.start("run")
        self.assertTrue(executor.discard("queued", "fallback"))
        self.assertFalse(executor.discard("queued", "again"))
        # 流式回退：把执行中的 running 也废弃；它返回的结果必须被忽略。
        self.assertTrue(executor.discard("run", "fallback"))
        gate.set()
        items = executor.poll_ready()
        self.assertEqual(len(items), 2)
        self.assertTrue(all(isinstance(item, TombstoneCall) for item in items))
        self.assertEqual([item.call_id for item in items], ["run", "queued"])
        self.assertEqual(yieldable_results(items), [])
        self.assertEqual(len(tombstones_from(items)), 2)
        self.assertFalse(queued_ran.is_set())
        self.assertEqual(len(executor.tombstones()), 2)
        executor.close()

    def test_discard_unyielded_keeps_already_yielded_results(self) -> None:
        executor = StreamingToolExecutor(max_workers=2)
        first = ToolCall(id="first", name="probe", arguments={"q": "1"})
        second = ToolCall(id="second", name="probe", arguments={"q": "2"})
        executor.enqueue(first, lambda: _result(first, "one"), start_immediately=True)
        executor.enqueue(second, lambda: _result(second, "two"))
        self.assertEqual(executor.next_ready(timeout=2.0).output, "one")
        self.assertEqual(executor.discard_unyielded("fallback"), 1)
        items = executor.poll_ready()
        self.assertEqual(len(items), 1)
        self.assertIsInstance(items[0], TombstoneCall)
        self.assertEqual(items[0].call_id, "second")
        executor.close()

    def test_sibling_cancel_signal_set_on_fatal_failure(self) -> None:
        executor = StreamingToolExecutor(
            max_workers=2,
            cancels_siblings=lambda call, result: result.side_effect_unknown)
        bad = ToolCall(id="bad", name="probe", arguments={"q": "x"})
        executor.enqueue(bad, lambda: ToolResult(
            bad.id, bad.name, "", "failed", "boom", side_effect_unknown=True),
            start_immediately=True)
        executor.wait_all(timeout=2.0)
        self.assertTrue(executor.sibling_cancel.is_set())
        executor.close()

    def test_runner_exception_becomes_failed_result(self) -> None:
        executor = StreamingToolExecutor(max_workers=1)
        call = ToolCall(id="boom", name="probe", arguments={"q": "x"})

        def explode() -> ToolResult:
            raise RuntimeError("runner exploded")

        executor.enqueue(call, explode, start_immediately=True)
        result = executor.next_ready(timeout=2.0)
        self.assertEqual(result.status, "failed")
        self.assertIn("runner exploded", result.error)
        executor.close()


class IncrementalAssemblerTests(unittest.TestCase):
    def test_text_deltas_emit_events_and_accumulate(self) -> None:
        events: list[ModelEvent] = []
        assembler = IncrementalResponseAssembler(events.append)
        assembler.feed_text("hel")
        assembler.feed_text("lo")
        assembler.feed_reasoning("think")
        self.assertEqual(assembler.text, "hello")
        self.assertEqual(assembler.reasoning, "think")
        self.assertEqual([event.kind for event in events],
                         ["text_delta", "text_delta", "reasoning_delta"])
        self.assertEqual(events[0].text, "hel")

    def test_tool_arguments_validated_when_json_completes(self) -> None:
        events: list[ModelEvent] = []
        assembler = IncrementalResponseAssembler(
            events.append, tool_specs=PROBE_SPECS)
        assembler.start_tool(0, call_id="call_1", name="probe")
        self.assertIsNone(assembler.feed_tool_arguments(0, '{"q": "he'))
        self.assertEqual(assembler.ready_calls, ())
        call = assembler.feed_tool_arguments(0, 'llo"}')
        self.assertIsNotNone(call)
        self.assertEqual(call.id, "call_1")
        self.assertEqual(call.arguments, {"q": "hello"})
        self.assertEqual(call.ordinal, 0)
        self.assertEqual(assembler.ready_calls, (call,))
        ready_events = [event for event in events if event.kind == "tool_ready"]
        self.assertEqual(len(ready_events), 1)
        self.assertEqual(ready_events[0].payload["call_id"], "call_1")
        # 完成后多余增量忽略，不重复产出。
        self.assertIsNone(assembler.feed_tool_arguments(0, '{"q": "other"}'))
        self.assertEqual(assembler.ready_calls, (call,))
        block = assembler.tool_blocks()[0]
        self.assertTrue(block.ready)

    def test_invalid_arguments_fail_closed_without_ready_call(self) -> None:
        events: list[ModelEvent] = []
        assembler = IncrementalResponseAssembler(
            events.append, tool_specs=PROBE_SPECS)
        assembler.start_tool(0, call_id="call_1", name="probe")
        # 缺少必填字段 q。
        self.assertIsNone(assembler.feed_tool_arguments(0, '{"other": 1}'))
        self.assertEqual(assembler.ready_calls, ())
        block = assembler.tool_blocks()[0]
        self.assertIn("missing required fields", block.error)
        self.assertTrue(any(event.kind == "tool_delta"
                            and event.payload.get("phase") == "error" for event in events))

    def test_non_object_and_malformed_json_rejected(self) -> None:
        assembler = IncrementalResponseAssembler(tool_specs=PROBE_SPECS)
        assembler.start_tool(0, call_id="a", name="probe")
        self.assertIsNone(assembler.feed_tool_arguments(0, "[1, 2]"))
        self.assertIn("JSON object", assembler.tool_blocks()[0].error)
        assembler.start_tool(1, call_id="b", name="probe")
        self.assertIsNone(assembler.feed_tool_arguments(1, "{not json}"))
        self.assertIn("invalid tool arguments JSON", assembler.tool_blocks()[1].error)

    def test_finish_emits_block_done_and_usage(self) -> None:
        events: list[ModelEvent] = []
        assembler = IncrementalResponseAssembler(events.append)
        assembler.add_usage({"prompt_tokens": 3})
        event = assembler.finish("tool_calls")
        self.assertEqual(event.kind, "block_done")
        self.assertEqual(event.payload["finish_reason"], "tool_calls")
        self.assertTrue(assembler.finished)
        self.assertEqual(assembler.finish_reason, "tool_calls")
        self.assertEqual(assembler.usage, {"prompt_tokens": 3})

    def test_oversized_argument_stream_is_cut(self) -> None:
        assembler = IncrementalResponseAssembler(
            max_argument_chars=16, tool_specs=PROBE_SPECS)
        assembler.start_tool(0, call_id="a", name="probe")
        self.assertIsNone(assembler.feed_tool_arguments(0, "x" * 20))
        self.assertIn("streaming limit", assembler.tool_blocks()[0].error)

    def test_model_event_payload_is_frozen(self) -> None:
        event = ModelEvent("tool_delta", payload={"phase": "delta"})
        with self.assertRaises(TypeError):
            event.payload["phase"] = "other"  # type: ignore[index]
        with self.assertRaises(ProtocolError):
            ModelEvent("unknown_kind")


class FakeModel:
    def __init__(self, script: list[ModelResponse], *, delay: float = 0.0,
                 wait_cancel: bool = False) -> None:
        self.script = list(script)
        self.delay = delay
        self.wait_cancel = wait_cancel
        self.calls = 0

    def complete_with_context(self, messages, request_context):
        self.calls += 1
        if self.wait_cancel:
            request_context.cancel_event.wait(timeout=5.0)
            return ModelResponse(text="cancelled", history_items=(
                {"role": "assistant", "content": "cancelled"},))
        if self.delay:
            time.sleep(self.delay)
        return self.script.pop(0)

    def complete(self, messages):
        return self.complete_with_context(messages, None)

    @staticmethod
    def format_tool_results(results):
        return [{"role": "tool", "tool_call_id": item.call_id,
                 "content": item.output} for item in results]

    @staticmethod
    def estimate_request_tokens(messages, max_output_tokens: int = 0) -> int:
        return 1


class FakeTools:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, call: ToolCall) -> ToolResult:
        self.executed.append(call.id)
        return ToolResult(call.id, call.name, "tool-ok")


def _runtime(script: list[ModelResponse], **kwargs) -> AgentRuntime:
    from oi_core.policy import AllowAllPolicy
    return AgentRuntime(
        FakeModel(script, delay=kwargs.pop("delay", 0.0),
                  wait_cancel=kwargs.pop("wait_cancel", False)),
        FakeTools(), [{"role": "user", "content": "hi"}],
        tool_specs=PROBE_SPECS, policy=AllowAllPolicy(), **kwargs)


class RunEventStreamTests(unittest.TestCase):
    def test_events_stream_to_consumer_in_order_and_result_completes(self) -> None:
        runtime = _runtime([
            ModelResponse(
                tool_calls=(ToolCall(id="c1", name="probe", arguments={"q": "x"}),),
                history_items=({"role": "assistant", "content": "call"},)),
            ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},)),
        ])
        stream = RunEventStream(runtime, capacity=50, hard_limit=100, credit_window=50)
        self.assertEqual(stream.state, EventStreamState.CREATED)
        events = list(stream)
        result = stream.result(timeout=2.0)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        kinds = [event.kind for event in events if isinstance(event, RuntimeEvent)]
        self.assertIn("tool_started", kinds)
        self.assertIn("tool_completed", kinds)
        self.assertIn("run_summary", kinds)
        sequences = [event.sequence for event in events
                     if isinstance(event, RuntimeEvent)]
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(stream.state, EventStreamState.FINISHED)
        self.assertIn(EventStreamState.RUNNING, stream.state_log)
        self.assertIn(EventStreamState.FINISHED, stream.state_log)

    def test_pause_blocks_consumption_until_resume(self) -> None:
        runtime = _runtime([ModelResponse(
            text="done", history_items=({"role": "assistant", "content": "done"},))],
            delay=0.3)
        stream = RunEventStream(runtime, capacity=20, hard_limit=50, credit_window=20)
        stream.start()
        self.assertTrue(stream.pause())
        self.assertEqual(stream.state, EventStreamState.PAUSED)
        self.assertFalse(stream.pause())
        resumed = threading.Event()

        def resume_soon() -> None:
            time.sleep(0.1)
            resumed.set()
            stream.resume()

        threading.Thread(target=resume_soon).start()
        first = stream.next(timeout=2.0)
        self.assertIsNotNone(first)
        self.assertTrue(resumed.is_set())
        self.assertEqual(stream.state, EventStreamState.RUNNING)
        stream.close()

    def test_cancel_propagates_to_runtime_and_closes_stream(self) -> None:
        runtime = _runtime([], wait_cancel=True, deadline=time.monotonic() + 30.0)
        stream = RunEventStream(runtime, capacity=10, hard_limit=20, credit_window=10)
        stream.start()
        time.sleep(0.1)
        self.assertTrue(stream.cancel())
        result = stream.result(timeout=3.0)
        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertEqual(stream.state, EventStreamState.CLOSED)
        stream.close()

    def test_slow_consumer_backpressure_then_resume(self) -> None:
        script = [ModelResponse(
            tool_calls=tuple(
                ToolCall(id=f"c{i}", name="probe", arguments={"q": str(i)},
                         ordinal=i) for i in range(3)),
            history_items=({"role": "assistant", "content": "calls"},)),
            ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},))]
        runtime = _runtime(script)
        stream = RunEventStream(runtime, capacity=8, hard_limit=50, credit_window=2)
        stream.start()
        time.sleep(0.2)
        # 信用窗口 2 已用尽，运行线程应阻塞在投递点，尚未完成。
        self.assertIsNone(stream.result_value)
        self.assertLessEqual(len(stream._feed), 2)
        drained = []
        while True:
            item = stream.next(timeout=0.2)
            if item is None:
                if stream.result_value is not None:
                    break
                continue
            drained.append(item)
            if stream.state is EventStreamState.FINISHED and len(stream._feed) == 0:
                break
        result = stream.result(timeout=2.0)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertGreater(len(drained), 2)
        self.assertGreaterEqual(stream.feed_stats.backpressure_waits, 1)
        stream.close()

    def test_close_after_finish_is_idempotent(self) -> None:
        runtime = _runtime([ModelResponse(text="done", history_items=(
            {"role": "assistant", "content": "done"},))])
        stream = RunEventStream(runtime).start()
        result = stream.result(timeout=2.0)
        self.assertEqual(result.status, RunStatus.COMPLETED)
        stream.close()
        stream.close()
        self.assertEqual(stream.state, EventStreamState.CLOSED)


if __name__ == "__main__":
    unittest.main()