"""Single-input comparison must reconcile the host, sealed trace and archive."""
import hashlib
import json
from dataclasses import replace
from itertools import combinations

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


def recording(tmp_path, client, *, status="completed", orphan=False, placed=True):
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
        archive = SdkArchive(owner, recovery, worker)
    grade = dict(environment=False, passed=True, artifact_sha=digest("product"),
                 judge_sha=digest("judge"), control_sha=digest("control"))
    return dict(client=client, manifest=manifest, run=run, grade=grade, archive=archive,
                path=path, receipt=trace.finish())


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
