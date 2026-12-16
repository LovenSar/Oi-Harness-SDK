"""Single-input comparison must reconcile the host, sealed trace and archive."""
import hashlib
import json
from dataclasses import replace

import pytest
from hypothesis import given, settings, strategies as st

from adapters.harnessbench.evidence import Evidence
from adapters.harnessbench.recording import JournalEnd, SdkArchive, verify_recording
from oi_core.contracts import RuntimeEvent


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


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
