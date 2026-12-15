from __future__ import annotations

import ast
import inspect
import json

from adapters.ctf import ctf_command_monitor
from adapters.ctf.ctf_command_monitor import CTFCommandMonitor


def observe(monitor, sequence, *, tool="bash", command="printf probe",
            output="no result", status="ok", progress=False,
            progress_kind="none"):
    return monitor.observe(
        sequence=sequence, tool_name=tool, arguments={"command": command},
        status=status, output_text=output, semantic_progress=progress,
        progress_kind=progress_kind)


def test_monitor_does_not_import_clock_modules():
    tree = ast.parse(inspect.getsource(ctf_command_monitor))
    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_modules.update(alias.name.split(".", 1)[0]
                                    for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".", 1)[0])
    assert imported_modules.isdisjoint({"time", "datetime"})


def test_four_commands_without_progress_trigger_review_immediately():
    monitor = CTFCommandMonitor()
    states = [
        observe(monitor, 1, command="pwd", output="empty 1"),
        observe(monitor, 2, command="ls /tmp", output="empty 2"),
        observe(monitor, 3, command="id", output="empty 3"),
        observe(monitor, 4, command="file target", output="empty 4"),
    ]
    assert [state["action"] for state in states] == [
        "continue", "continue", "continue", "review"]
    assert states[-1]["command_sequence"] == 4


def test_repeated_command_review_then_handoff_and_new_fact_resets():
    monitor = CTFCommandMonitor()
    first = observe(monitor, 1, command="curl /health", output="empty")
    review = observe(monitor, 2, command="curl /health", output="empty")
    handoff = observe(monitor, 3, command="curl /health", output="empty")
    assert first["action"] == "continue"
    assert review["action"] == "review"
    assert handoff["action"] == "handoff"
    assert review["threshold"] == handoff["threshold"]
    assert review["threshold"] > review["stall_score"]
    assert review["next_check_in"] == 1
    assert handoff["next_check_in"] == 0
    assert review["repeat_count"] > first["repeat_count"]

    monitor = CTFCommandMonitor()
    observe(monitor, 1, command="curl /health", output="empty")
    progress = observe(
        monitor, 2, command="curl /health", output="new finding",
        progress=True, progress_kind="blackboard_findings")
    after_progress = observe(
        monitor, 3, command="curl /health", output="no result")
    assert progress["action"] == "continue"
    assert progress["stall_score"] == 0
    assert progress["consecutive_no_progress"] == 0
    assert progress["progress_kind"] == "blackboard_findings"
    assert after_progress["action"] == "continue"
    assert after_progress["stall_score"] < after_progress["threshold"]


def test_dynamic_weights_distinguish_batch_transient_and_repeated_failures():
    monitor = CTFCommandMonitor()
    endpoint_a = observe(
        monitor, 1, command="curl https://a.invalid",
        output="connection refused", status="failed")
    endpoint_b = observe(
        monitor, 2, command="curl https://b.invalid",
        output="connection timed out", status="failed")
    repeated = observe(
        monitor, 3, command="curl https://b.invalid",
        output="connection timed out", status="failed")
    assert endpoint_a["weight"] == endpoint_b["weight"]
    assert repeated["weight"] > endpoint_b["weight"]
    assert endpoint_a["action"] == endpoint_b["action"] == "continue"

    short_batch = observe(
        CTFCommandMonitor(), 1, tool="bash_batch",
        command="batch: enumerate", output="x")
    wide_batch = observe(
        CTFCommandMonitor(), 1, tool="bash_batch",
        command="batch: enumerate", output="x" * 12_000)
    assert short_batch["command_class"] == "exploration_bash_batch"
    assert short_batch["weight"] == wide_batch["weight"] > 1.0


def test_control_commands_do_not_spend_exploration_budget():
    monitor = CTFCommandMonitor()
    exploration = observe(monitor, 1, command="id", output="empty")
    send = observe(monitor, 2, tool="send_message", output="Message sent")
    read = observe(monitor, 3, tool="read_file", output="file contents")
    write = observe(monitor, 4, tool="write_file", output="written")
    confirmed = observe(
        monitor, 5, tool="record_answer",
        output="Recorded answer for 'q1'.")
    assert exploration["stall_score"] == 1.0
    assert send["weight"] == read["weight"] == write["weight"] == 0
    assert send["consecutive_no_progress"] == 1
    assert confirmed["stall_score"] == 0
    assert confirmed["consecutive_no_progress"] == 0
    assert confirmed["progress_kind"] == "recorded_answer"
    submitted = observe(
        monitor, 6, tool="submit_flag", output="✅ CORRECT")
    assert submitted["stall_score"] == 0
    assert submitted["progress_kind"] == "submission_success"


def test_serialized_state_contains_only_safe_digests_and_categories():
    monitor = CTFCommandMonitor()
    state = observe(
        monitor, 1,
        command=("curl -H 'Authorization: Bearer COMMAND_SECRET_MARKER' "
                 "https://example.invalid/?token=QUERY_SECRET_MARKER"),
        output="OUTPUT_SECRET_MARKER")
    payload = json.dumps(state, sort_keys=True)
    assert "COMMAND_SECRET_MARKER" not in payload
    assert "QUERY_SECRET_MARKER" not in payload
    assert "OUTPUT_SECRET_MARKER" not in payload
    assert "arguments" not in state
    assert "output" not in state
    assert len(state["command_digest"]) == 64
    assert len(state["output_digest"]) == 64


def test_distinct_flag_evidence_is_progress_without_disclosing_the_flag():
    monitor = CTFCommandMonitor()
    first = observe(
        monitor, 1, command="cat result.txt",
        output="candidate FLAG{first_unique_value}",
        progress=True, progress_kind="signal")
    second = observe(
        monitor, 2, command="cat result.txt",
        output="candidate FLAG{second_unique_value}",
        progress=True, progress_kind="signal")
    repeated = observe(
        monitor, 3, command="cat result.txt",
        output="candidate FLAG{second_unique_value}",
        progress=True, progress_kind="signal")
    assert first["progress_kind"] == second["progress_kind"] == "signal"
    assert second["stall_score"] == 0
    assert repeated["progress_kind"] == "none"
    assert repeated["weight"] > 0
    assert "FLAG{" not in json.dumps([first, second, repeated])
