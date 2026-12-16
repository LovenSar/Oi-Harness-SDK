"""Metadata, lifecycle and integrity contracts for benchmark runs."""
import asyncio
import json
from dataclasses import replace

import pytest
from hypothesis import given, settings, strategies as st

from adapters.harnessbench.evidence import Evidence, _metrics, audit_trace, verify_trace
from oi_core.contracts import RuntimeEvent

START = "a" * 64
PRIVATE = "private-payload-marker"


def event(kind, sequence, **payload):
    return RuntimeEvent("e", PRIVATE, PRIVATE, PRIVATE, sequence, kind, payload)


def read(path):
    text = path.read_text(encoding="utf8")
    assert PRIVATE not in text
    return [json.loads(line) for line in text.splitlines()]


def test_runtime_projection_links_tools_and_separates_terminal(tmp_path):
    path = tmp_path / "trace"
    log = Evidence(path, "oi", START)
    log.on_event(event("model_started", 2, compacted=True, estimated_request_tokens=50))
    log.on_event(event("model_completed", 3, output_tokens=10, ttft_seconds=0.1,
                       reasoning=PRIVATE, text=PRIVATE, tool_calls=[PRIVATE]))
    log.on_event(event("tool_started", 4, name="find_text", call_id=PRIVATE, arguments=PRIVATE))
    log.on_event(event("tool_completed", 7, name="find_text", call_id=PRIVATE,
                       status="failed", error=PRIVATE, output_preview=PRIVATE))
    log.on_event(event("run_summary", 11, status="runtime_error", stop_reason=PRIVATE))
    log.on_event(event("run_finished", 13, status="runtime_error"))
    receipt = log.finish()
    rows = read(path)
    assert receipt.records == 6 and verify_trace(path, START, receipt)
    assert rows[0]["compacted"] is True and rows[1]["ttft_seconds"] == 0.1
    assert rows[2]["call"] == rows[3]["call"] and rows[3]["status"] == "failed"
    assert rows[-1]["status"] == "runtime_error"
    assert [r["source_seq"] for r in rows] == [2, 3, 4, 7, 11, 13]
    assert not verify_trace(path, "b" * 64, receipt)
    assert not verify_trace(path, START, replace(receipt, dropped=1))
    with pytest.raises(FileExistsError):
        Evidence(path, "oi", START)


@pytest.mark.parametrize("damage", ["truncate", "join", "swap", "rewrite", "blank", "invalid"])
def test_modified_log_fails_validation(tmp_path, damage):
    log = Evidence(tmp_path / "trace", "oi", START)
    log.on_event(event("run_started", 1))
    log.on_event(event("run_finished", 2, status="completed"))
    receipt = log.finish()
    a, b = (tmp_path / "trace").read_bytes().splitlines(keepends=True)
    altered = {"truncate": a, "join": a + a + b, "swap": b + a,
               "rewrite": a + b.replace(b"completed", b"failed"), "blank": b"", "invalid": b"\xff"}
    copy = tmp_path / "altered"
    copy.write_bytes(altered[damage])
    assert not verify_trace(copy, START, receipt)


@pytest.mark.parametrize("ends", [0, 2])
def test_missing_or_duplicate_terminal_events_fail(tmp_path, ends):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    trace.on_event(event("run_summary", 1, status="completed"))
    for n in range(ends):
        trace.on_event(event("run_finished", 2 + n, status="completed"))
    assert not verify_trace(path, START, trace.finish())


@pytest.mark.parametrize("damage", ["late", "mixed", "backwards", "replayed"])
def test_invalid_event_sequence_with_matching_receipt(tmp_path, damage):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    trace.on_event(event("run_started", 2))
    end = event("run_finished", {"backwards": 1, "replayed": 2}.get(damage, 3))
    trace.on_event(replace(end, run_id="other") if damage == "mixed" else end)
    if damage == "late":
        trace.on_event(event("model_started", 4))
    assert not verify_trace(path, START, trace.finish())


def test_passive_hooks_and_unsupported_fields(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    for i, name in enumerate(["PreToolUse", "PostToolUseFailure", "PreCompact", "Stop", PRIVATE]):
        request = dict(hook_event_name=name, tool_name=PRIVATE, tool_input=PRIVATE, error=PRIVATE)
        assert asyncio.run(trace.hook(request, PRIVATE, None)) == {}
    trace.finish()
    assert [r["event"] for r in read(path)] == [
        "PreToolUse", "PostToolUseFailure", "PreCompact", "Stop"]


def test_official_sdk_result_and_hook_shapes(tmp_path):
    sdk = pytest.importorskip("claude_agent_sdk")
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    bindings = trace.sdk_hooks()
    assert bindings["PreToolUse"][0].hooks == [trace.hook]
    trace.on_message(sdk.SystemMessage("init", {"session_id": PRIVATE}))
    trace.on_message(sdk.AssistantMessage(
        content=[sdk.ToolUseBlock(PRIVATE, "Read", {"path": PRIVATE})], model=PRIVATE))
    trace.on_message(sdk.UserMessage(content=[sdk.ToolResultBlock(PRIVATE, PRIVATE, True)]))
    trace.on_message(sdk.SystemMessage("compact_boundary", {"summary": PRIVATE}))
    trace.on_message(sdk.ResultMessage(
        subtype="success", duration_ms=345, duration_api_ms=120, is_error=True, num_turns=2,
        session_id=PRIVATE, result=PRIVATE, api_error_status=429, usage={"turns": 10, "input_tokens": 33}))
    receipt = trace.finish()
    assert verify_trace(path, START, receipt)
    init, call, result, boundary, end = read(path)
    assert init["session"] == end["session"] and call["call"] == result["call"]
    assert result["status"] == "failed" and boundary["kind"] == "compact_boundary"
    assert end["status"] == "failed" and end["api_status"] == 429
    assert end["turns"] == 2 and end["input_tokens"] == 33
    audit = audit_trace(path, START, receipt)
    assert audit.paired and audit.failures == 1
    assert audit.requests_without_pre_hook == 1 and audit.pre_hooks == 0


def test_hooks_cross_check_by_identity_without_double_counting(tmp_path):
    sdk = pytest.importorskip("claude_agent_sdk")
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    trace.on_message(sdk.AssistantMessage(
        content=[sdk.ToolUseBlock(k, "Read", {}) for k in ("a", "b")], model=PRIVATE))
    for name, k in [("PreToolUse", "b"), ("PostToolUse", "b"), ("PreToolUse", "a")]:
        assert asyncio.run(trace.hook({"hook_event_name": name}, k, None)) == {}
    trace.on_message(sdk.UserMessage(content=[sdk.ToolResultBlock(k, PRIVATE, False)
                                               for k in ("b", "a")]))
    trace.on_message(sdk.ResultMessage(
        subtype="success", duration_ms=12, duration_api_ms=10, is_error=False,
        num_turns=2, session_id=PRIVATE))
    audit = audit_trace(path, START, trace.finish())
    assert audit.requests == audit.results == 2 and audit.paired
    assert audit.pre_hooks == 2 and audit.post_hooks == 1
    assert audit.pre_without_post_hook == 1 and audit.requests_without_pre_hook == 0


def test_intact_trace_can_have_unresolved_calls(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    trace.on_event(event("tool_started", 1, call_id="a"))
    trace.on_event(event("tool_started", 2, call_id="a"))
    trace.on_event(event("tool_completed", 3, call_id="b"))
    trace.on_event(event("run_finished", 4, status="cancelled"))
    receipt = trace.finish()
    assert verify_trace(path, START, receipt)
    audit = audit_trace(path, START, receipt)
    assert (audit.missing_results, audit.unexpected_results, audit.duplicate_requests) == (2, 1, 1)
    assert not audit.paired and audit.requests_without_pre_hook is None


@pytest.mark.parametrize("hook_ids,missing", [(("b",), 1), (("a", "a"), 0)])
def test_orphaned_and_duplicate_hook_pairs_are_both_counted(tmp_path, hook_ids, missing):
    sdk = pytest.importorskip("claude_agent_sdk")
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    trace.on_message(sdk.AssistantMessage(content=[sdk.ToolUseBlock("a", "Read", {})], model=PRIVATE))
    for call in hook_ids:
        for kind in ("PreToolUse", "PostToolUse"):
            asyncio.run(trace.hook({"hook_event_name": kind}, call, None))
    trace.on_message(sdk.UserMessage(content=[sdk.ToolResultBlock("a", PRIVATE, False)]))
    trace.on_message(sdk.ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id=PRIVATE))
    audit = audit_trace(path, START, trace.finish())
    assert audit.paired and audit.requests_without_pre_hook == missing
    assert audit.unexpected_hooks == 2


def test_only_first_content_delta_and_failed_subtype(tmp_path):
    sdk = pytest.importorskip("claude_agent_sdk")
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    for kind in ("message_start", "content_block_delta", "content_block_delta"):
        trace.on_message(sdk.StreamEvent(uuid=PRIVATE, session_id=PRIVATE,
                                         event={"type": kind, "delta": PRIVATE}))
    trace.on_message(sdk.ResultMessage(
        subtype="error_max_turns", duration_ms=123, duration_api_ms=90, is_error=False,
        num_turns=3, session_id=PRIVATE))
    assert verify_trace(path, START, trace.finish())
    delta, end = read(path)
    assert delta["kind"] == "first_delta" and end["status"] == "failed"


@given(st.one_of(st.booleans(), st.text(), st.floats(), st.integers(), st.none()))
@settings(max_examples=120, database=None)
def test_numeric_fields_do_not_copy_arbitrary_data(value):
    metrics = _metrics({"input_tokens": value, "reasoning": PRIVATE})
    assert "reasoning" not in metrics
    if "input_tokens" in metrics:
        assert type(value) in (float, int) and 0 <= value < 2**63
    json.dumps(metrics, allow_nan=False)
