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
