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
