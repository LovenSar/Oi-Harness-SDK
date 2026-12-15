"""Worker entry template: task.json -> runtime -> result.json + receipt."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness.examples.minimal_adapter import EchoAdapter
from oi_core import (
    RunResult,
    RunStatus,
    SubtaskGrant,
    SubtaskReceipt,
    TaskAdapter,
    TurnDecision,
)
from oi_core.worker import (
    RESULT_FILE_NAME,
    WorkerTaskFile,
    run_worker,
    stable_run_id,
    synthesize_receipt,
    write_receipt,
)

TASK_FILE_NAME = "task.json"


def _grant_payload(**overrides):
    payload = {
        "contract_version": 1,
        "child_id": "child-1",
        "parent_id": "parent-1",
        "depth": 1,
        "limits": {
            "max_attempts": 2,
            "max_turns": 4,
            "max_model_tokens": 1000,
            "deadline_epoch": 1730000000.0,
        },
    }
    payload.update(overrides)
    return payload


def _task_payload(**overrides):
    payload = {
        "contract_version": 1,
        "adapter": "demo",
        "grant": _grant_payload(),
        "input": "hello worker",
        "task": "echo the input",
    }
    payload.update(overrides)
    return payload


def _write_task(directory, payload=None):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / TASK_FILE_NAME
    path.write_text(json.dumps(payload if payload is not None
                               else _task_payload()), encoding="utf-8")
    return path


def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _completed_result(text="stub answer"):
    return RunResult(
        status=RunStatus.COMPLETED,
        messages=[{"role": "assistant", "content": text}],
        turns=1,
        tool_calls=(),
        tool_results=(),
        request_attempts=2,
        accounted_model_tokens=120,
        input_tokens=80,
        output_tokens=40,
    )


class _FakeRuntime:
    def __init__(self, result):
        self.result = result
        self.ran = False

    def run(self):
        self.ran = True
        return self.result


class StubAdapter(TaskAdapter):
    """Minimal domain adapter carrying a domain status and observed usage."""

    domain = "demo"
    domain_status = "accepted"

    def __init__(self, result=None):
        self.result = result if result is not None else _completed_result()

    def task_budget(self):
        return {"max_turns": 2}

    def task_deadline(self):
        return None

    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        return _FakeRuntime(self.result)

    def handle_result(self, result):
        return TurnDecision(True, result.status.value, "done")

    def handle_skip(self):
        return TurnDecision(True, "failed", "adapter returned no runtime")


class ExplodingAdapter(StubAdapter):
    def build_runtime(self, *, cancel_event=None, resume_plan=None):
        raise RuntimeError("boom")


class BadResultAdapter(StubAdapter):
    def handle_result(self, result):
        raise ValueError("cannot interpret")


def test_valid_task_runs_and_writes_result_and_receipt(tmp_path):
    task_path = _write_task(tmp_path)
    assert run_worker(task_path, StubAdapter()) == 0

    document = _read_json(tmp_path / RESULT_FILE_NAME)
    assert document["adapter"] == "demo"
    assert document["status"] == "completed"
    assert document["outcome"] == "completed"
    assert document["domain"] == "demo"
    assert document["domain_status"] == "accepted"
    assert document["run_id"] == document["receipt"]["run_id"]

    receipt = SubtaskReceipt.from_dict(document["receipt"])
    assert receipt.child_id == "child-1"
    assert receipt.parent_id == "parent-1"
    assert receipt.session_id == "child-1"
    assert receipt.outcome == "completed"
    assert receipt.reason == "done"
    assert receipt.summary == "stub answer"
    assert receipt.result_ref == RESULT_FILE_NAME
    assert receipt.limits == SubtaskGrant.from_dict(_grant_payload()).limits
    assert receipt.usage.attempts == 2
    assert receipt.usage.tokens == 120
    assert receipt.usage.input_tokens == 80
    assert receipt.usage.output_tokens == 40
    assert receipt.usage.tool_uses == 0
    assert receipt.usage.duration_ms is not None
    assert receipt.usage.usage_complete is False
    assert receipt == SubtaskReceipt.from_dict(receipt.to_dict())


def test_worker_runs_a_real_agent_runtime(tmp_path):
    task_path = _write_task(
        tmp_path, _task_payload(adapter="echo", input="hello worker"))
    assert run_worker(task_path, EchoAdapter("hello worker")) == 0

    document = _read_json(tmp_path / RESULT_FILE_NAME)
    receipt = SubtaskReceipt.from_dict(document["receipt"])
    assert receipt.outcome == "completed"
    assert receipt.summary == "echo: hello worker"


def test_missing_grant_is_rejected(tmp_path):
    payload = _task_payload()
    del payload["grant"]
    task_path = _write_task(tmp_path, payload)

    with pytest.raises(ValueError, match="grant"):
        WorkerTaskFile.load(task_path)
    with pytest.raises(ValueError, match="grant"):
        run_worker(task_path, StubAdapter())
    assert not (tmp_path / RESULT_FILE_NAME).exists()


@pytest.mark.parametrize("grant", [
    None,
    "not-an-object",
    {"contract_version": 2, "child_id": "c", "parent_id": "p",
     "depth": 1, "limits": {}},
    {"contract_version": 1, "child_id": "", "parent_id": "p",
     "depth": 1, "limits": {}},
    {"contract_version": 1, "child_id": "c", "parent_id": "p", "depth": 1},
    {"contract_version": 1, "child_id": "c", "parent_id": "p",
     "depth": 1, "limits": {"max_turns": 0}},
])
def test_invalid_grant_is_rejected(tmp_path, grant):
    task_path = _write_task(tmp_path, _task_payload(grant=grant))
    with pytest.raises(ValueError):
        WorkerTaskFile.load(task_path)
    with pytest.raises(ValueError):
        run_worker(task_path, StubAdapter())
    assert not (tmp_path / RESULT_FILE_NAME).exists()


def test_non_json_task_file_is_rejected(tmp_path):
    path = Path(tmp_path) / TASK_FILE_NAME
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        WorkerTaskFile.load(path)


def test_adapter_error_still_writes_a_failed_receipt(tmp_path):
    task_path = _write_task(tmp_path)
    assert run_worker(task_path, ExplodingAdapter()) == 1

    document = _read_json(tmp_path / RESULT_FILE_NAME)
    assert document["status"] == "failed"
    receipt = SubtaskReceipt.from_dict(document["receipt"])
    assert receipt.outcome == "failed"
    assert "RuntimeError" in receipt.reason
    assert "boom" in receipt.reason
    assert receipt.usage.attempts is None
    assert receipt.usage.tokens is None
    assert receipt.usage.tool_uses is None
    assert receipt.usage.usage_complete is False
    assert receipt.usage.duration_ms is not None


def test_result_handler_error_keeps_observed_usage(tmp_path):
    task_path = _write_task(tmp_path)
    assert run_worker(task_path, BadResultAdapter()) == 1

    receipt = SubtaskReceipt.from_dict(
        _read_json(tmp_path / RESULT_FILE_NAME)["receipt"])
    assert receipt.outcome == "failed"
    assert "cannot interpret" in receipt.reason
    assert receipt.summary == "stub answer"
    assert receipt.usage.attempts == 2
    assert receipt.usage.tokens == 120


def test_replay_yields_the_same_run_id(tmp_path):
    task_path = _write_task(tmp_path)
    assert run_worker(task_path, StubAdapter()) == 0
    first = _read_json(tmp_path / RESULT_FILE_NAME)["receipt"]["run_id"]
    assert run_worker(task_path, StubAdapter()) == 0
    second = _read_json(tmp_path / RESULT_FILE_NAME)["receipt"]["run_id"]

    task = WorkerTaskFile.load(task_path)
    assert first == second == task.run_id
    assert first == stable_run_id(task.grant.child_id, task.identity)

    changed = WorkerTaskFile.from_dict(_task_payload(input="something else"))
    assert changed.run_id != first

    pinned = WorkerTaskFile.from_dict(_task_payload(task_id="fixed-task"))
    assert pinned.identity == "fixed-task"
    assert pinned.run_id == stable_run_id("child-1", "fixed-task")
    assert pinned.run_id != first


def test_synthesize_receipt_keeps_unobserved_fields_none(tmp_path):
    task = WorkerTaskFile.from_dict(_task_payload())
    receipt = synthesize_receipt(
        task, status="max_turns", duration_ms=25, reason="turn cap",
        summary="partial", result_ref=RESULT_FILE_NAME,
        domain="demo", domain_status="needs_review")

    path = Path(tmp_path) / "receipt.json"
    write_receipt(path, receipt)
    restored = SubtaskReceipt.from_dict(_read_json(path))

    assert restored == receipt
    assert restored.outcome == "failed"
    assert restored.reason == "turn cap"
    assert restored.summary == "partial"
    assert restored.domain == "demo"
    assert restored.domain_status == "needs_review"
    assert restored.limits == task.grant.limits
    for name in ("attempts", "tokens", "input_tokens", "output_tokens",
                 "tool_uses"):
        assert getattr(restored.usage, name) is None
    assert restored.usage.duration_ms == 25
    assert restored.usage.usage_complete is False


def test_runtime_factory_overrides_adapter_build_runtime(tmp_path):
    task_path = _write_task(tmp_path)
    seen = []

    def factory(task):
        seen.append(task)
        return _FakeRuntime(_completed_result("from factory"))

    assert run_worker(task_path, StubAdapter(), runtime_factory=factory) == 0

    document = _read_json(tmp_path / RESULT_FILE_NAME)
    assert document["receipt"]["summary"] == "from factory"
    assert len(seen) == 1
    assert seen[0].grant.child_id == "child-1"


def test_runtime_factory_may_take_no_arguments(tmp_path):
    task_path = _write_task(tmp_path)
    assert run_worker(
        task_path, StubAdapter(),
        runtime_factory=lambda: _FakeRuntime(_completed_result("zero"))) == 0
    assert _read_json(tmp_path / RESULT_FILE_NAME)["receipt"]["summary"] == "zero"


def test_injected_clock_measures_duration(tmp_path):
    task_path = _write_task(tmp_path)
    ticks = iter([100.0, 100.25])
    assert run_worker(task_path, StubAdapter(), clock=lambda: next(ticks)) == 0

    receipt = SubtaskReceipt.from_dict(
        _read_json(tmp_path / RESULT_FILE_NAME)["receipt"])
    assert receipt.usage.duration_ms == 250


def test_task_file_round_trips_and_accepts_named_aliases():
    task = WorkerTaskFile.from_dict({
        "adapter_name": "demo",
        "grant": _grant_payload(),
        "input_text": "hello",
        "task_text": "do it",
        "task_id": "t1",
    })
    assert task.adapter == "demo"
    assert task.input == "hello"
    assert task.task == "do it"
    assert task.identity == "t1"
    assert WorkerTaskFile.from_dict(task.to_dict()) == task
