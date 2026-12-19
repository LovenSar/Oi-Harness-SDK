"""Minimal fake dependencies for L0 atom tests.

Everything here is deterministic: no network, no clock, no filesystem.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import threading
import time
from typing import Any, Mapping, Sequence

from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import (
    ModelResponse,
    RuntimeEvent,
    ToolCall,
    ToolResult,
)


class FakeModel:
    """Scripted model. Each entry is a ModelResponse or an exception to raise."""

    def __init__(self, script: Sequence[Any], *, output_token_limit: int = 4096,
                 chars_per_token: int = 4) -> None:
        self.script = list(script)
        self.output_token_limit = output_token_limit
        self.chars_per_token = chars_per_token
        self.requests: list[dict[str, Any]] = []
        self.complete_calls = 0
        self.context_calls = 0
        self.estimate_calls = 0

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        self.complete_calls += 1
        return self._next()

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context) -> ModelResponse:
        self.context_calls += 1
        self.requests.append({
            "messages": deepcopy(list(messages)),
            "context": request_context,
        })
        return self._next()

    def _next(self) -> ModelResponse:
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def format_tool_results(self, results: Sequence[ToolResult]) -> Sequence[Mapping[str, Any]]:
        return [
            {"role": "tool", "tool_call_id": item.call_id, "content": item.output}
            for item in results
        ]

    def estimate_request_tokens(self, messages: Sequence[Mapping[str, Any]],
                                output_tokens: int) -> int:
        self.estimate_calls += 1
        chars = sum(len(str(message.get("content") or "")) for message in messages)
        return max(1, chars // self.chars_per_token) + int(output_tokens)


class FakeTool:
    """Records calls and returns scripted output per tool name."""

    def __init__(self, outputs: Mapping[str, Any] | None = None,
                 delay_seconds: float = 0.0) -> None:
        self.outputs = dict(outputs or {})
        self.delay_seconds = delay_seconds
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> str | ToolResult:
        self.calls.append(call)
        if self.delay_seconds:
            time.sleep(self.delay_seconds)
        payload = self.outputs.get(call.name, "ok")
        if isinstance(payload, BaseException):
            raise payload
        if isinstance(payload, ToolResult):
            return payload
        return ToolResult(call_id=call.id, name=call.name, output=str(payload))


class MemoryJournal:
    """In-memory RuntimeJournal with an optional write-failure switch."""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self.fail_on = fail_on
        self.events: list[RuntimeEvent] = []
        self.messages: list[dict[str, Any]] = []
        self.finished: list[tuple[str, str]] = []
        self._sequence = 0
        self._lock = threading.Lock()
        self.append_event_calls = 0
        self.append_events_calls = 0

    def _maybe_fail(self, method: str) -> None:
        if self.fail_on == method:
            raise OSError(f"journal {method} failed")

    def begin_run(self, session_id: str, run_id: str,
                  initial_messages: Sequence[Mapping[str, Any]] = (), **_: Any) -> None:
        self._maybe_fail("begin_run")
        self.messages.extend(deepcopy(list(initial_messages)))

    def commit_model_response(self, session_id: str, run_id: str, turn_id: str,
                              response: ModelResponse) -> None:
        self._maybe_fail("commit_model_response")

    def start_tool_calls(self, run_id: str, calls: Sequence[ToolCall]) -> None:
        self._maybe_fail("start_tool_calls")

    def record_approval_request(self, session_id: str, run_id: str,
                                call: ToolCall, decision, *,
                                original_arguments=None) -> None:
        self._maybe_fail("record_approval_request")

    def finish_tool_call(self, run_id: str, result: ToolResult) -> None:
        self._maybe_fail("finish_tool_call")

    def commit_tool_results(self, session_id: str, run_id: str,
                            results: Sequence[ToolResult],
                            messages: Sequence[Mapping[str, Any]]) -> None:
        self._maybe_fail("commit_tool_results")
        self.messages.extend(deepcopy(list(messages)))

    def append_messages(self, session_id: str, messages: Sequence[Mapping[str, Any]],
                        **_: Any) -> None:
        self._maybe_fail("append_messages")
        self.messages.extend(deepcopy(list(messages)))

    def append_event(self, event: RuntimeEvent) -> RuntimeEvent:
        self._maybe_fail("append_event")
        self.append_event_calls += 1
        with self._lock:
            self._sequence += 1
            stored = replace(event, sequence=self._sequence)
            self.events.append(stored)
            return stored

    def append_events(self, events: Sequence[RuntimeEvent]) -> list[RuntimeEvent]:
        self._maybe_fail("append_events")
        self.append_events_calls += 1
        persisted: list[RuntimeEvent] = []
        with self._lock:
            for event in events:
                self._sequence += 1
                stored = replace(event, sequence=self._sequence)
                self.events.append(stored)
                persisted.append(stored)
        return persisted

    def finish_run(self, session_id: str, run_id: str, status: str,
                   outcome: Mapping[str, Any]) -> None:
        self._maybe_fail("finish_run")
        self.finished.append((status, ""))


def assistant(text: str = "done") -> ModelResponse:
    """Mimic a real adapter: the assistant turn is part of history items."""
    return ModelResponse(
        text=text,
        history_items=({"role": "assistant", "content": text},),
    )


def tool_call(call_id: str = "c1", name: str = "probe") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments={"q": "x"})
