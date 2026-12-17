"""Single-input comparison must reconcile the host, sealed trace and archive."""
import hashlib
import json
import shutil
import subprocess
from dataclasses import replace
from itertools import combinations
from pathlib import Path

import pytest
from hypothesis import given, settings, strategies as st

from adapters.harnessbench.evidence import Evidence, audit_trace
from adapters.harnessbench.recording import JournalEnd, SdkArchive, verify_recording
from oi_core.contracts import RuntimeEvent


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _round_audit(tmp_path, client, sizes, *, defect="", turns=7, tools=None, statuses=None):
    path = tmp_path / "counts"
    start = digest("manifest")
    trace = Evidence(path, client, start)
    seq = 0

    def oi(kind, **fields):
        nonlocal seq
        seq += 1
        trace.on_event(RuntimeEvent("e", "s", "r", identity, seq, kind, fields))

    def stream(kind, **fields):
        parent = "child" if defect == "child" else None
        trace.on_sdk_record(dict(type="stream_event", parent_tool_use_id=parent,
                                 event=dict(type=kind, **fields)))

    for index, n in enumerate(sizes):
        identity = "reused" if defect == "duplicate" else str(index)
        if client == "oi":
            if defect != "start":
                oi("model_started")
            metrics = dict(stream=True, stream_complete=defect != "partial",
                           stream_start_ms=1, stream_ms=1, elapsed_seconds=0.1)
            oi("model_completed", tool_calls=n + int(defect == "count"), metrics=metrics)
        else:
            stream("message_start", message={"id": identity})
        for j in range(n):
            key = f"{index}:{j}"
            name = tools[index][j] if tools else ("read_file" if client == "oi" else "Read")
            if client == "oi":
                oi("tool_started", name=name, call_id=key)
            else:
                trace.on_sdk_record(dict(type="tool_use", name=name, id=key))
        if client != "oi":
            reason = "tool_use" if n and defect != "stop" else "end_turn"
            stream("message_delta", delta={"stop_reason": reason})
            if defect != "partial":
                stream("message_stop")
        # The SDK message can close while tools are still running. Join results by ID.
        if defect != "missing":
            for j in reversed(range(n)):
                key = f"{index}:{j}"
                status = statuses[j] if statuses else "completed"
                if client == "oi":
                    oi("tool_completed", name=tools[index][j] if tools else "read_file",
                       call_id=key, status=status)
                else:
                    trace.on_sdk_record(dict(type="tool_result", tool_use_id=key, is_error=status == "failed"))
    if client == "oi":
        oi("run_summary", turns=turns, model_calls=len(sizes),
           tool_calls=sum(sizes) + int(defect == "summary"), status="completed")
        oi("run_finished", status="completed")
    else:
        trace.on_sdk_record(dict(type="result", session_id="s", inputId="i", facts=["placed"],
                                 outcome="completed", subtype="success", stop_reason="end_turn",
                                 is_error=False, num_turns=turns))
    return audit_trace(path, start, trace.finish(), expected_client=client)


def test_paired_tool_results_distinguish_cancellation_from_success(tmp_path):
    statuses = ["completed", "failed", "cancelled", "cancelled", "cancelled", "rejected",
                "timeout", "unknown-internal-state"]
    audit = _round_audit(tmp_path, "oi", [len(statuses), 0], statuses=statuses)
    assert audit.paired and audit.requests == audit.results == 8
    assert audit.failures == 2 and audit.messages.with_tools == 1
    counts = audit.outcomes
    assert (counts.completed, counts.failed, counts.rejected, counts.cancelled, counts.other) == (1, 1, 1, 3, 2)
    assert "unknown-internal-state" not in (tmp_path / "counts").read_text(encoding="utf-8")


@pytest.mark.parametrize("client", ["cc", "cherry"])
def test_sdk_result_counts_preserve_the_recorded_error_without_guessing_hooks(tmp_path, client):
    audit = _round_audit(tmp_path, client, [3, 0], statuses=["failed", "completed", "failed"])
    counts = audit.outcomes
    assert audit.hook_confirmed_results == 0 and audit.paired
    assert counts.failed == audit.failures == 2 and counts.completed == 1
    assert counts.cancelled == counts.rejected == counts.other == 0


@given(st.lists(st.sampled_from(["completed", "failed", "rejected", "cancelled", "timeout", None]),
                max_size=48))
@settings(max_examples=60, database=None)
def test_unmatched_and_duplicate_results_are_counted_but_never_certified(statuses):
    from adapters.harnessbench.evidence import _ToolLedger

    ledger = _ToolLedger()
    for i, value in enumerate(statuses, 1):
        ledger.observe(dict(kind="tool_completed", seq=i, call="same", status=value))
    audit = ledger.summary(False)
    counts = audit.outcomes
    assert audit.paired == (not statuses)
    assert audit.results == audit.unexpected_results == len(statuses)
    assert counts.completed + counts.failed + counts.rejected + counts.cancelled + counts.other == len(statuses)
    assert counts.other == statuses.count("timeout") + statuses.count(None)
    assert counts.cancelled == statuses.count("cancelled")
    assert audit.failures == statuses.count("failed") + statuses.count("rejected")


@pytest.mark.parametrize("client", ["oi", "cc", "cherry"])
def test_tool_groups_follow_message_boundaries_across_clients(tmp_path, client):
    if client == "oi":
        read, python, write, search, listing = "read_files", "run_python", "edit_text", "find_in_files", "list_dir"
    else:
        read, python, write, search, listing = "Read", "mcp__bench__run_python", "Edit", "Grep", "Glob"
    tools = [[read, python, read], [python, read], [read], [python], [write], [search, listing], []]
    audit = _round_audit(tmp_path, client, list(map(len, tools)), tools=tools)
    assert audit.paired and audit.requests == 10
    counts = audit.messages
    assert counts.with_tools == 6 and counts.multiple_tools == 3
    assert [(g.kinds, g.messages) for g in counts.tool_groups] == [
        (("list", "search"), 1), (("python",), 1), (("python", "read"), 2),
        (("read",), 1), (("write",), 1),
    ]


@pytest.mark.parametrize("client", ["oi", "cc", "cherry"])
def test_unknown_tool_drops_only_group_breakdown(tmp_path, client):
    tools = [["read_file" if client == "oi" else "Read"], ["private-tool-name"], []]
    audit = _round_audit(tmp_path, client, [1, 1, 0], tools=tools)
    assert audit.paired and audit.requests == audit.results == 2
    assert audit.messages.with_tools == 2 and audit.messages.tool_groups is None
    assert "private-tool-name" not in repr(audit)
    assert b"private-tool-name" not in (tmp_path / "counts").read_bytes()


@pytest.mark.parametrize("client", ["oi", "cc", "cherry"])
def test_complete_text_only_response_has_no_tool_groups(tmp_path, client):
    assert _round_audit(tmp_path, client, [0]).messages.tool_groups == ()


def test_group_counts_are_bounded_by_tool_categories(tmp_path):
    kinds = ("edit_text", "read_file", "find_text", "list_dir", "run_python", "recycle_file")
    batches = [items for size in range(1, 7) for items in combinations(kinds, size)]
    batches += [tuple(reversed(items)) for items in batches]
    tools = [*batches, ()]
    counts = _round_audit(tmp_path, "oi", list(map(len, tools)), tools=tools).messages
    assert counts.with_tools == 126
    assert len(counts.tool_groups) == len({g.kinds for g in counts.tool_groups}) == 63
    assert all(g.messages == 2 for g in counts.tool_groups)


@pytest.mark.parametrize("client", ["oi", "cc", "cherry"])
@pytest.mark.parametrize("turns", [7, 0, None, True, 1.5, 2**53])
def test_tool_batches_and_reported_turns_are_independent(tmp_path, client, turns):
    audit = _round_audit(tmp_path, client, [2, 1, 0], turns=turns)
    assert audit.paired and audit.requests == 3
    counts = audit.messages
    assert (counts.total, counts.with_tools, counts.multiple_tools) == (3, 2, 1)
    expected = turns if type(turns) is int and turns < 2**53 else None
    assert counts.reported_turns == expected


@pytest.mark.parametrize("client, defect", [
    ("oi", "start"), ("oi", "duplicate"), ("oi", "count"), ("oi", "summary"),
    ("oi", "missing"), ("oi", "partial"), ("cc", "missing"), ("cc", "duplicate"),
    ("cc", "partial"), ("cherry", "child"), ("cherry", "stop"),
])
def test_unconfirmed_counts_preserve_tool_audit(tmp_path, client, defect):
    audit = _round_audit(tmp_path, client, [2, 0], defect=defect)
    assert audit.messages is None and audit.requests == 2
    assert audit.paired == (defect != "missing")


@pytest.mark.parametrize("client", ["oi", "cc", "cherry"])
def test_only_final_response_can_end_a_comparable_sequence(tmp_path, client):
    assert _round_audit(tmp_path, client, [0, 1, 0]).messages is None


@given(st.lists(st.integers(min_value=1, max_value=9), max_size=15))
@settings(max_examples=50, database=None)
def test_message_accounting_is_invariant_to_parallel_batch_sizes(sizes):
    from adapters.harnessbench.evidence import _MessageTally

    tally = _MessageTally()
    calls = 0
    for i, size in enumerate([*sizes, 0]):
        for _ in range(size):
            calls += 1
            tally.observe(dict(kind="tool_started", client="cc", tool="Read"), calls)
        tally.observe(dict(kind="sdk_stream", client="cc", complete=True, message=str(i),
                           boundary="stop", stop="tool_use" if size else "end_turn"), calls)
    tally.observe(dict(kind="result", client="cc", status="completed", stop="end_turn",
                       turns=calls + 1), calls)
    counts = tally.counts()
    assert counts.total == len(sizes) + 1 and counts.with_tools == len(sizes)
    assert counts.multiple_tools == sum(n > 1 for n in sizes)
    assert counts.reported_turns == sum(sizes) + 1
    assert sum(g.messages for g in counts.tool_groups) == len(sizes)
    assert len(counts.tool_groups) == int(bool(sizes))


def recording(tmp_path, client, *, status="completed", orphan=False, placed=True,
              tool_calls=None, tool_statuses=None, tool_event_order="normal", tool_receipt=None):
    path = tmp_path / "events"
    session = digest("session")
    worker = digest("reader")
    start = dict(side=client, model="m")
    run = dict(verified=True, status=status, model=["m"])
    if client != "oi":
        start.update(input_id=digest("input"))
        if client == "cherry":
            start.update(worker_sha=worker)
    manifest = json.dumps(start).encode()
    trace = Evidence(path, client, hashlib.sha256(manifest).hexdigest())
    if client == "oi":
        trace.on_event(RuntimeEvent("id", "session", "run", "t", 1, "run_finished", dict(status=status)))
        archive = JournalEnd(digest("run"), status)
    else:
        if orphan:
            trace.on_sdk_record(dict(type="tool_use", id="orphan", name="Read"))
        tool_calls = list(tool_calls or ())
        tool_statuses = tool_statuses or {}

        def write_request(call_id, name):
            trace.on_sdk_record(dict(type="tool_use", id=call_id, name=name))

        def write_result(call_id):
            trace.on_sdk_record(dict(type="tool_result", tool_use_id=call_id,
                                     is_error=tool_statuses.get(call_id, "completed") == "failed"))

        ordered_results = list(reversed(tool_calls))
        if tool_event_order == "results_first":
            for call_id, _ in ordered_results:
                write_result(call_id)
            for call_id, name in tool_calls:
                write_request(call_id, name)
        else:
            for call_id, name in tool_calls:
                write_request(call_id, name)
            if tool_event_order == "duplicate_request" and tool_calls:
                write_request(*tool_calls[0])
            for call_id, _ in ordered_results:
                write_result(call_id)
            if tool_event_order == "duplicate_result" and tool_calls:
                write_result(tool_calls[0][0])
        facts = ["accepted", "placed"] if placed else ["accepted"]
        trace.on_sdk_record(dict(type="result", session_id="session", inputId="input",
                                 stop_reason="end_turn", subtype="success", is_error=False,
                                 outcome="completed", facts=facts))
        run.update(session_digest=session, outcome="completed")
        if client == "cherry":
            run.update(facts=facts)
        owner = dict(rc=0, extra=0, closed=True, errors=0)
        recovery = dict(rc=0, matched=1, hits=1, end=True, err=False, ordered=True,
                        session_digest=session, worker_sha=worker)
        if tool_receipt is not None:
            recovery["tool_receipt"] = tool_receipt
        archive = SdkArchive(owner, recovery, worker)
    grade = dict(environment=False, passed=True, artifact_sha=digest("product"),
                 judge_sha=digest("judge"), control_sha=digest("control"))
    return dict(client=client, manifest=manifest, run=run, grade=grade, archive=archive,
                path=path, receipt=trace.finish())


def expected_tool_receipt(tool_calls, *, statuses=None, session="session", input_text="input"):
    statuses = statuses or {}
    rows = sorted(
        (digest(call_id), f"{digest(call_id)}:{digest(name)}:{int(statuses.get(call_id, 'completed') == 'failed')}\n")
        for call_id, name in tool_calls
    )
    return dict(version=1, session_sha=digest(session), input_sha=digest(input_text),
                calls=len(tool_calls), sha256=digest("".join(line for _, line in rows)))


@pytest.mark.parametrize("client", ["oi", "cc", "cherry"])
def test_original_failure_cannot_be_upgraded_after_verification(tmp_path, client):
    args = recording(tmp_path, client)
    args["grade"]["passed"] = False
    result = verify_recording(**args)
    args["grade"]["passed"] = True
    args["run"]["model"].append("different")
    assert result.trial.run["archive_verified"] and result.audit.paired
    assert result.trial.normal_exit and result.trial.clean is False
    assert result.trial.run["model"] == ["m"]


@pytest.mark.parametrize("status", ["runtime_error", "needs_reconciliation"])
def test_journal_retains_unsuccessful_exit_even_with_a_passing_product(tmp_path, status):
    args = recording(tmp_path, "oi", status=status)
    trial = verify_recording(**args).trial
    assert trial.artifact and trial.clean is False
    args["archive"] = JournalEnd(digest("other"), status)
    with pytest.raises(ValueError):
        verify_recording(**args)
    args["run"]["status"] = "completed"
    args["archive"] = JournalEnd(digest("run"), "completed")
    with pytest.raises(ValueError):
        verify_recording(**args)


@pytest.mark.parametrize("part,key,value", [
    ("owner", "rc", False), ("owner", "extra", 1), ("owner", "closed", 1), ("owner", "errors", 1),
    ("recovery", "hits", True), ("recovery", "matched", 2), ("recovery", "ordered", False),
    ("recovery", "session_digest", digest("other")), ("recovery", "worker_sha", digest("other")),
    ("recovery", "rc", 1), ("recovery", "end", 1), ("recovery", "err", 0),
    ("run", "status", "failed"), ("run", "outcome", "failed"), ("run", "facts", ["placed"]),
    ("run", "api_status", 500),
    ("run", "session_digest", digest("other")), ("run", "verified", 1), ("run", "model", ["other"]),
])
def test_cross_session_or_incomplete_host_evidence_is_rejected(tmp_path, part, key, value):
    args = recording(tmp_path, "cherry")
    data = args["run"] if part == "run" else getattr(args["archive"], part)
    data[key] = value
    with pytest.raises(ValueError):
        verify_recording(**args)


@pytest.mark.parametrize("case", ["ack_only", "orphan", "forged", "swapped", "reader", "receipt"])
def test_receipt_alone_does_not_certify_a_trial(tmp_path, case):
    args = recording(tmp_path, "cherry", placed=case != "ack_only", orphan=case == "orphan")
    if case == "forged":
        args["manifest"] += b" "
    if case == "swapped":
        args["client"] = "cc"
    if case == "reader":
        args["archive"] = replace(args["archive"], worker_sha=digest("different"))
    if case == "receipt":
        args["receipt"] = replace(args["receipt"], records=True)
    with pytest.raises(ValueError):
        verify_recording(**args)


def test_new_start_bytes_always_break_the_chain(tmp_path):
    args = recording(tmp_path, "cc")

    @settings(max_examples=15, database=None)
    @given(st.text(alphabet=" \t\r\n", min_size=1, max_size=20))
    def check(suffix):
        with pytest.raises(ValueError):
            verify_recording(**{**args, "manifest": args["manifest"] + suffix.encode()})

    check()


def test_sdk_tool_receipt_hash_uses_sorted_ids_names_and_binary_status(tmp_path_factory):
    tools = [["Read", "mcp__bench__run_python"]]
    statuses = ["failed", "completed"]
    audit = _round_audit(tmp_path_factory.mktemp("sorted"), "cc", [2], tools=tools, statuses=statuses)
    pairs = [("0:0", "Read", 1), ("0:1", "mcp__bench__run_python", 0)]
    rows = sorted((digest(call_id), f"{digest(call_id)}:{digest(name)}:{state}\n")
                  for call_id, name, state in pairs)
    assert audit.paired
    assert audit.sdk_tool_receipt_sha == digest("".join(line for _, line in rows))
    assert _round_audit(tmp_path_factory.mktemp("empty-sdk"), "cc", [0]).sdk_tool_receipt_sha == digest("")
    assert _round_audit(tmp_path_factory.mktemp("empty-oi"), "oi", [0]).sdk_tool_receipt_sha is None
    unknown = _round_audit(tmp_path_factory.mktemp("unknown"), "cc", [1], tools=[["private-tool"]])
    assert unknown.paired and unknown.sdk_tool_receipt_sha is None


def test_sdk_tool_receipt_legacy_entry_and_untrusted_run_marker(tmp_path_factory):
    args = recording(tmp_path_factory.mktemp("sdk"), "cc")
    args["run"]["sdk_tool_receipts_verified"] = True
    verified = verify_recording(**args)
    assert verified.trial.run["archive_verified"] is True
    assert "sdk_tool_receipts_verified" not in verified.trial.run
    assert verified.audit.sdk_tool_receipt_sha == digest("")

    with pytest.raises(ValueError):
        verify_recording(**args, require_sdk_tool_receipts=True)

    oi = recording(tmp_path_factory.mktemp("oi"), "oi")
    oi_result = verify_recording(**oi, require_sdk_tool_receipts=True)
    assert oi_result.trial.run["archive_verified"] is True
    assert "sdk_tool_receipts_verified" not in oi_result.trial.run


def test_sdk_tool_receipt_verifies_independent_archive_projection(tmp_path):
    calls = [("call-b", "mcp__bench__run_python"), ("call-a", "Read")]
    statuses = {"call-b": "failed", "call-a": "completed"}
    tool_receipt = expected_tool_receipt(calls, statuses=statuses)
    args = recording(tmp_path, "cc", tool_calls=calls, tool_statuses=statuses,
                     tool_receipt=tool_receipt)
    result = verify_recording(**args, require_sdk_tool_receipts=True)
    assert result.audit.sdk_tool_receipt_sha == tool_receipt["sha256"]
    assert result.trial.run["sdk_tool_receipts_verified"] is True


@pytest.mark.parametrize("mutation", ["id", "name", "status", "input", "session"])
def test_sdk_tool_receipt_mismatches_are_rejected(tmp_path, mutation):
    calls = [("call-a", "Read")]
    statuses = {"call-a": "completed"}
    changed_calls, changed_statuses = calls, statuses
    session, input_text = "session", "input"
    if mutation == "id":
        changed_calls = [("other-call", "Read")]
    elif mutation == "name":
        changed_calls = [("call-a", "Write")]
    elif mutation == "status":
        changed_statuses = {"call-a": "failed"}
    elif mutation == "input":
        input_text = "other-input"
    else:
        session = "other-session"
    supplied = expected_tool_receipt(changed_calls, statuses=changed_statuses,
                                    session=session, input_text=input_text)
    args = recording(tmp_path, "cc", tool_calls=calls, tool_statuses=statuses,
                     tool_receipt=supplied)
    with pytest.raises(ValueError):
        verify_recording(**args)


@pytest.mark.parametrize("tool_event_order", ["results_first", "duplicate_result", "duplicate_request"])
def test_sdk_tool_receipt_withholds_unordered_or_repeated_pairs(tmp_path, tool_event_order):
    calls = [("call-a", "Read")]
    args = recording(tmp_path, "cc", tool_calls=calls,
                     tool_receipt=expected_tool_receipt(calls), tool_event_order=tool_event_order)
    with pytest.raises(ValueError):
        verify_recording(**args)


@pytest.mark.parametrize("required", [1, "yes", None])
def test_sdk_tool_receipt_requirement_is_strictly_boolean(tmp_path, required):
    with pytest.raises(ValueError):
        verify_recording(**recording(tmp_path, "cc"), require_sdk_tool_receipts=required)


def test_node_archive_projection_matches_python_chain_and_rejects_bad_archives(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is unavailable")
    module_path = Path(__file__).resolve().parents[3] / "harness/src/adapters/harnessbench/sdk_observer.mjs"
    input_sha = digest("input")
    body_sha = digest("body differs from UUID")
    script = r'''import { pathToFileURL } from "node:url";
const { projectArchivedTools } = await import(pathToFileURL(process.argv[1]));
const inputSha = process.argv[2];
const bodySha = process.argv[3];
const sessionId = "session";
const base = [
  { type: "user", session_id: sessionId, uuid: "input", message: { content: [{ type: "text", text: "body differs from UUID" }] } },
  { type: "assistant", session_id: sessionId, uuid: "assistant-uuid", message: { content: [
    { type: "tool_use", id: "call-b", name: "mcp__bench__run_python" },
    { type: "tool_use", id: "call-a", name: "Read" }
  ] } },
  { type: "user", session_id: sessionId, uuid: "result-uuid", message: { content: [
    { type: "tool_result", tool_use_id: "call-b", is_error: true },
    { type: "tool_result", tool_use_id: "call-a" }
  ] } }
];
function attempt(messages, sha = inputSha) {
  try { return { ok: true, value: projectArchivedTools(messages, { sessionId, inputSha: sha }) }; }
  catch (error) { return { ok: false, message: error.message }; }
}
const clone = value => structuredClone(value);
const wrongSession = clone(base); wrongSession[1].session_id = "other-session";
const missingResult = base.slice(0, 2);
const wrongId = clone(base); wrongId[2].message.content[0].tool_use_id = "other-call";
const wrongName = clone(base); wrongName[1].message.content[0].name = "";
const wrongStatus = clone(base); wrongStatus[2].message.content[0].is_error = "true";
const earlyResult = [base[0], base[2], base[1]];
const duplicateResult = clone(base); duplicateResult[2].message.content.push({ type: "tool_result", tool_use_id: "call-a" });
const mixedInput = clone(base); mixedInput[2].message.content.push({ type: "text", text: "second input" });
const duplicateRequest = clone(base); duplicateRequest[1].message.content.push({ type: "tool_use", id: "call-a", name: "Read" });
const childTool = clone(base); childTool[1].parent_tool_use_id = "parent-call";
const childAgentTool = clone(base); childAgentTool[1].parent_agent_id = "child-agent";
const missingUuid = clone(base); delete missingUuid[0].uuid;
const multipleInputs = clone(base); multipleInputs.splice(1, 0,
  { type: "user", session_id: sessionId, uuid: "other-input", message: { content: "second input" } });
const beforeInput = [base[1], base[0], base[2]];
const invalid = [wrongSession, missingResult, wrongId, wrongName, wrongStatus, earlyResult,
  duplicateResult, mixedInput, duplicateRequest, childTool, childAgentTool, missingUuid, multipleInputs,
  beforeInput].map(messages => attempt(messages));
const wrongInput = attempt(base, "0".repeat(64));
const bodyBoundInput = attempt(base, bodySha);
process.stdout.write(JSON.stringify({ receipt: attempt(base).value, invalid, wrongInput, bodyBoundInput }));
'''
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script, str(module_path), input_sha, body_sha],
        capture_output=True, text=True, check=True, timeout=30,
    )
    projected = json.loads(completed.stdout)
    assert all(not case["ok"] and case["message"] == "Invalid SDK archive"
               for case in projected["invalid"])
    assert not projected["wrongInput"]["ok"]
    assert not projected["bodyBoundInput"]["ok"]
    tool_receipt = projected["receipt"]
    calls = [("call-b", "mcp__bench__run_python"), ("call-a", "Read")]
    statuses = {"call-b": "failed", "call-a": "completed"}
    args = recording(tmp_path, "cc", tool_calls=calls, tool_statuses=statuses,
                     tool_receipt=tool_receipt)
    verified = verify_recording(**args, require_sdk_tool_receipts=True)
    assert verified.audit.sdk_tool_receipt_sha == tool_receipt["sha256"]
    assert verified.trial.run["sdk_tool_receipts_verified"] is True
