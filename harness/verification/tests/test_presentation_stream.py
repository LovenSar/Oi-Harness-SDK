"""Presentation contracts exercised through the runtime and actual page handlers."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from oi_core import AgentRuntime, RunStatus, RuntimeEvent, RuntimeHooks
from oi_core.contracts import ModelEvent, ModelResponse, ToolCall, ToolResult
from oi_core.engine import RunEventStream
from oi_core.presentation import (
    BatchSummary, MessageCommitted, MessageDelta, MessageTombstone,
    batch_payload, present,
)
from harness.tools.web_chat.server import ChatSession, EventHub
from harness.verification.tests.test_web_chat import _run_page_actions, ScriptedStream
from harness.verification.tests.test_web_chat_anthropic import make_adapter


def event(kind, **data):
    return RuntimeEvent("id", "s", "r", "t", 1, kind, data)


def test_closed_union_with_raw_extension_and_bad_payload():
    assert present(event("extension", text="x")) is None
    assert present(event("model_text_delta", message_id="m", text=4)) is None
    assert present(event("tool_batch_summary", items=[None], summary="x")) is None
    view = present(event("model_text_delta", message_id="m", text="x"))
    assert isinstance(view, MessageDelta) and view.channel == "content"


class Replay:
    def complete_with_context(self, messages, context):
        emit = context.on_model_event
        emit(ModelEvent("reasoning_delta", "scratch"))
        emit(ModelEvent("text_delta", "stale"))
        emit(ModelEvent("stream_reset"))
        emit(ModelEvent("stream_reset"))
        emit(ModelEvent("text_delta", "new"))
        return ModelResponse(text="new")


def run_stream(model, **options):
    a = AgentRuntime(model, object(), [{"role": "user", "content": "go"}], **options)
    stream = RunEventStream(a, credit_window=1)
    try:
        frames = [e for e in stream if isinstance(e, RuntimeEvent)]
        result = stream.result(2)
    finally:
        stream.close()
    assert [e.sequence for e in frames] == sorted({e.sequence for e in frames})
    return result, [present(e) for e in frames]


@pytest.mark.parametrize("diagnostics", [True, False])
def test_reset_targets_exactly_one_draft(diagnostics):
    result, views = run_stream(Replay(), diagnostics=diagnostics)
    assert result.status is RunStatus.COMPLETED
    changes = [v for v in views if isinstance(v, (MessageDelta, MessageTombstone, MessageCommitted))]
    assert [type(v) for v in changes] == [
        MessageDelta, MessageDelta, MessageTombstone, MessageDelta, MessageCommitted]
    assert changes[0].message_id == changes[1].message_id == changes[2].message_id
    assert changes[3].message_id == changes[4].message_id != changes[0].message_id
    assert "stale" not in str(result.messages)


@pytest.mark.parametrize("mode", ["raise", "blocked", "missing_history"])
def test_rejected_drafts_are_retracted(mode):
    class Rejected:
        def complete_with_context(self, messages, context):
            context.on_model_event(ModelEvent("text_delta", "stale"))
            if mode == "raise":
                raise ValueError("interrupted")
            if mode == "blocked":
                return ModelResponse(text="refusal", blocked=True)
            return ModelResponse(tool_calls=(ToolCall("x", "probe", {}),))

    result, views = run_stream(Rejected())
    assert result.status is not RunStatus.COMPLETED
    assert sum(isinstance(v, MessageTombstone) for v in views) == 1
    assert not any(isinstance(v, MessageCommitted) for v in views)


def test_batch_is_deterministic_ordered_metadata_only():
    results = [ToolResult("a", "fetch", "unrelated content"),
               ToolResult("b", "fetch", "", status="failed", side_effect_unknown=True),
               ToolResult("c", "save", "", status="approval_required")]
    payload = batch_payload(results)
    assert "unrelated content" not in str(payload)
    assert payload == batch_payload(results)
    summary = present(event("tool_batch_summary", **payload))
    assert isinstance(summary, BatchSummary)
    assert [v.call_id for v in summary.items] == ["a", "b", "c"]
    assert "待核实" in summary.summary and "待审批" in summary.summary


def test_batch_only_after_successful_results_commit():
    class Reader:
        def complete(self, messages):
            if any(m["role"] == "tool" for m in messages):
                return ModelResponse(text="file.py:1")
            call = ToolCall("a", "read_lines", dict(path="file.py", start=1, end=1))
            return ModelResponse(tool_calls=(call,), history_items=(
                dict(role="assistant", content="", tool_calls=[dict(id="a", name=call.name,
                                                                   arguments=dict(call.arguments))]),))

        def format_tool_results(self, results):
            if reject:
                raise ValueError("format")
            return [dict(role="tool", tool_call_id=r.call_id, content=r.output) for r in results]

    for reject in (False, True):
        a = AgentRuntime(Reader(), sources={"file.py": "one"},
                         messages=[dict(role="user", content="read")], max_turns=2)
        events = []
        a.add_event_listener(events.append)
        r = a.run()
        assert (r.status is RunStatus.COMPLETED) == (not reject), r.error
        assert sum(e.kind == "tool_batch_summary" for e in events) == int(not reject)
        assert "tool_batch_summary" not in repr(r.messages)


def test_concurrent_delivery_and_recursive_probes_are_bounded():
    seen = []
    entered, release = threading.Event(), threading.Event()

    def listener(e):
        if e.kind == "first":
            entered.set()
            assert release.wait(2)
        seen.append(e.sequence)
        a.emit_event("probe")

    a = AgentRuntime(Replay(), object(), [], hooks=RuntimeHooks(on_event=lambda _: a.emit_event("hook")))
    a.add_event_listener(listener)
    with ThreadPoolExecutor(4) as pool:
        first = pool.submit(a.emit_event, "first")
        assert entered.wait(1)
        rest = [pool.submit(a.emit_event, "other") for _ in range(3)]
        release.set()
        for job in [first, *rest]:
            job.result(3)
    assert seen == list(range(1, 13))


@pytest.mark.parametrize("batch", [1, 3])
def test_tombstone_survives_failed_journal_copy(batch):
    class Unavailable:
        def append_event(self, event):
            raise OSError("offline")

        append_events = append_event

    a = AgentRuntime(Replay(), object(), [], journal=Unavailable(), event_batch_size=batch)
    events = []
    a.add_event_listener(events.append)
    a._draft()
    a._finish_draft("stream_reset")
    assert [e.kind for e in events] == ["message_tombstoned"]
    assert a._dropped_events == 1


@pytest.mark.parametrize("native", [False, True])
def test_both_adapters_deliver_each_fragment_once(native):
    m = ScriptedStream()
    if native:
        m = make_adapter(stream=True)
        m._stream_chunks = lambda *args, **kwargs: iter([
            {"type": "message_start", "message": {"usage": {"input_tokens": 2}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "hello"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
             "usage": {"output_tokens": 1}},
        ])
    result, views = run_stream(m)
    assert result.status is RunStatus.COMPLETED
    assert "".join(v.text for v in views if isinstance(v, MessageDelta)
                   and v.channel == "content") == "hello"


def test_web_retract_and_fold():
    result = _run_page_actions("""__pageTest(async () => {
      function send(data) { onEvent({data: JSON.stringify(data)}); }
      function kernel(event_kind, payload) { send({kind:'kernel_event', event_kind, payload}); }
      send({kind:'token', stream:'content', text:'old', message_id:'m1'});
      const old = currentAnswerWrap.wrap;
      kernel('message_tombstoned', {message_id:'m1'});
      if (old.parentNode || currentAnswerWrap) throw Error('stale draft');
      send({kind:'token', stream:'content', text:'new', message_id:'m2'});
      kernel('message_tombstoned', {message_id:'m1'});
      if (currentAnswerWrap.raw !== 'new') throw Error('stale tombstone');
      send({kind:'model_response', text:'new', tool_calls:0});
      send({kind:'tool_call', name:'read', call_id:'x'});
      kernel('tool_batch_summary', {summary:'one', items:[{call_id:'x'}]});
      if (toolCards.x.parentNode.tagName !== 'DETAILS') throw Error('batch not folded');
    });""")
    assert result.returncode == 0, result.stderr[:1000]


def test_web_suppresses_invalid_batch_and_blocked_text():
    session = object.__new__(ChatSession)
    session.store = None
    session.adapter = object()
    session.hub = EventHub()
    session._on_event(event("tool_batch_summary", items=[None], summary="bad"))
    assert not session.hub.snapshot()
    session._on_response(ModelResponse(text="blocked text", blocked=True))
    assert "blocked text" not in str(session.hub.snapshot())


def test_journal_sequence_reuse_after_lost_control_is_visible():
    from dataclasses import replace

    class Flaky:
        def append_event(self, event):
            if event.kind == "message_tombstoned":
                raise OSError("offline")
            return replace(event, sequence=1)

    a = AgentRuntime(Replay(), object(), [], journal=Flaky())
    events = []
    a.add_event_listener(events.append)
    a._draft()
    a._finish_draft("stream_reset")
    a.emit_event("next")
    assert [e.sequence for e in events] == [1, 2]
    assert events[0].payload["persisted"] is False
    assert events[1].payload["journal_sequence"] == 1


def test_web_bridge_uses_one_render_channel():
    from collections import deque

    session = object.__new__(ChatSession)
    session.store = None
    session.hub = EventHub()
    session._delta_chars = 0
    session._delta_events = deque()
    _, views = run_stream(ScriptedStream(), hooks=RuntimeHooks(on_event=session._on_event))
    frames = session.hub.snapshot()
    tokens = [e for e in frames if e["kind"] == "token"]
    assert "".join(e["text"] for e in tokens if e["stream"] == "content") == "hello"
    assert not any(e.get("event_kind") == "model_text_delta" for e in frames)
    assert {e["message_id"] for e in tokens} == {
        v.message_id for v in views if isinstance(v, MessageCommitted)}
