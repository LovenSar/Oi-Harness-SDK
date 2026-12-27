"""Intent classification atoms: validity, robustness, efficiency, ablation."""
from __future__ import annotations

import time

import pytest

from oi_core.contracts import ModelResponse, ProtocolError, ToolCall
from oi_core.errors import ModelResponseErrorKind
from oi_core.engine.intent import (
    ResponseIntent,
    classify_response,
)


def response(text="", calls=(), history=True, finish="stop", **kwargs):
    """Build a response whose history matches the calls by default."""
    items = tuple({"role": "assistant", "content": text} for _ in calls) if history else ()
    return ModelResponse(text=text, tool_calls=tuple(calls), history_items=items,
                         finish_reason=finish, **kwargs)


def call(call_id="c1", name="probe"):
    return ToolCall(id=call_id, name=name, arguments={})


def test_plain_text_is_text():
    assert classify_response(response("done")).kind is ResponseIntent.TEXT


def test_blank_text_is_empty():
    assert classify_response(response("   ")).kind is ResponseIntent.EMPTY


def test_tools_are_tools():
    assert classify_response(response("", (call(),))).kind is ResponseIntent.TOOLS


def test_tools_without_history_are_protocol_violation():
    decision = classify_response(response("", (call(),), history=False))
    assert decision.kind is ResponseIntent.PROTOCOL_MISSING_HISTORY
    assert "continuation" in decision.reason


def test_incomplete_with_tools_is_incomplete():
    decision = classify_response(response("", (call(),), incomplete=True))
    assert decision.kind is ResponseIntent.INCOMPLETE
    assert "incomplete" in decision.reason


def test_blocked_is_blocked():
    assert classify_response(response("", blocked=True)).kind is ResponseIntent.BLOCKED


def test_reasoning_only_is_incomplete_reasoning():
    decision = classify_response(response("", reasoning="private reasoning"))
    assert decision.kind is ResponseIntent.INCOMPLETE
    assert decision.error_kind == ModelResponseErrorKind.INCOMPLETE_REASONING.value


def test_response_error_kind_is_forwarded_to_intent():
    decision = classify_response(response(
        "", blocked=True,
        error_kind=ModelResponseErrorKind.MODEL_REFUSAL.value,
    ))
    assert decision.kind is ResponseIntent.BLOCKED
    assert decision.error_kind == ModelResponseErrorKind.MODEL_REFUSAL.value


def test_response_error_kind_must_be_text():
    with pytest.raises(ProtocolError):
        response(error_kind=123)


@pytest.mark.parametrize("finish", ["length", "max_tokens"])
def test_truncated_finish_is_incomplete(finish):
    decision = classify_response(response("half", finish=finish))
    assert decision.kind is ResponseIntent.INCOMPLETE
    assert decision.truncated is True


@pytest.mark.parametrize("finish", ["length", "max_tokens"])
def test_truncated_finish_with_tools_is_incomplete(finish):
    decision = classify_response(response("", (call(),), finish=finish))
    assert decision.kind is ResponseIntent.INCOMPLETE
    assert decision.truncated is True


@pytest.mark.parametrize("finish", ["length", "max_tokens"])
def test_truncated_finish_does_not_override_tool_protocol_errors(finish):
    missing_history = classify_response(
        response("", (call(),), history=False, finish=finish))
    duplicate_id = classify_response(
        response("", (call(),), finish=finish),
        duplicate_call_ids=frozenset({"c1"}),
    )

    assert missing_history.kind is ResponseIntent.PROTOCOL_MISSING_HISTORY
    assert duplicate_id.kind is ResponseIntent.PROTOCOL_DUPLICATE_CALL


def test_unknown_finish_with_text_is_text():
    assert classify_response(response("done", finish="weird")).kind is ResponseIntent.TEXT


def test_duplicate_ids_win_over_everything():
    decision = classify_response(response("x", (call(),)),
                                 duplicate_call_ids=frozenset({"c1"}))
    assert decision.kind is ResponseIntent.PROTOCOL_DUPLICATE_CALL


def test_missing_history_wins_over_incomplete():
    decision = classify_response(response("", (call(),), history=False, incomplete=True))
    assert decision.kind is ResponseIntent.PROTOCOL_MISSING_HISTORY


def test_blocked_with_text_still_blocked():
    assert classify_response(response("no", blocked=True)).kind is ResponseIntent.BLOCKED


def test_twelve_unique_calls_are_tools():
    calls = tuple(call(f"c{i}") for i in range(12))
    assert classify_response(response("", calls)).kind is ResponseIntent.TOOLS


def test_invalid_blocked_plus_calls_is_rejected_by_contract():
    with pytest.raises(ProtocolError):
        response("", (call(),), blocked=True)


def test_classification_is_cheap():
    item = response("done")
    started = time.perf_counter()
    for _ in range(100000):
        classify_response(item)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5


def naive_classify(item: ModelResponse) -> ResponseIntent:
    """Ablation: the pre-refactor behaviour, looking only at tool calls and text."""
    if item.tool_calls:
        return ResponseIntent.TOOLS
    return ResponseIntent.TEXT if item.text.strip() else ResponseIntent.EMPTY


def test_ablation_shows_intent_atom_is_necessary():
    samples = {
        "plain": (response("done"), ResponseIntent.TEXT),
        "tools": (response("", (call(),)), ResponseIntent.TOOLS),
        "missing_history": (response("", (call(),), history=False),
                            ResponseIntent.PROTOCOL_MISSING_HISTORY),
        "incomplete_tools": (response("", (call(),), incomplete=True),
                            ResponseIntent.INCOMPLETE),
        "blocked": (response("", blocked=True), ResponseIntent.BLOCKED),
        "truncated": (response("half", finish="length"), ResponseIntent.INCOMPLETE),
        "empty": (response(""), ResponseIntent.EMPTY),
        "duplicate": (response("", (call(),)),
                      ResponseIntent.PROTOCOL_DUPLICATE_CALL),
    }

    baseline_misses = 0
    naive_misses = 0
    for name, (item, expected) in samples.items():
        duplicate_ids = frozenset({"c1"}) if name == "duplicate" else frozenset()
        if classify_response(item, duplicate_call_ids=duplicate_ids).kind is not expected:
            baseline_misses += 1
        if naive_classify(item) is not expected:
            naive_misses += 1

    assert baseline_misses == 0
    assert naive_misses >= 5
