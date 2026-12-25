"""Metadata, lifecycle and integrity contracts for benchmark runs."""
import asyncio
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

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


@pytest.mark.parametrize("side", ["cc", "cherry"])
def test_runtime_session_projection_is_bound_to_client_and_input(tmp_path, side):
    path = tmp_path / "trace"
    trace = Evidence(path, side, START)
    emit = trace.on_sdk_record
    emit(dict(type="system", subtype="init", session_id=PRIVATE))
    emit(dict(type="hook", hook_event_name="PreToolUse", tool_name="Read", tool_use_id=PRIVATE))
    emit(dict(type="tool_use", id=PRIVATE, name="Read", input=PRIVATE))
    emit(dict(type="tool_result", tool_use_id=PRIVATE, is_error=False, content=PRIVATE))
    emit(dict(type="hook", hook_event_name="PostToolUse", tool_name="Read", tool_use_id=PRIVATE))
    emit(dict(type="result", session_id=PRIVATE, inputId=PRIVATE, outcome="completed",
              facts=["accepted", PRIVATE, "placed"], subtype="success", is_error=False,
              stop_reason="end_turn", usage={"input_tokens": 12, "raw": PRIVATE}))
    receipt = trace.finish()
    result = read(path)[-1]
    assert result["status"] == "completed" and result["input_tokens"] == 12
    assert result.get("facts") == (["accepted", "placed"] if side == "cherry" else None)
    digest = hashlib.sha256(PRIVATE.encode()).hexdigest()
    audit = audit_trace(path, START, receipt, expected_client=side, expected_input=digest)
    assert audit and audit.paired and audit.requests == audit.pre_hooks == audit.post_hooks == 1
    other = "cherry" if side == "cc" else "cc"
    assert audit_trace(path, START, receipt, expected_client=other) is None
    assert audit_trace(path, START, receipt, expected_input="b"*64) is None


@pytest.mark.parametrize("bad", [
    {"inputId": None}, {"outcome": "unknown"}, {"facts": ["accepted"]}, {"is_error": True},
    {"terminal_reason": "api_error"}, {"api_error_status": 429}, {"stop_reason": "max_tokens"},
])
def test_ambiguous_cherry_result_is_never_success(tmp_path, bad):
    path = tmp_path / "trace"
    trace = Evidence(path, "cherry", START)
    record = dict(type="result", inputId="a", outcome="completed", facts=["placed"],
                  session_id="session", subtype="success", is_error=False, stop_reason="end_turn")
    trace.on_sdk_record({**record, **bad})
    trace.finish()
    assert read(path)[-1]["status"] == "failed"


@pytest.mark.parametrize("side", ["cc", "cherry"])
def test_host_result_cannot_inherit_session_from_init(tmp_path, side):
    path = tmp_path / "trace"
    trace = Evidence(path, side, START)
    trace.on_sdk_record(dict(type="system", subtype="init", session_id=PRIVATE))
    trace.on_sdk_record(dict(type="result", inputId="a", outcome="completed", facts=["placed"],
                             subtype="success", is_error=False, stop_reason="end_turn"))
    receipt = trace.finish()
    assert read(path)[-1]["status"] == "failed"
    assert audit_trace(path, START, receipt, expected_client=side) is None


@pytest.mark.parametrize("name", ["find_in_files", "recycle_file"])
def test_fixture_tool_name_is_visible_but_arguments_are_private(tmp_path, name):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    for i, kind in enumerate(("tool_started", "tool_completed"), 1):
        trace.on_event(event(kind, i, name=name, call_id=PRIVATE,
                             arguments={"paths":[PRIVATE], "text":PRIVATE}, output=PRIVATE))
    trace.on_event(event("run_finished", 3, status="completed"))
    receipt = trace.finish()
    assert read(path)[0]["tool"] == name
    assert audit_trace(path, START, receipt).paired


@pytest.mark.parametrize("side", ["cc", "cherry"])
def test_sdk_recycle_tool_name_excludes_arguments(tmp_path, side):
    path = tmp_path / "trace"
    trace = Evidence(path, side, START)
    trace.on_sdk_record(dict(type="tool_use", name="mcp__bench__recycle_file", id=PRIVATE,
                             input={"path": PRIVATE}))
    trace.finish()
    assert read(path)[0]["tool"] == "mcp__bench__recycle_file"


def test_fixture_failure_evidence_uses_exact_tool_status_and_known_reason(tmp_path):
    from adapters.harnessbench.tools import FixtureTools, run_python
    from oi_core.contracts import ToolCall

    (tmp_path / "sample").write_bytes(b"abc")
    tools = FixtureTools(tmp_path)
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    def attempt(name, **args):
        call = ToolCall("call", name, {"path": "sample", **args})
        return tools.execute(call)

    def reject(command):
        return run_python(ToolCall("call", "run_python", {"command": command}),
                          lambda _: pytest.fail("unexpected interpreter dispatch"))

    cases = [
        (attempt("edit_text", old_text="a", new_text="x"), "read_required"),
        (attempt("write_file", content="x"), "read_required"),
        (attempt("write_file", content="x", expected_sha256="missing"), "already_exists"),
        (attempt("write_file", content="x", expected_sha256=START), "version_mismatch"),
        (reject("echo " + PRIVATE), "python_form"),
        (reject("python 'unfinished"), "python_quoting"),
    ]
    assert attempt("read_file", max_chars=1).status == "completed"
    cases.append((attempt("write_file", content="x"), "partial_read"))
    sample = cases[0][0]
    for override in (dict(name="read_file"), dict(status="completed"), dict(status="rejected"),
                     dict(error=sample.error + PRIVATE), dict(error={}), dict(side_effect_unknown=True)):
        cases.append((replace(sample, **override), None))
    for seq, (result, _) in enumerate(cases, 1):
        trace.on_event(event("tool_completed", seq, **result.to_payload()))
    trace.on_event(event("tool_started", len(cases) + 1, **sample.to_payload()))
    trace.finish()
    rows = read(path)
    assert [row.get("failure_reason") for row in rows] == [r for _, r in cases] + [None]
    assert all("error" not in row for row in rows) and sample.error not in path.read_text()


def test_model_evidence_keeps_only_bounded_transport_and_cache_counters(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    nested = dict(attempt_headers_seconds=0.04, attempt_request_bytes=200, cache_read_tokens=8,
                  headers_at=123456789.0, model=PRIVATE, text=PRIVATE, output_tokens=9000)
    trace.on_event(event("model_completed", 1, metrics=nested, input_tokens=10, output_tokens=2))
    trace.on_event(event("tool_completed", 2, metrics=nested))
    trace.on_event(event("model_completed", 3, metrics={
        "attempt_request_bytes": True, "attempt_headers_seconds": float("inf"), "cache_read_tokens": 12
    }, input_tokens=10))
    trace.on_event(event("model_completed", 4, metrics={"attempt_request_bytes": 1.5,
                                                      "cache_read_tokens": 2.5}, input_tokens=10))
    trace.finish()
    valid, unrelated, invalid, fractional = read(path)
    assert valid["cache_read_tokens"] == 8 and valid["output_tokens"] == 2
    assert valid["attempt_headers_seconds"] == 0.04 and valid["attempt_request_bytes"] == 200
    assert "headers_at" not in valid
    for r in (unrelated, invalid, fractional):
        assert not ({"attempt_headers_seconds", "attempt_request_bytes", "cache_read_tokens"} & r.keys())


def test_evidence_records_only_valid_model_started_tool_result_chars(tmp_path):
    path = tmp_path / "evidence.jsonl"
    trace = Evidence(path, "oi", START)
    values = (0, 7, True, -1, 2**63, 1.5, PRIVATE)
    for seq, value in enumerate(values, 1):
        trace.on_event(event("model_started", seq, tool_result_chars=value, content=PRIVATE))
    trace.on_event(event("model_started", 8, content=PRIVATE))
    trace.on_event(event("model_completed", 9, tool_result_chars=5))
    trace.finish()
    rows = read(path)
    assert [row.get("tool_result_chars") for row in rows[:2]] == [0, 7]
    assert len(rows) == 9 and all("tool_result_chars" not in row for row in rows[2:])


def test_stream_intervals_are_bounded_by_their_message_and_call(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    valid = dict(stream=True, stream_complete=True, elapsed_seconds=1,
                 stream_start_ms=200, stream_ms=800, first_delta_ms=50, text=PRIVATE)
    cases = [valid, dict(valid, stream_ms=801, first_delta_ms=0),
             {k:v for k,v in valid.items() if k != "first_delta_ms"},
             dict(valid, stream_complete=False), dict(valid, first_delta_ms=801),
             dict(valid, stream_ms=802), dict(valid, stream_start_ms=True),
             dict(valid, first_delta_ms=-1), dict(valid, stream_ms=0.1),
             dict(valid, stream=False), dict(valid, elapsed_seconds=float("nan")),
             dict(valid, stream_ms=2**65), dict(valid, stream_complete=1)]
    for i, m in enumerate(cases, 1):
        trace.on_event(event("model_completed", i, metrics=m))
    trace.on_event(event("tool_completed", len(cases)+1, metrics=valid))
    trace.finish()
    rows = read(path)
    assert rows[0]["stream_complete"] is True and rows[0]["first_delta_ms"] == 50
    assert rows[1]["stream_ms"] == 801 and rows[1]["first_delta_ms"] == 0
    assert rows[2]["stream_start_ms"] == 200 and "first_delta_ms" not in rows[2]
    assert rows[3]["stream_complete"] is False
    for row in rows[3:]:
        assert not {"stream_start_ms", "stream_ms", "first_delta_ms"} & row.keys()
        assert row.get("stream_complete") is not True


def test_attempt_phases_are_kept_together_only_when_they_explain_the_total(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "oi", START)
    fields = ("attempt_prepare_seconds", "attempt_send_seconds", "attempt_wait_headers_seconds")
    good = dict(zip(fields, [.007, .003, .09]))
    good.update(attempt_headers_seconds=.1, body_sent_at=PRIVATE, trace=PRIVATE)
    samples = [good, dict(good, attempt_headers_seconds=.100001),
               dict(good, attempt_send_seconds=True), dict(good, attempt_send_seconds=-.001),
               dict(good, attempt_headers_seconds=.2), dict(good, attempt_headers_seconds=None),
               dict(good, attempt_wait_headers_seconds=float("inf")), dict(good, attempt_send_seconds=None)]
    for i, values in enumerate(samples, 1):
        trace.on_event(event("model_completed", i, metrics=values))
    trace.finish()
    first, rounded, *invalid = read(path)
    for row in (first, rounded):
        assert [row[k] for k in fields] == [.007, .003, .09]
        assert "trace" not in row and "body_sent_at" not in row
    assert all(not set(fields).intersection(row) for row in invalid)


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


def stream(trace, kind, parent=None, **payload):
    sdk = pytest.importorskip("claude_agent_sdk")
    trace.on_message(sdk.StreamEvent(uuid=PRIVATE, session_id=PRIVATE,
                                    parent_tool_use_id=parent, event={"type": kind, **payload}))


def finish_sdk(trace):
    sdk = pytest.importorskip("claude_agent_sdk")
    trace.on_message(sdk.ResultMessage(subtype="success", duration_ms=100, duration_api_ms=90,
                                       is_error=False, num_turns=1, session_id=PRIVATE))
    return trace.finish()


def test_first_delta_clock_excludes_its_own_journal_write(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("adapters.harnessbench.evidence.time", SimpleNamespace(monotonic=lambda: clock[0]))
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    emit = trace._emit

    def slow_emit(kind, **fields):
        if kind == "first_delta":
            clock[0] += .5
        emit(kind, **fields)

    monkeypatch.setattr(trace, "_emit", slow_emit)
    stream(trace, "message_start", message={"id": PRIVATE})
    clock[0] = .25
    stream(trace, "content_block_delta", delta={"type": "text_delta"})
    stream(trace, "message_delta", delta={"stop_reason": "end_turn"})
    stream(trace, "message_stop")
    finish_sdk(trace)
    _, metrics, _ = read(path)
    assert (metrics["first_delta_ms"], metrics["stream_ms"]) == (250, 750)


def test_sdk_message_usage_is_cumulative_and_content_is_not_logged(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    stream(trace, "message_start", message={"id": PRIVATE, "usage": {
        "input_tokens": 100, "output_tokens": 1, "cache_read_input_tokens": 16, "text": PRIVATE}})
    stream(trace, "content_block_delta", delta={"type": "input_json_delta", "partial_json": PRIVATE})
    stream(trace, "content_block_delta", delta={"type": "text_delta", "text": PRIVATE})
    stream(trace, "message_delta", usage={"output_tokens": 8})
    stream(trace, "message_delta", usage={"output_tokens": 11, "input_tokens": True},
           delta={"stop_reason": "tool_use", "text": PRIVATE})
    stream(trace, "message_stop")
    receipt = finish_sdk(trace)
    assert verify_trace(path, START, receipt)
    first, metrics, result = read(path)
    assert first["kind"] == "first_delta" and result["kind"] == "result"
    assert metrics["kind"] == "sdk_stream" and metrics["complete"] is True
    assert metrics["input_tokens"] == 100 and metrics["output_tokens"] == 11
    assert metrics["cache_read_input_tokens"] == 16
    assert metrics["stop"] == "tool_use" and metrics["first_kind"] == "input_json_delta"
    assert metrics["delta_counts"] == dict(text_chunks=1, text_chars=len(PRIVATE),
                                           tool_chunks=1, tool_chars=len(PRIVATE))
    assert "sdk_observer_ms" not in metrics
    assert 0 <= metrics["first_delta_ms"] <= metrics["stream_ms"]
    assert "ttft_seconds" not in metrics


def test_sdk_stream_telemetry_projection(tmp_path):
    path = tmp_path / 'cc'
    trace = Evidence(path, 'cc', START)

    def send(kind, **data):
        trace.on_sdk_record(dict(type='stream_event', event=dict(type=kind, **data)))

    def flow(message_id, end, complete=True):
        send('message_start', message={'id': message_id})
        if complete:
            send('message_delta', delta={'stop_reason': 'end_turn'})
        send('message_stop', **end)

    flow('zero', {'sdk_observer_ms': 0, 'sdk_first_output_ms': 0, 'stream_start_ms': 0})
    flow('normal', {'sdk_observer_ms': 12, 'sdk_first_output_ms': 7, 'stream_start_ms': 3})
    flow('late', {'sdk_observer_ms': 8, 'sdk_first_output_ms': 9, 'stream_start_ms': 4})
    flow('bad-observer-type', {'sdk_observer_ms': True, 'sdk_first_output_ms': 0, 'stream_start_ms': 5})
    flow('missing-observer', {'sdk_first_output_ms': 0, 'stream_start_ms': 6})
    flow('bad-first-type', {'sdk_observer_ms': 10, 'sdk_first_output_ms': '3', 'stream_start_ms': 2})
    flow('bad-observer-range', {'sdk_observer_ms': 2**53, 'sdk_first_output_ms': 1, 'stream_start_ms': 2})
    flow('bad-start-range', {'sdk_observer_ms': 10, 'sdk_first_output_ms': 3, 'stream_start_ms': 2**53})
    flow('missing-fields', {})
    flow('incomplete', {'sdk_observer_ms': 10, 'sdk_first_output_ms': 2, 'stream_start_ms': 1}, complete=False)
    trace.finish()
    rows = [r for r in read(path) if r['kind'] == 'sdk_stream']
    projected = [(r.get('stream_start_ms'), r.get('sdk_observer_ms'), r.get('sdk_first_output_ms')) for r in rows]
    assert projected == [
        (0, 0, 0), (3, 12, 7), (4, 8, None), (5, None, None), (6, None, None),
        (2, 10, None), (2, None, None), (None, 10, 3), (None, None, None), (None, None, None),
    ]


def test_oi_and_reduced_sdk_preserve_only_checked_delivery_counts(tmp_path):
    clean = dict(text_chunks=2, text_chars=6, tool_chunks=0, tool_chars=0)
    for client in ("oi", "cc", "cherry"):
        path = tmp_path / client
        trace = Evidence(path, client, START)
        for i, counts in enumerate([dict(clean, extra=PRIVATE), None, dict(clean, text_chars=True),
                                    dict(clean, text_chars=1), dict(clean, tool_chars=1),
                                    dict(clean, text_chars=2**53), dict(clean, text_chunks=0),
                                    dict(clean, tool_chunks=1.0), clean], 1):
            valid = i < 9
            if client == "oi":
                metrics = dict(stream=True, stream_complete=valid, elapsed_seconds=1,
                               stream_start_ms=2, first_delta_ms=1, stream_ms=100,
                               delta_counts=counts, sdk_observer_ms=321)
                trace.on_event(event("model_completed", i, metrics=metrics))
            else:
                def emit(kind, **data):
                    trace.on_sdk_record(dict(type="stream_event", event=dict(type=kind, **data)))
                emit("message_start", message={"id": PRIVATE})
                emit("content_block_delta", delta={"type": "text_delta"})
                if valid:
                    emit("message_delta", delta={"stop_reason": "end_turn"})
                emit("message_stop", delta_counts=counts, sdk_observer_ms=321 if i != 2 else True)
        trace.finish()
        rows = [r for r in read(path) if r["kind"] in ("model_completed", "sdk_stream")]
        assert len(rows) == 9 and rows[0]["delta_counts"] == clean
        assert all("delta_counts" not in r for r in rows[1:])
        if client != "oi":
            assert rows[0]["sdk_observer_ms"] == 321
        else:
            assert "sdk_observer_ms" not in rows[0]
        assert "sdk_observer_ms" not in rows[1] and "sdk_observer_ms" not in rows[-1]


@settings(max_examples=25, database=None)
@given(st.lists(st.text(max_size=15), max_size=10))
def test_delta_sizes_match_joined_codepoints(parts):
    from adapters.model.anthropic_messages import MessageDeltaCounts

    counter = MessageDeltaCounts()
    for part in parts:
        counter.add({"type": "text_delta", "text": part})
    assert counter.snapshot() == dict(text_chunks=sum(bool(x) for x in parts),
                                      text_chars=len("".join(parts)), tool_chunks=0, tool_chars=0)


def test_sdk_overlapping_streams_and_incomplete_boundaries(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    stream(trace, "message_start", message={"id": "root", "usage": {"output_tokens": 1}})
    stream(trace, "message_start", parent=PRIVATE, message={"id": "child"})
    stream(trace, "message_delta", parent=PRIVATE, usage={"output_tokens": 9},
           delta={"stop_reason": "end_turn"})
    stream(trace, "message_stop", parent=PRIVATE)
    stream(trace, "message_stop")
    stream(trace, "message_start", message={"id": "interrupted"})
    stream(trace, "message_start", message={"id": "missing-stop"})
    stream(trace, "message_delta", usage={"output_tokens": 4}, delta={"stop_reason": PRIVATE})
    assert verify_trace(path, START, finish_sdk(trace))
    child, root, interrupted, last, result = read(path)
    assert child["parent"] and child["output_tokens"] == 9 and child["complete"]
    assert "output_tokens" not in root and "parent" not in root
    assert [x["boundary"] for x in (root, interrupted, last)] == ["stop", "replaced", "result"]
    assert all(not x["complete"] for x in (root, interrupted, last))
    assert last["stop"] == "other" and result["status"] == "completed"


@pytest.mark.parametrize("reason", [True, "  ", None, [PRIVATE]])
def test_invalid_stop_reason_does_not_certify_a_stream(tmp_path, reason):
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    stream(trace, "message_start", message={"id": PRIVATE})
    stream(trace, "message_delta", delta={"stop_reason": reason})
    stream(trace, "message_stop")
    assert verify_trace(path, START, finish_sdk(trace))
    row, _ = read(path)
    assert not row["complete"] and "stop" not in row


def test_stream_interrupted_before_result_keeps_evidence_not_a_terminal(tmp_path):
    path = tmp_path / "trace"
    trace = Evidence(path, "cc", START)
    stream(trace, "message_start", message={"id": PRIVATE})
    stream(trace, "message_delta", usage={"output_tokens": 17})
    receipt = trace.finish()
    assert not receipt.terminal and not verify_trace(path, START, receipt)
    assert trace.finish() == receipt
    row, = read(path)
    assert not row["complete"] and row["boundary"] == "finish" and row["output_tokens"] == 17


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
    assert audit.hook_confirmed_results == 1 and audit.hook_outcome_conflicts == 0


@pytest.mark.parametrize("client", ["cc", "cherry"])
@pytest.mark.parametrize("failed", [True, False])
def test_sdk_outcomes_are_checked_per_call_even_when_totals_match(tmp_path, client, failed):
    path = tmp_path / "trace"
    trace = Evidence(path, client, START)
    emit = trace.on_sdk_record
    ok, bad = "PostToolUse", "PostToolUseFailure"
    # Reversed outcomes on a and b have identical aggregate success and failure counts.
    for key in ("a", "b", "c", "d", "e"):
        emit(dict(type="tool_use", id=key, name="Read"))
        if key != "d":
            emit(dict(type="hook", hook_event_name="PreToolUse", tool_use_id=key))
    for key, name in (("b", ok), ("a", bad), ("c", bad if failed else ok), ("e", ok)):
        emit(dict(type="hook", hook_event_name=name, tool_use_id=key))
    for key, error in (("c", failed), ("d", True), ("a", False), ("b", True), ("e", False)):
        emit(dict(type="tool_result", tool_use_id=key, is_error=error))
    emit(dict(type="hook", hook_event_name=bad, tool_use_id="e"))
    emit(dict(type="result", session_id=PRIVATE, inputId="item", outcome="completed",
              subtype="success", is_error=False, facts=["placed"]))
    audit = audit_trace(path, START, trace.finish())
    assert audit.paired and audit.requests == audit.results == 5
    assert audit.failures == 2 + failed and audit.post_failure_hooks == 2 + failed
    assert audit.hook_confirmed_results == 1 and audit.hook_outcome_conflicts == 3
    assert audit.requests_without_pre_hook == 1 and audit.unexpected_hooks == 1


@given(st.permutations(("request", "result", "pre", "post")), st.booleans(),
       st.sampled_from(("request", "result", "pre", "post", "none")))
@settings(max_examples=60, database=None)
def test_hook_confirmation_needs_unique_events_in_any_order(order, failed, duplicate):
    from adapters.harnessbench.evidence import _ToolLedger

    records = {
        "request": dict(kind="tool_started"),
        "result": dict(kind="tool_completed", status="failed" if failed else "completed"),
        "pre": dict(kind="hook", event="PreToolUse"),
        "post": dict(kind="hook", event="PostToolUseFailure" if failed else "PostToolUse"),
    }
    ledger = _ToolLedger()
    for name in order:
        for _ in range(1 + (name == duplicate)):
            ledger.observe(dict(records[name], client="cc", call="call"))
    audit = ledger.summary(True)
    assert audit.hook_outcome_conflicts == 0
    assert audit.hook_confirmed_results == int(duplicate == "none")
    assert audit.paired == (duplicate not in ("request", "result"))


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
    assert audit.hook_confirmed_results is audit.hook_outcome_conflicts is audit.post_failure_hooks is None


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
