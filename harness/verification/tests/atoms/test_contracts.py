"""Contract atoms: legal shapes accepted, illegal shapes rejected loudly."""
from __future__ import annotations

import pytest

from oi_core.contracts import (
    ModelRequestContext,
    ModelResponse,
    ProtocolError,
    RunResult,
    RunStatus,
    ToolCall,
    ToolResult,
)


def test_response_rejects_more_than_twelve_calls():
    calls = tuple(ToolCall(id=f"c{i}", name="probe", arguments={}) for i in range(13))
    with pytest.raises(ProtocolError):
        ModelResponse(tool_calls=calls)


def test_response_rejects_duplicate_call_ids():
    call = ToolCall(id="c1", name="probe", arguments={})
    with pytest.raises(ProtocolError):
        ModelResponse(tool_calls=(call, call))


def test_blocked_response_cannot_carry_calls():
    call = ToolCall(id="c1", name="probe", arguments={})
    with pytest.raises(ProtocolError):
        ModelResponse(blocked=True, tool_calls=(call,))


def test_response_rejects_negative_token_counts():
    with pytest.raises(ProtocolError):
        ModelResponse(output_tokens=-1)


def test_tool_call_rejects_blank_id():
    with pytest.raises(ProtocolError):
        ToolCall(id="  ", name="probe", arguments={})


def test_tool_call_requires_domain_and_operation_together():
    with pytest.raises(ProtocolError):
        ToolCall(id="c1", name="probe", arguments={}, domain="ctf")
    with pytest.raises(ProtocolError):
        ToolCall(id="c1", name="probe", arguments={}, domain_operation_id="op")


def test_tool_result_rejects_non_int_exit_code():
    with pytest.raises(ProtocolError):
        ToolResult(call_id="c1", name="probe", output="ok", exit_code="0")


def test_model_hint_is_optional_bounded_and_roundtrips_without_changing_output():
    legacy = ToolResult("c1", "check", "diff", "failed", "internal diagnostic")
    assert "model_hint" not in legacy.to_payload()
    assert ToolResult(**legacy.to_payload()) == legacy
    assert legacy.model_content == "diff"
    result = ToolResult(**legacy.to_payload(), model_hint="Check one input")
    assert ToolResult(**result.to_payload()) == result
    assert result.model_content == "Check one input\ndiff"
    assert result.output == "diff" and result.error == legacy.error
    for invalid in (True, 0, None, "a" * 501):
        with pytest.raises(ProtocolError):
            ToolResult(**legacy.to_payload(), model_hint=invalid)
    assert ToolResult(**legacy.to_payload(), model_hint="文" * 500).model_content.endswith("\ndiff")


def test_model_hint_is_only_for_confirmed_failures_and_does_not_repeat():
    for status, unknown in [("completed", False), ("not_started", False),
                            ("cancelled", False), ("failed", True), ("rejected", True),
                            ("failed", 0), ("rejected", None)]:
        result = ToolResult("c1", "check", "out", status, side_effect_unknown=unknown,
                            model_hint="check the input")
        assert result.model_content == "out"
    for status in ("failed", "rejected"):
        assert ToolResult("c1", "check", "", status, "internal", model_hint="hint").model_content == "hint"
        assert ToolResult("c1", "check", "", status, "hint", model_hint="hint").model_content == "hint"
        assert ToolResult("c1", "check", "hint", status, model_hint="hint").model_content == "hint"
        assert ToolResult("c1", "check", "out", status, model_hint="hint").model_content == "hint\nout"


def test_run_result_rejects_negative_attempts():
    with pytest.raises(ProtocolError):
        RunResult(RunStatus.COMPLETED, [], 0, (), (), request_attempts=-1)


def test_request_context_rejects_zero_output_limit():
    with pytest.raises(ProtocolError):
        ModelRequestContext(cancel_event=None, reserve_attempt=None, max_output_tokens=0)


def test_request_context_accepts_minimal_shape():
    context = ModelRequestContext(cancel_event=None, reserve_attempt=None)
    assert context.max_output_tokens is None
