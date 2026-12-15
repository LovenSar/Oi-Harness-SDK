"""D3 atoms: results-applied materialization marker short-circuit and fallback.

Real SQLite in tmp_path. Covers: marker hit skips the event scan even when events
were archived away; digest mismatch falls back to a full scan and fails closed;
a missing marker scans the events, passes, and writes the marker back.
"""
from __future__ import annotations

import pytest

from agent_runtime.domains.ctf_journal import CTFRunJournal, CTFJournalError
from oi_core.contracts import ModelResponse, ToolCall, ToolResult
from oi_core.storage import SQLiteRuntimeStore


def _committed_store(path, session: str = "s1", run: str = "r1", call_id: str = "c1"):
    """Build one finished run with a committed tool result, no applied event yet."""
    store = SQLiteRuntimeStore(path)
    store.create_session(session, {"workspace": "/tmp"})
    store.begin_run(session, run, [{"role": "user", "content": "hi"}])
    call = ToolCall(call_id, "bash", {"command": "true"})
    store.commit_model_response(
        session, run, "t1",
        ModelResponse(text="a", tool_calls=(call,), history_items=()))
    store.start_tool_calls(run, [call])
    result = ToolResult(call_id, "bash", "ok")
    store.finish_tool_call(run, result)
    store.commit_tool_results(
        session, run, [result], [{"role": "user", "content": "[tool result] ok"}])
    store.finish_run(session, run, "completed", {"ok": True})
    return store


def test_marker_hit_skips_event_scan(tmp_path):
    """Events archived away still pass when a matching marker is present."""
    store = _committed_store(tmp_path / "r.sqlite3")
    calls = store.list_tool_invocations("r1")
    digest = CTFRunJournal._run_applied_digest(calls)
    store.upsert_domain_results_marker("r1", len(calls), digest)
    store._db.execute("DELETE FROM events")  # simulate archived event rows
    CTFRunJournal._require_domain_results_applied(store, "s1")
    assert store.get_domain_results_marker("r1")["digest"] == digest
    store.close()


def test_digest_mismatch_falls_back_and_fails_closed(tmp_path):
    """A stale marker must not silence a broken ledger; fallback scan fails closed."""
    store = _committed_store(tmp_path / "r.sqlite3")
    store.upsert_domain_results_marker("r1", 1, "0" * 64)
    with pytest.raises(CTFJournalError):
        CTFRunJournal._require_domain_results_applied(store, "s1")
    store.close()


def test_marker_hit_does_not_skip_invocation_state_check(tmp_path):
    """A matching marker must not mask an uncommitted invocation; state check stays fail-closed."""
    store = _committed_store(tmp_path / "r.sqlite3")
    store._db.execute("UPDATE tool_invocations SET state='prepared' WHERE run_id='r1'")
    calls = store.list_tool_invocations("r1")
    store.upsert_domain_results_marker("r1", len(calls),
                                       CTFRunJournal._run_applied_digest(calls))
    with pytest.raises(CTFJournalError):
        CTFRunJournal._require_domain_results_applied(store, "s1")
    store.close()


def test_missing_marker_scans_then_writes_marker(tmp_path):
    """First validation scans events, passes, and persists the marker for next start."""
    store = _committed_store(tmp_path / "r.sqlite3")
    invocation = store.get_tool_invocation("r1", "c1")
    result_hash = CTFRunJournal._result_sha256(invocation["result"])
    store.append_run_event(
        "s1", "r1", CTFRunJournal.RESULTS_APPLIED_EVENT,
        {"call_ids": ["c1"], "result_sha256": {"c1": result_hash}})
    assert store.get_domain_results_marker("r1") is None
    CTFRunJournal._require_domain_results_applied(store, "s1")
    marker = store.get_domain_results_marker("r1")
    assert marker is not None
    expected = CTFRunJournal._run_applied_digest(store.list_tool_invocations("r1"))
    assert marker["digest"] == expected
    store.close()
