"""C-group integration atoms: control decisions executed by the loop.

These tests drive a real AgentRuntime with fakes only: no network, no disk,
no real clock. They lock the observable contract after control was wired in:
event kinds, payload keys, and verbatim messages must match the pre-change
behavior; conflict resolution must come from ``decide_next`` rather than an
inline branch.
"""
from __future__ import annotations

from unittest import mock

from fake_kit import FakeModel, FakeTool, MemoryJournal, assistant, tool_call

from oi_core.contracts import (
    ModelResponse,
    ProtocolError,
    RunStatus,
    ToolCall,
)
from oi_core.engine.control import ControlEvent
from oi_core.engine.loop import _micro_idle_expired
from oi_core.engine.runtime import AgentRuntime
from oi_core.errors import ModelErrorKind, ModelRequestError
from oi_core.model_capabilities import CapabilitySource, ModelCapabilities
from oi_core.policy._core import (
    PolicyAction,
    PolicyDecision,
    PolicyRequest,
    arguments_digest,
)
from oi_core.tools._core import ToolEffect, ToolSpec


class _Policy:
    """Fixed-action policy that shapes a valid PolicyDecision for the call."""

    version = "v1"

    def __init__(self, action: PolicyAction) -> None:
        self.action = action

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        call = request.call
        return PolicyDecision(
            self.action, "v1", "test-rule",
            arguments_sha256=arguments_digest(call),
            workspace=request.workspace, call_id=call.id, tool_name=call.name,
        )


_PROBE = ToolSpec("probe", (), ("q",), effect=ToolEffect.WRITE)


def _build(model, *, tools=None, journal=None, policy=None, specs=None, **kwargs):
    """Assemble a runtime bound to one user turn; defaults mirror FakeTool."""
    return AgentRuntime(
        model=model,
        tools=tools or FakeTool(),
        messages=[{"role": "user", "content": "hi"}],
        journal=journal,
        policy=policy or _Policy(PolicyAction.ALLOW),
        tool_specs=specs or {"probe": _PROBE},
        max_turns=kwargs.pop("max_turns", 1),
        **kwargs,
    )


def _events(journal: MemoryJournal) -> list[tuple[str, dict]]:
    return [(event.kind, dict(event.payload)) for event in journal.events]


def _tool_response(call_id: str = "c1", name: str = "probe") -> ModelResponse:
    return ModelResponse(
        text="go",
        tool_calls=(ToolCall(id=call_id, name=name, arguments={"q": "x"}),),
        history_items=({"role": "assistant", "content": "go"},),
    )


# ── 终止分支对照：事件 kind、payload 键与文案逐字兼容 ──────────────────────


def test_protocol_error_keeps_event_and_message():
    """协议错误：终态 PROTOCOL_ERROR，runtime_error(protocol)，文案为异常串。"""
    journal = MemoryJournal()
    model = FakeModel([ProtocolError("bad proto")])

    result = _build(model, journal=journal).run()

    assert result.status is RunStatus.PROTOCOL_ERROR
    proto = [payload for kind, payload in _events(journal) if kind == "runtime_error"]
    assert proto and proto[0]["category"] == "protocol"
    assert proto[0]["error"] == "bad proto"


def test_other_model_error_keeps_event():
    """其它模型错误：终态 MODEL_ERROR，runtime_error(model)，错误串保留。"""
    journal = MemoryJournal()
    model = FakeModel([ModelRequestError("boom", kind=ModelErrorKind.SERVER)])

    result = _build(model, journal=journal).run()

    assert result.status is RunStatus.MODEL_ERROR
    model_events = [payload for kind, payload in _events(journal) if kind == "runtime_error"]
    assert model_events and model_events[0]["category"] == "model"
    assert "boom" in model_events[0]["error"]


def test_turn_limit_emits_verbatim_message():
    """轮次上限：MAX_TURNS + turn_limit 事件，文案逐字保留。"""
    journal = MemoryJournal()
    model = FakeModel([_tool_response()])

    result = _build(model, journal=journal, max_turns=1).run()

    assert result.status is RunStatus.MAX_TURNS
    limit = [payload for kind, payload in _events(journal) if kind == "turn_limit"]
    assert limit and limit[0]["limit"] == 1
    assert result.error == "model turn limit reached after tools completed"


def test_approval_required_waits_with_calls():
    """待审批：WAITING_APPROVAL，run_waiting_approval 事件带 calls，文案逐字。"""
    journal = MemoryJournal()
    model = FakeModel([_tool_response()])

    result = _build(model, journal=journal, policy=_Policy(PolicyAction.REQUIRE_APPROVAL)).run()

    assert result.status is RunStatus.WAITING_APPROVAL
    waiting = [payload for kind, payload in _events(journal) if kind == "run_waiting_approval"]
    assert waiting and waiting[0]["calls"] == ["c1"]
    assert result.error == "one or more tool calls require explicit authorization"


def test_unknown_side_effect_reconciles():
    """未知副作用：NEEDS_RECONCILIATION，needs_reconciliation 事件带 calls。"""
    journal = MemoryJournal()
    tools = FakeTool({"probe": RuntimeError("write failed")})
    model = FakeModel([_tool_response()])

    result = _build(model, tools=tools, journal=journal).run()

    assert result.status is RunStatus.NEEDS_RECONCILIATION
    recon = [payload for kind, payload in _events(journal) if kind == "needs_reconciliation"]
    assert recon and recon[0]["calls"] == ["c1"]
    assert result.error == "one or more tool side effects have an unknown outcome"


# ── 冲突胜出：审批写入失败压过待审批，决策来自 decide_next ─────────────────


def test_persist_failed_outranks_approval_required():
    """同一批既待审批又写入失败：control 判 PERSISTENCE_ERROR（旧内联会先 WAITING_APPROVAL）。"""
    runtime = _build(FakeModel([assistant("done")]))
    decision = runtime._decide(
        ControlEvent.TOOLS_COMPLETED,
        approval_required=True, approval_persist_failed=True)

    assert decision.status is RunStatus.PERSISTENCE_ERROR
    assert decision.action.value == "stop"


# ── fallback 切换：达阈值切到备用模型并发 model_fallback 事件 ─────────────


def test_connection_failure_switches_fallback_at_threshold():
    """连接失败达阈值切 fallback；model_fallback 事件带 threshold 与 error_kind。"""
    journal = MemoryJournal()
    primary = FakeModel([
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT),
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT),
    ])
    backup = FakeModel([assistant("recovered")])

    result = _build(primary, journal=journal, fallback_model=backup,
                    fallback_threshold=2, max_turns=5).run()

    fallback_events = [payload for kind, payload in _events(journal) if kind == "model_fallback"]
    assert fallback_events and fallback_events[0]["threshold"] == 2
    assert fallback_events[0]["reason"] == "connection_failures"
    assert backup.complete_calls + backup.context_calls >= 1
    assert result.status is RunStatus.COMPLETED


def test_connection_failure_stops_without_fallback_after_retry_budget():
    """无 fallback：瞬态连接错误用满重试预算后终止，不再首错即停。"""
    journal = MemoryJournal()
    primary = FakeModel([
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT)
        for _ in range(9)
    ])

    with mock.patch("oi_core.engine.loop.time.sleep"):
        result = _build(primary, journal=journal, max_turns=20).run()

    assert result.status is RunStatus.MODEL_ERROR
    model_events = [payload for kind, payload in _events(journal) if kind == "runtime_error"]
    assert model_events and model_events[0]["category"] == "model"
    assert "timeout" in model_events[0]["error"]
    assert primary.complete_calls + primary.context_calls == 9


def test_connection_failure_without_fallback_recovers_after_retry():
    """无 fallback：瞬态连接错误重试后成功，不把任务直接判死。"""
    journal = MemoryJournal()
    primary = FakeModel([
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT),
        assistant("recovered"),
    ])

    with mock.patch("oi_core.engine.loop.time.sleep"):
        result = _build(primary, journal=journal, max_turns=5).run()

    assert result.status is RunStatus.COMPLETED
    assert primary.complete_calls + primary.context_calls == 2


def test_connection_fallback_stops_after_switching_once():
    """有 fallback：第 3 次失败切备用模型；备用模型再失败即停，不重复切同一对象。"""
    journal = MemoryJournal()
    primary = FakeModel([
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT),
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT),
        ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT),
    ])
    backup = FakeModel([ModelRequestError("timeout", kind=ModelErrorKind.TIMEOUT)])

    result = _build(primary, journal=journal, fallback_model=backup,
                    fallback_threshold=3, max_turns=5).run()

    fallback_events = [payload for kind, payload in _events(journal) if kind == "model_fallback"]
    assert len(fallback_events) == 1
    assert primary.complete_calls + primary.context_calls == 3
    assert backup.complete_calls + backup.context_calls == 1
    assert result.status is RunStatus.MODEL_ERROR


# ── 能力接线：注入的 ModelCapabilities 进入请求上下文 ───────────────────────


def test_capabilities_flow_into_request_context():
    """注入能力快照后，ModelRequestContext.capabilities 携带同一快照；缺省为 None。"""
    capabilities = ModelCapabilities(
        context_window_tokens=128000, supports_tools=True,
        source=CapabilitySource.DECLARED)
    model = FakeModel([assistant("done")])

    runtime = _build(model, model_capabilities=capabilities, context_window_tokens=128000)
    result = runtime.run()

    assert result.status is RunStatus.COMPLETED
    context = model.requests[0]["context"]
    assert context.capabilities is capabilities

    plain = FakeModel([assistant("done")])
    _build(plain, context_window_tokens=128000).run()
    assert plain.requests[0]["context"].capabilities is None


# ── 常量参数化：注入非默认值生效，缺省保持旧行为 ──────────────────────────


def _truncated(text="partial"):
    """A model response cut off by the output limit (finish_reason=length)."""
    return ModelResponse(text=text, finish_reason="length",
                         history_items=({"role": "assistant", "content": text},))


class _PlainScriptModel:
    """Scripted model without a context-aware adapter; skips output-limit escalation."""

    def __init__(self, script):
        self.script = list(script)
        self.complete_calls = 0

    def complete(self, messages):
        self.complete_calls += 1
        return self.script.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


def test_continuation_zero_does_not_resend_after_truncation():
    """max_output_continuations=0：首轮截断后真的不再续写（只调一次模型）。"""
    journal = MemoryJournal()
    model = _PlainScriptModel([_truncated()])
    runtime = _build(model, journal=journal, max_turns=2, max_output_continuations=0)
    runtime.run()
    assert model.complete_calls == 1
    continuations = [e for e in journal.events
                     if e.kind == "output_truncated" and e.payload.get("stage") == "continuation"]
    assert continuations == []


def test_continuation_one_resends_only_once():
    """max_output_continuations=1：截断后续写一次，第二次截断不再续。"""
    journal = MemoryJournal()
    model = _PlainScriptModel([_truncated("first"), _truncated("second")])
    runtime = _build(model, journal=journal, max_turns=2, max_output_continuations=1)
    runtime.run()
    assert model.complete_calls == 2
    continuations = [e for e in journal.events
                     if e.kind == "output_truncated" and e.payload.get("stage") == "continuation"]
    assert len(continuations) == 1
    assert continuations[0].payload["continuation"] == 1


def test_micro_compact_fires_with_injected_small_char_threshold():
    """注入极小字符阈值与保留数时，micro compact 真的触发并清空旧工具结果。"""
    messages = [{"role": "system", "content": "s"},
                {"role": "user", "content": "task"}]
    for index in range(4):
        messages.append({"role": "assistant",
                         "content": f'{{"tool":"bash","command":"c{index}"}}'})
        messages.append({"role": "tool", "tool_call_id": f"c{index}",
                         "content": f"result-{index}-" + ("x" * 1400)})
    journal = MemoryJournal()
    runtime = AgentRuntime(
        model=FakeModel([assistant("done")]), tools=FakeTool(), messages=messages,
        journal=journal, policy=_Policy(PolicyAction.ALLOW),
        tool_specs={"probe": _PROBE}, max_turns=1,
        micro_compact_min_chars=1, micro_compact_keep_recent=2)
    runtime.run()
    compacted = [e for e in journal.events if e.kind == "context_compacted"]
    assert compacted and compacted[0].payload["trigger"] == "micro"
    assert compacted[0].payload["micro_compacted"] is True


def test_micro_idle_uses_injected_idle_secs():
    """空闲判定读注入的 idle 秒；首轮无时间戳不触发。"""
    runtime = _build(FakeModel([assistant("done")]), micro_compact_idle_secs=1)
    assert _micro_idle_expired(runtime) is False
