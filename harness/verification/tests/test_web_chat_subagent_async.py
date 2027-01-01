"""G0-1：web_chat 的 subagent 工具非阻塞提交，回执经 future 取回。

验收点：
1. ``subagent`` 提交后立即返回 ``{"child_id", "status": "running"}``，子代理
   还被挡住时父代理已经拿回控制权；
2. 终态回执通过 ``subagent_result`` 从 bridge 持有的 future 读取；
3. 只实现同步 ``dispatch`` 的旧桥保持原语义，仍返回回执文本。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from harness.tools.web_chat.subagents import WebSubagentBridge
from harness.tools.web_chat.subagents import _trusted_engineer_target_model
from harness.tools.web_chat.process_subagent import _validate_engineer_prompt_payload
from harness.tools.web_chat.prompt_profiles import sha256_utf8
from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import PromptProfile, RunResult, RunStatus, RuntimeEvent, ToolCall
from oi_core.context_handoff import ContextHandoff
from oi_core.engineer_envelope import (
    BinaryRubric, EngineerEnvelopeError, EngineerTaskEnvelope,
    engineer_subagent_request,
)
from oi_core.errors import (
    ModelErrorKind, ModelRequestError, ModelResponseErrorKind,
)
from oi_core.goal import GoalContractBundle, GoalContractBundleSet
from oi_core.intent_contract import IntentSlice
from oi_core.tasks import ChildRuntime
from oi_core.tasks.kernel import ChildRecord
from oi_core.tasks.subagent import SubagentReceipt


class _NullHub:
    def publish(self, *_args, **_kwargs):
        return None


class _RecordingHub:
    def __init__(self) -> None:
        self.events = []

    def publish(self, kind, **payload):
        self.events.append({"kind": kind, **payload})


class _Session:
    def __init__(self) -> None:
        self.session_id = "web-parent"
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.hub = _NullHub()
        self.workspace = "."
        self.engineer_batch_verifier = None


class _GatedChild:
    """子代理运行时：一直卡在 gate 上，直到测试放行才产出回执。"""

    def __init__(self, gate: threading.Event, task: str) -> None:
        self.gate = gate
        self.task = task

    def run(self):
        if not self.gate.wait(timeout=10):
            raise RuntimeError("test gate was never opened")
        return RunResult(
            RunStatus.COMPLETED,
            [{"role": "assistant", "content": f"已处理：{self.task}"}],
            1, (), (), run_id="child-run")


class _CancellableChild:
    """子代理运行时：收到 dispatcher 取消事件后立即结束。"""

    def __init__(self, cancel_event: threading.Event,
                 started: threading.Event, task: str) -> None:
        self.cancel_event = cancel_event
        self.started = started
        self.task = task

    def run(self):
        self.started.set()
        self.cancel_event.wait(timeout=10)
        status = (RunStatus.CANCELLED
                  if self.cancel_event.is_set() else RunStatus.COMPLETED)
        return RunResult(
            status,
            [{"role": "assistant", "content": f"已处理：{self.task}"}],
            1, (), (), run_id="cancellable-child-run")


def _engineer_bundle(suffix: str = "") -> GoalContractBundle:
    label = suffix or ""
    intent = IntentSlice(
        intent_id=f"intent-dispatch{label}", parent_goal_id="goal-dispatch",
        parent_intent_hash="a" * 64, step_id=f"step-{label or '1'}",
        objective="只读取授权文件", authorization_scope=(f"workspace/a{label}.txt",),
        prohibitions=("read unauthorized paths",), acceptance="file exists",
        status="verified", evidence_refs=("intent_verified",), generation=1,
    )
    envelope = EngineerTaskEnvelope(
        task_id=f"web-goal-task:web-parent:goal-dispatch{label}",
        goal_id="goal-dispatch", generation=1, intent_slice=intent,
        tool_allowlist=("read_file",),
        path_allowlist=(f"workspace/a{label}.txt",),
        acceptance_rubric=(BinaryRubric(
            "exists", "authorized file is readable", ("tool_success",),
        ),), required_evidence=("tool_success",),
        report_schema="oi.engineer.report.v1",
        prompt_profile=PromptProfile(
            prompt_id="engineer.authorization_first",
            prompt_version="1",
            model_id="gpt-6.3-astra",
            task_types=("goal_engineer",),
            template_sha256="c" * 64,
        ),
    )
    handoff = ContextHandoff(
        handoff_id=f"handoff-dispatch{label}", source_provider="svip",
        source_model_id="deepseek-advisor", target_provider="svip",
        target_model_id="gpt-6.3-astra", source_generation=1,
        sparse_intent_hash=intent.intent_hash,
        context_digest_sha256="b" * 64, handoff_mode="sparse_projection",
        context_window_tokens=128000, observed_ratio=0.8,
        threshold_ratio=0.8, reason="advisor selected engineer",
    )
    return GoalContractBundle(intent, envelope, handoff)


def _poll_receipt(executor: WebToolExecutor, child_id: str,
                  timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        result = executor.execute(ToolCall(
            "poll", "subagent_result", {"child_id": child_id}))
        last = result.output
        if not last.startswith("{"):
            return last
        if json.loads(last).get("status") != "running":
            return last
        time.sleep(0.02)
    raise AssertionError(f"child {child_id} did not finish: {last}")


def _child_prompt_payload(bundle: GoalContractBundle,
                          template: str = "trusted engineer prompt") -> dict:
    profile = PromptProfile(
        prompt_id="engineer.authorization_first", prompt_version="1",
        model_id="gpt-6.3-astra", task_types=("goal_engineer",),
        template_sha256=sha256_utf8(template),
    )
    envelope = replace(bundle.engineer_envelope, envelope_hash="",
                       prompt_profile=profile)
    request = engineer_subagent_request(envelope)
    from harness.tools.web_chat.subagents import SUBAGENT_INSTRUCTION
    return {
        "task": request.task,
        "model": profile.model_id,
        "prompt_profile": profile.to_dict(),
        "engineer_prompt_template": template,
        "system_prompt": f"{template}\n{SUBAGENT_INSTRUCTION}",
    }


def test_child_revalidates_parent_resolved_engineer_prompt_payload():
    payload = _child_prompt_payload(_engineer_bundle())
    envelope = _validate_engineer_prompt_payload(
        payload, SimpleNamespace(model=payload["model"]),
    )
    assert envelope is not None
    assert envelope.prompt_profile is not None


@pytest.mark.parametrize("field, value", [
    ("model", "gpt-6.3-fable"),
    ("engineer_prompt_template", "tampered template"),
    ("system_prompt", "tampered system prompt"),
])
def test_child_rejects_tampered_engineer_prompt_payload(field, value):
    payload = _child_prompt_payload(_engineer_bundle())
    payload[field] = value
    with pytest.raises(ValueError):
        _validate_engineer_prompt_payload(
            payload, SimpleNamespace(model=payload["model"]),
        )


@pytest.mark.parametrize("profile_change", [
    {"model_id": "gpt-6.3-fable"},
    {"task_types": ["ordinary"]},
    {"template_sha256": "0" * 64},
])
def test_child_rejects_tampered_prompt_profile_fields(profile_change):
    payload = _child_prompt_payload(_engineer_bundle())
    payload["prompt_profile"] = {
        **payload["prompt_profile"], **profile_change,
    }
    with pytest.raises(ValueError):
        _validate_engineer_prompt_payload(
            payload, SimpleNamespace(model=payload["model"]),
        )


def test_child_rejects_missing_profile_and_template_for_engineer_envelope():
    payload = _child_prompt_payload(_engineer_bundle())
    payload.pop("prompt_profile")
    payload.pop("engineer_prompt_template")
    with pytest.raises(ValueError):
        _validate_engineer_prompt_payload(
            payload, SimpleNamespace(model="gpt-6.3-astra"),
        )


def test_child_required_engineer_profile_rejects_replaced_task():
    payload = _child_prompt_payload(_engineer_bundle())
    payload["task"] = "ordinary replacement"
    payload.pop("prompt_profile")
    payload.pop("engineer_prompt_template")
    with pytest.raises(ValueError):
        _validate_engineer_prompt_payload(
            payload, SimpleNamespace(model="gpt-6.3-astra"), required=True,
        )


def test_child_keeps_ordinary_subagent_payload_unchanged():
    assert _validate_engineer_prompt_payload(
        {"task": "ordinary child", "model": "gpt-6.3-astra"},
        SimpleNamespace(model="gpt-6.3-astra"),
    ) is None


def test_subagent_tool_submits_without_blocking_and_receipt_comes_from_future(tmp_path):
    gate = threading.Event()
    session = _Session()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge._build_child = lambda _budget, child_id, request: ChildRuntime(
        _GatedChild(gate, request.task), f"child-session-{child_id}")
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    executor = WebToolExecutor(tmp_path)
    executor.subagent_bridge = bridge
    try:
        started = time.monotonic()
        result = executor.execute(ToolCall(
            "c1", "subagent", {"task": "查一下端口", "label": "scout"}))
        elapsed = time.monotonic() - started

        assert result.status == "completed", result.error
        payload = json.loads(result.output)
        assert payload["status"] == "running"
        assert payload["child_id"].startswith("scout-")
        # 子代理仍被 gate 挡住；提交调用必须在 3 秒内返回而不是等它跑完。
        assert elapsed < 3.0
        assert not gate.is_set()

        running = executor.execute(ToolCall(
            "c2", "subagent_result", {"child_id": payload["child_id"]}))
        assert json.loads(running.output)["status"] == "running"

        gate.set()
        receipt_text = _poll_receipt(executor, payload["child_id"])
        assert f"subagent {payload['child_id']}: completed" in receipt_text
        assert "已处理：查一下端口" in receipt_text
    finally:
        gate.set()
        bridge.finish_run()


def test_control_plane_engineer_dispatch_derives_bound_metadata_and_target_model():
    session = _Session()
    bundle = _engineer_bundle()
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
    captured = {}
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(_budget, child_id, request):
        captured["request"] = request
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    try:
        future = bridge.start_engineer(
            bundle.engineer_envelope,
            max_model_tokens=321,
        )
        assert future.result(timeout=2).status == RunStatus.COMPLETED.value
        request = captured["request"]
        assert request.role == "engineer"
        assert request.metadata == {
            "goal_id": "goal-dispatch", "generation": 1,
            "envelope_hash": bundle.envelope_hash,
            "tool_allowlist": ["read_file"],
            "path_allowlist": ["workspace/a.txt"],
            "report_schema": "oi.engineer.report.v1",
            "prompt_profile": bundle.engineer_envelope.prompt_profile.to_dict(),
        }
        assert request.max_model_tokens == 321
        assert _trusted_engineer_target_model(session, request) == "gpt-6.3-astra"
    finally:
        bridge.finish_run()


def _receipt_for_verifier(child_id: str) -> SubagentReceipt:
    return SubagentReceipt(
        child_id=child_id, session_id="child-session", run_id="child-run",
        status="completed", summary="", turns=1, usage={}, payload={},
        record=ChildRecord(child_id, "completed", status="completed"),
    )


def test_engineer_batch_verifier_adds_only_bound_evidence():
    session = _Session()
    bundle = _engineer_bundle("-verifier")
    envelope = replace(
        bundle.engineer_envelope,
        acceptance_rubric=(BinaryRubric(
            "write", "the verifier confirmed the side effect",
            ("verifier:result.txt",),
        ),),
        required_evidence=("verifier:result.txt",),
        envelope_hash="",
    )
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge._engineer_envelopes["child-verifier"] = envelope
    session.engineer_batch_verifier = (
        lambda _envelope, _child_id, _workspace: ("verifier:result.txt",))

    bridge._record_receipt(_receipt_for_verifier("child-verifier"))

    grade = bridge.records["child-verifier"]["grade"]
    assert grade["status"] == "accepted"
    assert grade["evidence_refs"] == ["verifier:result.txt"]


def test_engineer_batch_verifier_rejects_unbound_evidence():
    session = _Session()
    bundle = _engineer_bundle("-verifier-reject")
    envelope = replace(
        bundle.engineer_envelope,
        acceptance_rubric=(BinaryRubric(
            "write", "the verifier confirmed the side effect",
            ("verifier:result.txt",),
        ),),
        required_evidence=("verifier:result.txt",),
        envelope_hash="",
    )
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge._engineer_envelopes["child-unbound"] = envelope
    session.engineer_batch_verifier = (
        lambda _envelope, _child_id, _workspace: ("verifier:other.txt",))

    bridge._record_receipt(_receipt_for_verifier("child-unbound"))

    assert "grade" not in bridge.records["child-unbound"]


def test_engineer_receipt_recovers_tool_evidence_from_durable_ledger(tmp_path):
    session = _Session()
    session.workspace = str(tmp_path)
    session.store = SimpleNamespace(list_tool_invocations=lambda run_id: ([{
        "call_id": "durable-call", "ordinal": 0, "name": "read_file",
        "arguments": {"path": "workspace/a.txt"}, "state": "completed",
        "result": {"output": "durable content", "status": "completed",
                   "error": "", "side_effect_unknown": False,
                   "artifact_uri": "", "exit_code": None},
    }] if run_id == "durable-run" else []))
    bundle = _engineer_bundle()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge._engineer_envelopes["child-durable"] = bundle.engineer_envelope

    receipt = replace(_receipt_for_verifier("child-durable"), run_id="durable-run")
    bridge._record_receipt(receipt)

    grade = bridge.records["child-durable"]["grade"]
    assert grade["status"] == "accepted"
    assert "tool_success" in grade["evidence_refs"]


def test_control_plane_rejects_bound_engineer_without_prompt_profile_before_child_start():
    base = _engineer_bundle()
    envelope = replace(base.engineer_envelope, envelope_hash="",
                       prompt_profile=None)
    bundle = GoalContractBundle(base.intent_slice, envelope, base.context_handoff)
    session = _Session()
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    child_builds = []

    def build_child(*args):
        child_builds.append(args)
        raise AssertionError("child construction must not run")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    try:
        with pytest.raises(ValueError, match="prompt_profile"):
            bridge.start_engineer(envelope)
        assert child_builds == []
        assert bridge.snapshot() == []
    finally:
        bridge.finish_run()


def test_control_plane_rejects_engineer_profile_without_goal_engineer_before_child_start():
    base = _engineer_bundle()
    invalid_profile = PromptProfile(
        prompt_id="engineer.authorization_first",
        prompt_version="1",
        model_id="gpt-6.3-astra",
        task_types=("advisor",),
        template_sha256="c" * 64,
    )
    with pytest.raises(EngineerEnvelopeError, match="goal_engineer"):
        replace(base.engineer_envelope, envelope_hash="",
                prompt_profile=invalid_profile)


def test_engineer_prompt_profile_model_mismatch_fails_closed():
    base = _engineer_bundle()
    wrong_profile = PromptProfile(
        prompt_id="engineer.authorization_first", prompt_version="1",
        model_id="gpt-6.3-fable", task_types=("goal_engineer",),
        template_sha256="c" * 64,
    )
    envelope = replace(base.engineer_envelope, envelope_hash="",
                       prompt_profile=wrong_profile)
    bundle = GoalContractBundle(base.intent_slice, envelope, base.context_handoff)
    session = _Session()
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
    request = engineer_subagent_request(envelope)
    with pytest.raises(ValueError, match="does not match handoff"):
        _trusted_engineer_target_model(session, request)
    missing_profile = dict(request.metadata)
    missing_profile.pop("prompt_profile")
    with pytest.raises(ValueError, match="does not match envelope"):
        _trusted_engineer_target_model(
            session, replace(request, metadata=missing_profile))

    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    child_builds = []

    def build_child(*args):
        child_builds.append(args)
        raise AssertionError("child construction must not run")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    try:
        with pytest.raises(ValueError, match="does not match handoff"):
            bridge.start_engineer(envelope)
        assert child_builds == []
        assert bridge.snapshot() == []
    finally:
        bridge.finish_run()


def test_control_plane_engineer_dispatch_rejects_unbound_or_unbudgeted_request():
    bundle = _engineer_bundle()
    session = _Session()
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = None
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    try:
        try:
            bridge.start_engineer(bundle.engineer_envelope)
        except ValueError as exc:
            assert "not bound" in str(exc)
        else:
            raise AssertionError("unbound engineer envelope was accepted")

        session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
        try:
            bridge.start_engineer(bundle.engineer_envelope)
        except RuntimeError as exc:
            assert "active parent budget" in str(exc)
        else:
            raise AssertionError("unbudgeted engineer dispatch was accepted")
    finally:
        bridge.finish_run()


def test_control_plane_dispatches_approved_engineers_in_input_order():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(_budget, child_id, request):
        captured.append(request)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    try:
        futures = bridge.start_engineers(
            (second.engineer_envelope, first.engineer_envelope),
            max_model_tokens=321,
        )
        assert len(futures) == 2
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert [request.metadata["envelope_hash"] for request in captured] == [
            second.envelope_hash, first.envelope_hash,
        ]
    finally:
        bridge.finish_run()


def test_control_plane_batch_splits_finite_parent_tokens_evenly():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_budgets = []
    captured_requests = []
    parent_reservations = []
    parent = RequestAttemptBudget(
        10, 100,
        on_reserve=lambda _attempts, _used, reserved: parent_reservations.append(
            reserved))
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_tokens)
        captured_requests.append(request.max_model_tokens)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(parent, "parent-run")
    try:
        futures = bridge.start_engineers((
            first.engineer_envelope, second.engineer_envelope))
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [50, 50]
        assert captured_requests == [50, 50]
        assert sum(captured_budgets) == 100
        assert parent_reservations
        assert max(parent_reservations) <= 100
    finally:
        bridge.finish_run()


def test_control_plane_applies_per_engineer_token_budgets():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_budgets = []
    captured_requests = []
    parent = RequestAttemptBudget(None, 1000)
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_tokens)
        captured_requests.append(request.max_model_tokens)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(parent, "parent-run")
    try:
        limits = {
            first.engineer_envelope.task_id: {"max_model_tokens": 111},
            second.engineer_envelope.task_id: {"max_model_tokens": 222},
        }
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            per_engineer_limits=limits,
        )
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [111, 222]
        assert captured_requests == [111, 222]
    finally:
        bridge.finish_run()


def test_control_plane_per_engineer_null_token_budget_splits_finite_parent():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_budgets = []
    captured_requests = []
    gate = threading.Event()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            if not gate.wait(timeout=5):
                raise RuntimeError("test gate was never opened")
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_tokens)
        captured_requests.append(request.max_model_tokens)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, 100), "parent-run")
    try:
        limits = {
            first.engineer_envelope.task_id: {"max_turns": 2},
            second.engineer_envelope.task_id: {"max_turns": 2},
        }
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            per_engineer_limits=limits,
        )
        gate.set()
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [50, 50]
        assert captured_requests == [50, 50]
    finally:
        gate.set()
        bridge.finish_run()


def test_control_plane_per_engineer_null_attempt_budget_splits_finite_parent():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_budgets = []
    captured_requests = []
    gate = threading.Event()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            if not gate.wait(timeout=5):
                raise RuntimeError("test gate was never opened")
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_attempts)
        captured_requests.append(request.max_request_attempts)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(2, None), "parent-run")
    try:
        limits = {
            first.engineer_envelope.task_id: {"max_model_tokens": 50},
            second.engineer_envelope.task_id: {"max_model_tokens": 50},
        }
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            per_engineer_limits=limits,
        )
        gate.set()
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [1, 1]
        assert captured_requests == [1, 1]
    finally:
        gate.set()
        bridge.finish_run()


def test_control_plane_per_engineer_null_token_budget_uses_explicit_remainder():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_budgets = []
    gate = threading.Event()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            if not gate.wait(timeout=5):
                raise RuntimeError("test gate was never opened")
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_tokens)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, 100), "parent-run")
    try:
        limits = {
            first.engineer_envelope.task_id: {"max_model_tokens": None},
            second.engineer_envelope.task_id: {"max_model_tokens": 30},
        }
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            per_engineer_limits=limits,
        )
        gate.set()
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [70, 30]
    finally:
        gate.set()
        bridge.finish_run()


def test_control_plane_per_engineer_explicit_overage_rejects_before_start():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    started = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge._build_child = lambda *_args: started.append(True)
    bridge.bind(RequestAttemptBudget(None, 100), "parent-run")
    try:
        limits = {
            first.engineer_envelope.task_id: {"max_model_tokens": None},
            second.engineer_envelope.task_id: {"max_model_tokens": 120},
        }
        with pytest.raises(ValueError, match="exceed parent budget"):
            bridge.start_engineers(
                (first.engineer_envelope, second.engineer_envelope),
                per_engineer_limits=limits,
            )
        assert started == []
    finally:
        bridge.finish_run()


def test_control_plane_per_engineer_explicit_attempt_overage_rejects_before_start():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    gate = threading.Event()
    started = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _BlockedChild:
        def run(self):
            if not gate.wait(timeout=5):
                raise RuntimeError("test gate was never opened")
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, _request):
        started.append(budget.max_attempts)
        return ChildRuntime(_BlockedChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(2, None), "parent-run")
    try:
        limits = {
            first.engineer_envelope.task_id: {
                "max_request_attempts": 2,
                "max_model_tokens": 5,
            },
            second.engineer_envelope.task_id: {
                "max_request_attempts": 2,
                "max_model_tokens": 5,
            },
        }
        with pytest.raises(ValueError, match="attempt budgets exceed parent budget"):
            bridge.start_engineers(
                (first.engineer_envelope, second.engineer_envelope),
                per_engineer_limits=limits,
            )
        assert started == []
    finally:
        gate.set()
        bridge.finish_run()


def test_control_plane_batch_splits_finite_parent_attempts_evenly():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_budgets = []
    captured_requests = []
    parent = RequestAttemptBudget(2, None)
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_attempts)
        captured_requests.append(request.max_request_attempts)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(parent, "parent-run")
    try:
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            max_request_attempts=2,
        )
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [1, 1]
        assert captured_requests == [1, 1]
    finally:
        bridge.finish_run()


def test_control_plane_batch_splits_attempt_remainder_by_input_order():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_requests = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(_budget, child_id, request):
        captured_requests.append(request.max_request_attempts)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(3, None), "parent-run")
    try:
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            max_request_attempts=3,
        )
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_requests == [2, 1]
    finally:
        bridge.finish_run()


def test_control_plane_batch_caps_requested_attempts_to_parent_remaining():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_requests = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(_budget, child_id, request):
        captured_requests.append(request.max_request_attempts)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(2, None), "parent-run")
    try:
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            max_request_attempts=8,
        )
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_requests == [1, 1]
    finally:
        bridge.finish_run()


def test_control_plane_batch_preserves_per_child_attempt_ceiling():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_requests = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(_budget, child_id, request):
        captured_requests.append(request.max_request_attempts)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(8, None), "parent-run")
    try:
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope),
            max_request_attempts=2,
        )
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_requests == [2, 2]
    finally:
        bridge.finish_run()


def test_control_plane_batch_splits_finite_parent_attempts_without_explicit_ceiling():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second))
    captured_requests = []
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(_budget, child_id, request):
        captured_requests.append(request.max_request_attempts)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(2, None), "parent-run")
    try:
        futures = bridge.start_engineers(
            (first.engineer_envelope, second.engineer_envelope))
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
        ]
        assert captured_requests == [1, 1]
    finally:
        bridge.finish_run()


def test_control_plane_batch_splits_remainder_by_input_order():
    session = _Session()
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    third = _engineer_bundle("-3")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((first, second, third))
    captured_budgets = []
    captured_requests = []
    parent_reservations = []
    parent = RequestAttemptBudget(
        10, 100,
        on_reserve=lambda _attempts, _used, reserved: parent_reservations.append(
            reserved))
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    class _DoneChild:
        def run(self):
            return RunResult(
                RunStatus.COMPLETED, [{"role": "assistant", "content": "ok"}],
                1, (), (), run_id="engineer-run",
            )

    def build_child(budget, child_id, request):
        captured_budgets.append(budget.max_tokens)
        captured_requests.append(request.max_model_tokens)
        return ChildRuntime(_DoneChild(), f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(parent, "parent-run")
    try:
        futures = bridge.start_engineers((
            first.engineer_envelope, second.engineer_envelope,
            third.engineer_envelope))
        assert [future.result(timeout=2).status for future in futures] == [
            RunStatus.COMPLETED.value, RunStatus.COMPLETED.value,
            RunStatus.COMPLETED.value,
        ]
        assert captured_budgets == [34, 33, 33]
        assert captured_requests == [34, 33, 33]
        assert sum(captured_budgets) == 100
        assert parent_reservations
        assert max(parent_reservations) <= 100
    finally:
        bridge.finish_run()


def test_control_plane_batch_dispatch_rolls_back_only_started_batch_children():
    session = _Session()
    outside = _engineer_bundle("-outside")
    first = _engineer_bundle()
    second = _engineer_bundle("-2")
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet(
        (outside, first, second))
    started_events = {}
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())

    def build_child(_budget, child_id, request):
        started = threading.Event()
        started_events[child_id] = started
        return ChildRuntime(
            _CancellableChild(request.cancel_event, started, request.task),
            f"child-session-{child_id}")

    bridge._build_child = build_child
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    outside_future = bridge.start_engineer(outside.engineer_envelope)
    assert started_events[outside_future.child_id].wait(timeout=2)

    original_start_engineer = bridge.start_engineer
    first_futures = []

    def start_engineer_with_failure(envelope, **kwargs):
        if envelope is second.engineer_envelope:
            raise RuntimeError("injected engineer start failure")
        future = original_start_engineer(envelope, **kwargs)
        first_futures.append(future)
        return future

    bridge.start_engineer = start_engineer_with_failure  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="^injected engineer start failure$"):
            bridge.start_engineers((first.engineer_envelope,
                                    second.engineer_envelope))
        first_future = first_futures[0]
        assert first_future.cancelled
        assert first_future.done()
        first_status, _receipt, _error = bridge.result(first_future.child_id)
        assert first_status != "running"
        first_snapshot = next(record for record in bridge.snapshot()
                              if record["child_id"] == first_future.child_id)
        assert first_snapshot["status"] != "running"
        assert bridge.result(outside_future.child_id)[0] == "running"
        assert not outside_future.cancelled
    finally:
        bridge.finish_run()


def test_control_plane_batch_dispatch_validates_before_starting_children():
    session = _Session()
    bundle = _engineer_bundle()
    session.goal_contract_bundle = None
    session.goal_contract_bundle_set = GoalContractBundleSet((bundle,))
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    started = []
    bridge.start_engineer = lambda envelope, **kwargs: started.append(envelope)  # type: ignore[method-assign]
    bridge.bind(RequestAttemptBudget(None, None), "parent-run")
    try:
        with pytest.raises(ValueError, match="must not be empty"):
            bridge.start_engineers(())
        with pytest.raises(ValueError, match="must not repeat"):
            bridge.start_engineers((bundle.engineer_envelope,
                                    bundle.engineer_envelope))
        with pytest.raises(ValueError, match="not bound"):
            bridge.start_engineers((bundle.engineer_envelope,
                                    _engineer_bundle("-2").engineer_envelope))
        assert started == []
    finally:
        bridge.finish_run()


def test_subagent_tool_keeps_sync_dispatch_for_legacy_bridges(tmp_path):
    class _SyncOnlyBridge:
        def __init__(self) -> None:
            self.requests = []

        def dispatch(self, request):
            self.requests.append(request)
            return SimpleNamespace(
                child_id="legacy-1", status="completed", summary="旧桥回执",
                turns=2, usage={"attempts": 1, "tokens": 10, "tool_uses": 1})

    bridge = _SyncOnlyBridge()
    executor = WebToolExecutor(tmp_path)
    executor.subagent_bridge = bridge

    result = executor.execute(ToolCall(
        "c1", "subagent", {"task": "旧语义任务", "label": "old"}))

    assert result.status == "completed"
    assert bridge.requests[0].task == "旧语义任务"
    assert bridge.requests[0].label == "old"
    assert result.output.startswith("subagent legacy-1: completed")
    assert "旧桥回执" in result.output
    assert "turns=2" in result.output


def test_subagent_tool_without_bridge_is_rejected(tmp_path):
    executor = WebToolExecutor(tmp_path)

    result = executor.execute(ToolCall("c1", "subagent", {"task": "x"}))

    assert result.status == "rejected"
    assert "not available" in result.error


def test_engineer_failure_event_projects_transport_kind_without_raw_exception():
    session = _Session()
    session.hub = _RecordingHub()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge.records["engineer-transport"] = {
        "child_id": "engineer-transport", "role": "engineer",
    }

    bridge._record_failure(
        "engineer-transport",
        ModelRequestError(
            "transport secret must not escape", kind=ModelErrorKind.CONNECTION,
        ),
    )

    event = session.hub.events[-1]
    assert event["kind"] == "subagent_receipt"
    assert event["classification"] == "TRANSPORT_ERROR"
    assert event["error_code"] == ModelErrorKind.CONNECTION.value
    assert event["error"] == "engineer_child_failed"
    assert "transport secret" not in json.dumps(event)
    record = bridge.snapshot()[0]
    assert record["classification"] == "TRANSPORT_ERROR"
    assert record["error_code"] == ModelErrorKind.CONNECTION.value
    assert "transport secret" not in json.dumps(record)


def test_engineer_diagnostic_events_keep_safe_fields_and_drop_content():
    session = _Session()
    session.hub = _RecordingHub()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    child_id = "engineer-truncation"
    bridge.records[child_id] = {
        "child_id": child_id, "role": "engineer",
        "engineer_envelope": True,
    }
    payloads = (
        ("model_completed", {
            "turn": 2, "finish_reason": "length", "incomplete": True,
            "input_tokens": 931, "output_tokens": 2315,
            "request_attempts": 1, "duration_seconds": 47.647,
            "metrics": {
                "requested_output_tokens": 2315,
                "effective_output_tokens": 2315,
                "output_limit_clamped": False,
                "model": "gpt-6.3-astra",
                "secret_metric": "METRIC_SECRET",
            },
            "tool_names": ["SECRET_TOOL"],
            "text": "MODEL_SECRET", "reasoning": "REASONING_SECRET",
        }),
        ("output_truncated", {
            "stage": "continuation", "finish_reason": "length",
            "continuation": 1, "text": "PARTIAL_SECRET",
            "error": "ERROR_SECRET",
        }),
        ("run_summary", {
            "status": "incomplete", "error_kind": "output_truncated",
            "turns": 2, "request_attempts": 2, "input_tokens": 1766,
            "output_tokens": 2479, "usage_complete": True,
            "duration_seconds": 53.148, "model_seconds": 53.119,
            "tool_seconds": 0.013, "model_calls": 2, "tool_calls": 1,
            "stop_reason": "STOP_REASON_SECRET", "secret": "RUN_SECRET",
        }),
        ("runtime_error", {
            "category": "model", "error_kind": "output_truncated",
            "retryable": False, "error": "ERROR_SECRET",
        }),
    )
    for sequence, (kind, payload) in enumerate(payloads, start=1):
        bridge._relay_child_event(child_id, RuntimeEvent(
            event_id=f"diagnostic-{sequence}", session_id="child",
            run_id="child-run", turn_id="turn-2", sequence=sequence,
            kind=kind, payload=payload,
        ))

    events = {
        item["event_kind"]: item["payload"]
        for item in session.hub.events
        if item["kind"] == "subagent_event"
    }
    completed = events["model_completed"]
    assert completed["finish_reason"] == "length"
    assert completed["incomplete"] is True
    assert completed["output_tokens"] == 2315
    assert completed["metrics"] == {
        "requested_output_tokens": 2315,
        "effective_output_tokens": 2315,
        "output_limit_clamped": False,
    }
    assert events["output_truncated"] == {
        "stage": "continuation", "finish_reason": "length",
        "continuation": 1, "redacted": True,
    }
    summary = events["run_summary"]
    assert summary["error_kind"] == "output_truncated"
    assert summary["usage_complete"] is True
    assert "stop_reason" not in summary
    assert events["runtime_error"] == {
        "category": "model", "error_kind": "output_truncated",
        "retryable": False, "redacted": True,
    }
    serialized = json.dumps(session.hub.events, ensure_ascii=False)
    for secret in (
            "MODEL_SECRET", "REASONING_SECRET", "PARTIAL_SECRET",
            "ERROR_SECRET", "STOP_REASON_SECRET", "RUN_SECRET",
            "METRIC_SECRET", "SECRET_TOOL"):
        assert secret not in serialized


def test_engineer_failure_event_projects_unknown_exception_safely():
    session = _Session()
    session.hub = _RecordingHub()
    bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
    bridge.records["engineer-unknown"] = {
        "child_id": "engineer-unknown", "role": "engineer",
    }

    bridge._record_failure(
        "engineer-unknown", RuntimeError("raw unknown exception secret"),
    )

    event = session.hub.events[-1]
    assert event["classification"] == ModelErrorKind.UNKNOWN.value
    assert event["error_code"] == ModelErrorKind.UNKNOWN.value
    assert event["redacted"] is True
    assert "raw unknown exception secret" not in json.dumps(event)
    record = bridge.snapshot()[0]
    assert record["classification"] == ModelErrorKind.UNKNOWN.value
    assert record["error_code"] == ModelErrorKind.UNKNOWN.value
    assert "raw unknown exception secret" not in json.dumps(record)


def test_engineer_blocked_receipt_preserves_safe_classification():
    for kind, expected_classification in (
            (ModelResponseErrorKind.MODEL_REFUSAL, "MODEL_REFUSAL"),
            (ModelResponseErrorKind.PROVIDER_CONTENT_FILTER,
             "PROVIDER_CONTENT_FILTER")):
        session = _Session()
        session.hub = _RecordingHub()
        bridge = WebSubagentBridge(session, tool_specs={}, executor=object())
        child_id = f"engineer-{expected_classification.lower()}"
        bridge.records[child_id] = {
            "child_id": child_id,
            "role": "engineer",
            "engineer_envelope": True,
        }
        receipt = SubagentReceipt(
            child_id=child_id,
            session_id="child-session",
            run_id="blocked-run",
            status="blocked",
            summary="raw refusal text must stay private",
            turns=1,
            usage={},
            payload={"status": "blocked"},
            record=ChildRecord(child_id, "blocked", status="blocked"),
            error_kind=kind.value,
        )

        bridge._record_receipt(receipt)

        record = next(item for item in bridge.snapshot()
                      if item["child_id"] == child_id)
        assert record["status"] == "blocked"
        assert record["classification"] == expected_classification
        assert record["error_code"] == ModelErrorKind.UNKNOWN.value
        assert record["summary"] == ""
        event = next(item for item in reversed(session.hub.events)
                     if item["kind"] == "subagent_receipt")
        assert event["classification"] == expected_classification
        assert event["error_code"] == ModelErrorKind.UNKNOWN.value
        assert event["redacted"] is True
        assert "raw refusal text" not in json.dumps(
            {"record": record, "event": event}, ensure_ascii=False)
