"""Concurrency stress tests for AgentRuntime._emit and _flush_event_buffer."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading

from oi_core.contracts import ModelResponse, RunStatus, RuntimeEvent, ToolCall
from oi_core.engine.adapters import RuntimeHooks
from oi_core.engine.runtime import AgentRuntime
from oi_core.policy import AllowAllPolicy
from oi_core.storage import SQLiteRuntimeStore
from oi_core.tools import ToolEffect, ToolSpec


class _ParallelModel:
    def __init__(self, responses: list[ModelResponse]) -> None:
        self._responses = list(responses)

    def complete(self, _messages):
        return self._responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return (
            {
                "role": "user",
                "content": [
                    {
                        "id": result.call_id,
                        "name": result.name,
                        "status": result.status,
                        "output": result.output,
                    }
                    for result in results
                ],
            },
        )


def test_parallel_tool_calls_with_event_batching_and_critical_events(tmp_path):
    store = SQLiteRuntimeStore(tmp_path / "runtime.sqlite3")
    try:
        store.create_session("s1", {})
        spec = ToolSpec(
            "probe_read",
            required=("idx",),
            effect=ToolEffect.READ,
            read_only=True,
            parallel_safe=True,
        )
        per_turn = 12
        turns = 2
        total_calls = per_turn * turns
        model = _ParallelModel([
            *[
                ModelResponse(
                    tool_calls=tuple(
                        ToolCall(
                            f"c{turn}_{i}",
                            "probe_read",
                            {"idx": str(turn * per_turn + i)},
                            ordinal=i,
                        )
                        for i in range(per_turn)
                    ),
                    history_items=({"role": "assistant", "content": f"batch-{turn}"},),
                )
                for turn in range(turns)
            ],
            ModelResponse(
                text="done",
                history_items=({"role": "assistant", "content": "done"},),
            ),
        ])

        hook_events: list[RuntimeEvent] = []
        hook_lock = threading.Lock()
        barrier = threading.Barrier(6)
        runtime_ref: list[AgentRuntime] = []

        class _ConcurrentTools:
            def execute(self, call: ToolCall) -> str:
                idx = int(call.arguments["idx"])
                if idx % per_turn < 6:
                    barrier.wait(timeout=5)
                rt = runtime_ref[0]
                rt.emit_event("probe_tick", idx=idx)
                if idx % 4 == 0:
                    rt.emit_event("checkpoint_failed", trigger="tool", error=f"e{idx}")
                return f"ok:{idx}"

        def on_event(event: RuntimeEvent) -> None:
            with hook_lock:
                hook_events.append(event)

        rt = AgentRuntime(
            model,
            _ConcurrentTools(),
            [{"role": "user", "content": "go"}],
            tool_specs={"probe_read": spec},
            hooks=RuntimeHooks(on_event=on_event),
            session_id="s1",
            max_parallel_tools=6,
            journal=store,
            policy=AllowAllPolicy(),
            event_batch_size=3,
        )
        runtime_ref.append(rt)

        result = rt.run()
        assert result.status == RunStatus.COMPLETED
        assert rt._journal_error == ""
        assert rt._dropped_events == 0

        db_events = store.list_events("s1")
        seqs = [event["sequence"] for event in db_events]
        assert seqs == list(range(1, len(db_events) + 1))
        assert len({event["event_id"] for event in db_events}) == len(db_events)

        kinds = [event["kind"] for event in db_events]
        assert kinds.count("tool_authorization_rechecked") == total_calls
        assert kinds.count("probe_tick") == total_calls
        assert kinds.count("checkpoint_failed") == len(range(0, total_calls, 4))
    finally:
        store.close()


def test_direct_concurrent_emit_and_flush_race(tmp_path):
    store = SQLiteRuntimeStore(tmp_path / "direct.sqlite3")
    try:
        store.create_session("s1", {})
        spec = ToolSpec("noop", required=(), effect=ToolEffect.READ, read_only=True)

        class _DummyTools:
            def execute(self, _call: ToolCall) -> str:
                return "ok"

        rt = AgentRuntime(
            _ParallelModel([]),
            _DummyTools(),
            [{"role": "user", "content": "go"}],
            tool_specs={"noop": spec},
            session_id="s1",
            journal=store,
            policy=AllowAllPolicy(),
            event_batch_size=3,
        )
        store.begin_run("s1", rt.run_id)

        workers = 8
        per_worker = 40
        barrier = threading.Barrier(workers)

        def worker(tid: int) -> None:
            barrier.wait(timeout=5)
            for idx in range(per_worker):
                if idx % 5 == 0:
                    rt._emit("model_fallback", tid=tid, idx=idx)
                else:
                    rt._emit("model_started", tid=tid, idx=idx)
                if idx % 7 == 0:
                    rt._flush_event_buffer()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(worker, tid) for tid in range(workers)]:
                future.result()

        rt._flush_event_buffer()

        assert rt._journal_error == ""
        assert rt._dropped_events == 0

        db_events = store.list_events("s1")
        emitted = [event for event in db_events if event["kind"] != "run_started"]
        assert len(emitted) == workers * per_worker
        seqs = [event["sequence"] for event in db_events]
        assert seqs == list(range(1, len(db_events) + 1))
        assert len({event["event_id"] for event in db_events}) == len(db_events)
    finally:
        store.close()
