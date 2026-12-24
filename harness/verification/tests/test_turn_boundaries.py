"""Run-level regression cases for stop, follow-up and event consumption."""
import threading

import pytest

from oi_core.contracts import ModelResponse, RunStatus, ToolHookDecision
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.engine.streaming import RunEventStream


class Model:
    def complete(self, messages):
        return ModelResponse(text="answer")


def runtime(**options):
    return AgentRuntime(Model(), object(), [{"role": "user", "content": "task"}], **options)


def test_identical_review_stops_before_turn_limit():
    hooks = RuntimeHooks(before_stop=lambda _: ToolHookDecision(False, reason="verify"))
    result = runtime(hooks=hooks, max_turns=6).run()
    assert result.status is RunStatus.STOP_HOOK_PREVENTED
    assert result.request_attempts == 2


def test_changing_review_is_bounded():
    hooks = RuntimeHooks(before_stop=lambda c: ToolHookDecision(False, reason=str(c.turns)))
    result = runtime(hooks=hooks, max_stop_reinjections=2).run()
    assert result.status is RunStatus.STOP_HOOK_PREVENTED
    assert result.turns == 3


def test_followup_isolated_and_retains_plain_answer():
    first = runtime()
    with pytest.raises(RuntimeError):
        first.followup("again")
    result = first.run()
    second = first.followup("again")
    assert second.session_id == first.session_id and second.run_id != first.run_id
    assert second.parent_run_id == first.run_id and second.trace_id == first.trace_id
    assert [m["content"] for m in second.messages] == ["task", "answer", "again"]
    second.messages[0]["content"] = "changed"
    assert result.messages[0]["content"] == "task"
    assert second.run().status is RunStatus.COMPLETED


def test_snapshot_history_does_not_duplicate_index():
    src = {"sample.py": "pass"}
    a = AgentRuntime(Model(), sources=src, messages=[])
    b = AgentRuntime(Model(), sources=src, messages=a.messages)
    assert b.messages == a.messages


def test_close_before_start_never_waits_or_cancels():
    a = runtime()
    stream = RunEventStream(a)
    stream.close()
    with pytest.raises(RuntimeError):
        stream.result(timeout=0)
    assert not a.cancel_event.is_set()


def test_close_after_completion_releases_listener_and_preserves_cancel():
    a = runtime()
    stream = RunEventStream(a)
    list(stream)
    stream.close()
    assert not a.cancel_event.is_set()
    assert not a._event_listeners


def test_pause_timeout_preserves_pending_event():
    gate = threading.Event()
    a = runtime()
    a.model.complete = lambda _: (gate.wait(2), ModelResponse(text="answer"))[1]
    stream = RunEventStream(a, credit_window=1).start()
    timer = threading.Timer(1, stream.resume)
    try:
        assert stream.pause()
        timer.start()
        assert stream.next(timeout=0.01) is None
        assert stream.resume()
        assert stream.next(timeout=1).sequence == 1
    finally:
        gate.set()
        timer.cancel()
        stream.close()


def test_review_sees_answer_even_without_provider_history():
    a = runtime(hooks=RuntimeHooks(before_stop=lambda ctx: (
        ToolHookDecision(False, reason="verify") if ctx.turns == 1 else None)))
    requests = []

    def complete(messages):
        requests.append([m["content"] for m in messages])
        return ModelResponse(text="draft" if len(requests) == 1 else "ready")

    a.model.complete = complete
    assert a.run().status is RunStatus.COMPLETED
    assert requests[1][-2:] == ["draft", "verify"]
    assert a.followup("next").messages[-2]["content"] == "ready"


def test_cannot_transfer_history_to_new_bindings():
    a = runtime()
    a.run()
    with pytest.raises(ValueError):
        a.followup("again", model=Model())
    with pytest.raises(ValueError):
        a.followup("again", sources={"other.py": "pass"})


def test_progress_guard_distinguishes_evidence_from_call_ids():
    from oi_core.contracts import ToolResult
    from oi_core.engine.loop import _RunTotals

    totals = _RunTotals()
    results = [ToolResult("1", "read", "first")]
    assert totals.allow_review("verify", "draft", results, 3)
    results.append(ToolResult("2", "read", "first"))
    assert not totals.allow_review("verify", "draft", results, 3)
    results.append(ToolResult("3", "read", "new"))
    assert totals.allow_review("verify", "draft", results, 3)
    assert totals.allow_review("verify", "changed", results, 3)
    assert not totals.allow_review("verify", "another", results, 3)


def test_nonblocking_read_skips_signals_already_queued():
    from oi_core.engine.streaming import FeedSignal

    stream = RunEventStream(runtime(), include_signals=False)
    stream._feed.publish(FeedSignal("gap"))
    stream._feed.publish("available")
    try:
        assert stream.next(timeout=0) == "available"
    finally:
        stream.close()


def test_review_receipts_survive_only_visible_unchanged_snapshot():
    from oi_core.contracts import ToolCall
    from oi_core.evidence import SourceReview

    src = {"example.py": "first\nsecond"}
    previous = SourceReview(src)
    read = previous.execute(ToolCall("r", "read_lines", dict(path="example.py", start=1, end=2)))
    msg = dict(role="tool", tool_call_id="r", content=read.output)
    previous.committed([msg], [read])
    current = SourceReview(src)
    current.inherit_reads(previous)
    current.committed([msg], [])
    assert current.seen == {"example.py": {1, 2}}
    current.committed([dict(msg, content=read.output + "!")], [])
    assert not current.seen
    current.committed([], [])
    assert not current.seen
    with pytest.raises(ValueError):
        SourceReview({"example.py": "other"}).inherit_reads(previous)


def test_cancel_without_optional_event():
    gate = threading.Event()

    class MinimalRuntime:
        def add_event_listener(self, listener):
            pass

        def run(self):
            gate.wait(1)
            return runtime().run()

    stream = RunEventStream(MinimalRuntime()).start()
    try:
        assert stream.cancel()
    finally:
        gate.set()
        stream.close()
    assert stream.result(1).status is RunStatus.COMPLETED


def test_url_ports_are_not_citations_but_unknown_files_are():
    from oi_core.evidence import SourceReview

    review = SourceReview({"file.py": "pass"})
    review.last = "http://h:80 https://example.org:443/file file.py:1 missing.py:2"
    assert list(review._refs()) == [("file.py", "1", "1"), ("missing.py", "2", "2")]


def test_cancel_during_review_wins_over_answer_and_feedback():
    cancel = threading.Event()

    def review(_):
        cancel.set()
        return ToolHookDecision(False, reason="verify")

    a = runtime(cancel_event=cancel, hooks=RuntimeHooks(before_stop=review))
    events = []
    a.add_event_listener(events.append)
    result = a.run()
    assert result.status is RunStatus.CANCELLED
    assert not any(e.kind in {"answer", "stop_hook_reinject"} for e in events)
    assert result.turns == 1


def test_followup_can_cite_previous_visible_read_without_another_call():
    from oi_core.contracts import ToolCall

    source = {"file.py": "one\ntwo"}
    call = ToolCall("r", "read_lines", dict(path="file.py", start=1, end=2))
    replies = iter([
        ModelResponse(tool_calls=(call,), finish_reason="tool_calls", history_items=(
            dict(role="assistant", content="", tool_calls=[
                dict(id=call.id, name=call.name, arguments=dict(call.arguments))]),)),
        ModelResponse(text="file.py:1"),
        ModelResponse(text="file.py:2"),
    ])

    class SnapshotModel:
        def complete(self, messages):
            return next(replies)

        def format_tool_results(self, results):
            return tuple(dict(role="tool", content=r.model_content, tool_call_id=r.call_id)
                         for r in results)

    first = AgentRuntime(SnapshotModel(), sources=source,
                         messages=[dict(role="user", content="first")])
    assert first.run().status is RunStatus.COMPLETED
    with pytest.raises(ValueError):
        first.followup("next", sources={"file.py": "one\nchanged"})
    child = first.followup("next", sources=source)
    result = child.run()
    assert result.status is RunStatus.COMPLETED
    assert result.request_attempts == 1 and not result.tool_calls
    assert sum(m["role"] == "system" for m in child.messages) == 1
