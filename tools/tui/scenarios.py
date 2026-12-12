"""离线 TUI 场景：只使用脚本模型、假工具和本地 SQLite 账本。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from oi_core import (
    AgentRuntime,
    CapabilityPolicy,
    ModelRequestContext,
    ModelResponse,
    RunStatus,
    RuntimeHooks,
    SQLiteRuntimeStore,
    ToolCall,
    ToolEffect,
    ToolResult,
    ToolSpec,
)
from oi_core.approval_resume import ApprovalResumer
from oi_core.errors import ModelErrorKind, ModelRequestError
from .scenario_tasks import (
    _answer,
    _fake_spec,
    _scenario_reconciliation,
    _scenario_task_resume,
    _tool_response,
)


SCENARIOS: dict[str, str] = {
    "basic": "单轮文本往返，并核对 SQLite 运行记录。",
    "tools": "调用一个场景专用假工具，并核对调用账。",
    "compaction": "压缩较长历史，核对压缩事件与请求内容变化。",
    "retry": "模拟一次限流，再验证模型请求重试。",
    "budget": "分别触发请求次数上限和模型 token 预算。",
    "approval": "实际执行审批等待、批准续跑和拒绝流程。",
    "cancel": "在模型请求等待期间取消运行。",
    "failure": "验证模型协议错误和假工具异常。",
    "task_resume": "重开 SQLite 后由 TaskDriver 恢复第二代任务。",
    "reconciliation": "恢复未知工具副作用，并确认 TaskDriver 阻止重放。",
}


class _Checks:
    def __init__(self) -> None:
        self.values: dict[str, bool] = {}
        self.lines: list[str] = []

    def add(self, key: str, passed: bool, expected: str, actual: str) -> None:
        value = bool(passed)
        self.values[key] = value
        state = "通过" if value else "失败"
        self.lines.append(
            f"{key}：{state}；预期 {expected}；实得 {actual}")


class _ScriptedModel:
    """按序返回响应或异常；所有接口均为纯本地实现。"""

    output_token_limit = 256

    def __init__(self, responses: Sequence[Any]) -> None:
        self.responses = list(responses)
        self.calls = 0
        self.requests: list[list[dict[str, Any]]] = []

    @staticmethod
    def estimate_request_tokens(messages: Sequence[Mapping[str, Any]],
                                max_output_tokens: int = 0) -> int:
        chars = sum(len(str(message.get("content") or "")) for message in messages
                    if isinstance(message, Mapping))
        return max(1, (chars + 3) // 4) + max_output_tokens

    @staticmethod
    def format_tool_results(results: Sequence[ToolResult]
                            ) -> Sequence[Mapping[str, Any]]:
        return [
            {"role": "tool", "tool_call_id": item.call_id, "content": item.output}
            for item in results
        ]

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self._take(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext) -> Any:
        if request_context.cancel_event.is_set():
            raise RuntimeError("scenario model observed cancellation")
        if (request_context.reserve_attempt is not None
                and not request_context.reserve_attempt()):
            raise ModelRequestError(
                "scenario request budget exhausted",
                kind=ModelErrorKind.BUDGET_EXCEEDED,
                request_attempts=0,
            )
        return self._take(messages, request_context)

    def _take(self, messages: Sequence[Mapping[str, Any]],
              request_context: ModelRequestContext | None) -> Any:
        self.requests.append([dict(message) for message in messages])
        del request_context
        self.calls += 1
        if not self.responses:
            raise AssertionError("离线脚本模型没有剩余响应")
        value = self.responses.pop(0)
        if isinstance(value, BaseException):
            raise value
        if callable(value):
            return value()
        return value


class _FakeExecutor:
    """仅识别假工具名，绝不访问文件、进程、网络或外部服务。"""

    allowed_names = frozenset({"fake_echo", "fake_read", "fake_write"})

    def __init__(self, *, failing_names: Sequence[str] = ()) -> None:
        self.failing_names = frozenset(failing_names)
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> str:
        if call.name not in self.allowed_names:
            raise AssertionError(f"禁止执行非场景工具：{call.name}")
        self.calls.append(call)
        if call.name in self.failing_names:
            raise RuntimeError("预期中的场景假工具异常")
        return f"fake-result:{call.name}:{call.arguments.get('value', '')}"


class _BlockingModel(_ScriptedModel):
    def __init__(self, entered: threading.Event) -> None:
        super().__init__([])
        self.entered = entered

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: ModelRequestContext) -> ModelResponse:
        self.calls += 1
        self.entered.set()
        if request_context.cancel_event.wait(5):
            raise RuntimeError("场景模型在请求期间观察到取消")
        return _answer("取消未生效")


class _Harness:
    def __init__(self, name: str, root: Path,
                 cancel: threading.Event | None) -> None:
        self.name = name
        self.cancel = cancel
        self.directory = root / f"{name}-{uuid4().hex}"
        self.directory.mkdir(parents=True, exist_ok=False)
        self.db_path = self.directory / "scenario.sqlite3"
        self.store = SQLiteRuntimeStore(self.db_path)
        self.session_id = ""
        self._session_number = 0
        self.checks = _Checks()
        self.aborted = False

    def new_session(self, label: str, *,
                    initial_messages: Sequence[Mapping[str, Any]] = ()) -> str:
        self._session_number += 1
        suffix = uuid4().hex[:12]
        session_id = f"tui-{self.name}-{self._session_number}-{suffix}"
        self.store.create_session(
            session_id,
            {"scenario": self.name, "label": label},
            initial_messages,
        )
        if not self.session_id:
            self.session_id = session_id
        return session_id

    def ensure_primary(self, *,
                       initial_messages: Sequence[Mapping[str, Any]] = ()) -> str:
        if not self.session_id:
            return self.new_session("main", initial_messages=initial_messages)
        return self.session_id

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def abort_if_cancelled(self) -> bool:
        if not self.cancelled():
            return False
        self.aborted = True
        self.checks.add("scenario_cancelled", True, "调用方取消后停止后续步骤",
                        "已观察到取消事件")
        return True

    def runtime(self, *, session_id: str, model: Any,
                messages: Sequence[Mapping[str, Any]],
                start_messages: Sequence[Mapping[str, Any]] = (),
                tools: Any | None = None,
                tool_specs: Mapping[str, ToolSpec] | None = None,
                policy: CapabilityPolicy | None = None,
                cancel_event: threading.Event | None = None,
                auto_compact: Callable[..., Any] | None = None,
                request_budget: Any | None = None,
                max_request_attempts: int | None = None,
                max_model_tokens: int | None = None,
                max_turns: int = 3) -> AgentRuntime:
        if cancel_event is None:
            cancel_event = self.cancel
        workspace = str(self.directory)
        return AgentRuntime(
            model,
            tools if tools is not None else _FakeExecutor(),
            [dict(message) for message in messages],
            tool_specs=tool_specs if tool_specs is not None else {},
            hooks=RuntimeHooks(),
            session_id=session_id,
            max_turns=max_turns,
            max_request_attempts=max_request_attempts,
            max_model_tokens=max_model_tokens,
            context_window_tokens=4096,
            compact_budget_tokens=4096,
            request_budget=request_budget,
            cancel_event=cancel_event,
            journal=self.store,
            start_messages=start_messages,
            policy=policy or CapabilityPolicy(
                {"scenario.fake", "scenario.approval"},
                workspace=workspace,
                version="tui-scenario-v1",
            ),
            workspace=workspace,
            auto_compact=auto_compact,
        )

    def close(self) -> None:
        self.store.close()

    def result(self) -> dict[str, Any]:
        if not self.session_id:
            self.ensure_primary()
        detail = "；".join(self.checks.lines) or "场景未执行"
        if self.aborted:
            detail = "场景已由调用方取消；" + detail
        return {
            "name": self.name,
            "passed": bool(self.checks.values)
            and all(self.checks.values.values()) and not self.aborted,
            "checks": dict(self.checks.values),
            "db_path": self.db_path,
            "session_id": self.session_id,
            "detail": detail,
        }


def _scenario_basic(h: _Harness) -> None:
    first_prompt = "用一句话确认离线运行。"
    first_messages = [{"role": "user", "content": first_prompt}]
    session_id = h.ensure_primary(initial_messages=first_messages)
    if h.abort_if_cancelled():
        return
    first_model = _ScriptedModel([_answer("离线运行正常。")])
    first_runtime = h.runtime(
        session_id=session_id, model=first_model, messages=first_messages)
    first_result = first_runtime.run()
    first_history = h.store.load_messages(session_id)

    second_prompt = "继续确认同一会话可追加消息。"
    second_messages = [dict(item) for item in first_history]
    second_messages.append({"role": "user", "content": second_prompt})
    second_model = _ScriptedModel([_answer("第二轮也已完成。")])
    second_runtime = h.runtime(
        session_id=session_id, model=second_model, messages=second_messages,
        start_messages=second_messages[-1:])
    second_result = second_runtime.run()

    saved = h.store.list_runs(session_id)
    history = h.store.load_messages(session_id)
    events = h.store.list_events(session_id)
    has_first_answer = any(
        item.get("role") == "assistant" and item.get("content") == "离线运行正常。"
        for item in history)
    has_second_answer = any(
        item.get("role") == "assistant" and item.get("content") == "第二轮也已完成。"
        for item in history)
    h.checks.add("runtime_completed",
                 first_result.status is RunStatus.COMPLETED
                 and second_result.status is RunStatus.COMPLETED,
                 "同一会话两次 AgentRuntime 均返回 completed",
                 f"first={first_result.status.value}, second={second_result.status.value}")
    h.checks.add("answer_persisted", has_first_answer and has_second_answer,
                 "SQLite 消息账含两轮 assistant 回复",
                 f"first={has_first_answer}, second={has_second_answer}")

    second_request = second_model.requests[0] if second_model.requests else []
    prior_history_reused = (
        len(second_model.requests) == 1
        and second_request[:len(first_history)] == first_history
        and any(item.get("role") == "user"
                and item.get("content") == first_prompt for item in second_request)
        and any(item.get("role") == "assistant"
                and item.get("content") == "离线运行正常。" for item in second_request)
        and second_request[-1].get("role") == "user"
        and second_request[-1].get("content") == second_prompt
    )
    h.checks.add("prior_history_reused", prior_history_reused,
                 "第二次模型请求包含 SQLite 读取的首轮历史和新用户消息",
                 f"first_history={len(first_history)}, second_request={len(second_request)}")
    appended_messages = (
        len(history) >= len(first_history) + 2
        and history[:len(first_history)] == first_history
        and any(item.get("role") == "user"
                and item.get("content") == second_prompt for item in history)
        and has_first_answer and has_second_answer
    )
    h.checks.add("messages_appended", appended_messages,
                 "SQLite 同一会话保留首轮消息并追加第二轮问答",
                 f"before={len(first_history)}, after={len(history)}")

    finished_count = sum(
        row["kind"] == "run_finished"
        and row["payload"].get("status") == "completed"
        for row in events
    )
    h.checks.add("sqlite_run_recorded", len(saved) == 2 and finished_count == 2,
                 "SQLite 含同一会话两次 completed 运行和结束事件",
                 f"runs={len(saved)}, completed_run_finished={finished_count}")
    h.checks.add("second_runtime_completed",
                 second_result.status is RunStatus.COMPLETED,
                 "第二次 AgentRuntime 返回 completed", second_result.status.value)


def _scenario_tools(h: _Harness) -> None:
    prompt = "调用 fake_echo。"
    messages = [{"role": "user", "content": prompt}]
    session_id = h.ensure_primary(initial_messages=messages)
    if h.abort_if_cancelled():
        return
    call = ToolCall("fake-echo-1", "fake_echo", {"value": "hello"})
    model = _ScriptedModel([
        _tool_response(call),
        _answer("假工具已完成。"),
    ])
    executor = _FakeExecutor()
    runtime = h.runtime(
        session_id=session_id, model=model, messages=messages, tools=executor,
        tool_specs=_fake_spec("fake_echo"),
    )
    result = runtime.run()
    invocations = h.store.list_tool_invocations(result.run_id)
    tool_done = any(row["kind"] == "tool_completed"
                    and row["payload"].get("call_id") == call.id
                    for row in h.store.list_events(session_id))
    h.checks.add("tool_run_completed", result.status is RunStatus.COMPLETED,
                 "AgentRuntime 返回 completed", result.status.value)
    h.checks.add("fake_tool_called_once", len(executor.calls) == 1
                 and executor.calls[0].id == call.id,
                 "假工具恰好调用一次", f"调用次数={len(executor.calls)}")
    invocation = next((row for row in invocations if row["call_id"] == call.id), {})
    h.checks.add("tool_ledger_committed",
                 invocation.get("state") == "result_committed" and tool_done,
                 "SQLite 调用账为 result_committed 且存在完成事件",
                 f"state={invocation.get('state')}, tool_completed={tool_done}")


def _scenario_compaction(h: _Harness) -> None:
    history: list[dict[str, str]] = []
    for index in range(8):
        history.append({"role": "user", "content": f"历史记录 {index}：" + "旧信息" * 40})
        history.append({"role": "assistant", "content": f"已确认记录 {index}。" + "摘要" * 20})
    history.append({"role": "user", "content": "继续处理。"})
    session_id = h.ensure_primary(initial_messages=history)
    if h.abort_if_cancelled():
        return
    compact_calls: list[int] = []

    def compact(messages: list[dict[str, Any]], **_kwargs: Any):
        compact_calls.append(len(messages))
        if len(messages) <= 2:
            return messages, False, None
        compacted = [
            {"role": "assistant", "content": "已压缩的场景历史。"},
            dict(messages[-1]),
        ]
        return compacted, True, {
            "folded_ordinal_start": 0,
            "folded_ordinal_end": len(messages) - 2,
            "summary_source": "offline_scenario",
        }

    model = _ScriptedModel([_answer("压缩后继续完成。")])
    runtime = h.runtime(
        session_id=session_id, model=model, messages=history,
        auto_compact=compact,
    )
    result = runtime.run()
    compacted_events = [
        row["payload"] for row in h.store.list_events(session_id)
        if row["kind"] == "context_compacted"
    ]
    event = compacted_events[-1] if compacted_events else {}
    changed = event.get("compacted_message_count", 0) < event.get(
        "original_message_count", 0)
    h.checks.add("compaction_runtime_completed",
                 result.status is RunStatus.COMPLETED,
                 "压缩后 AgentRuntime 返回 completed", result.status.value)
    h.checks.add("compaction_event_emitted", bool(compacted_events),
                 "SQLite 含 context_compacted 事件",
                 f"事件数={len(compacted_events)}")
    h.checks.add("compaction_changed_request", changed and bool(compact_calls),
                 "压缩后的消息数少于原消息数",
                 f"原数={event.get('original_message_count')}, "
                 f"压缩后={event.get('compacted_message_count')}, "
                 f"压缩器调用={len(compact_calls)}")


def _scenario_retry(h: _Harness) -> None:
    prompt = "验证限流后的重试。"
    messages = [{"role": "user", "content": prompt}]
    session_id = h.ensure_primary(initial_messages=messages)
    if h.abort_if_cancelled():
        return
    response_delay = 0.02

    def _delayed_success() -> ModelResponse:
        time.sleep(response_delay)
        return _answer("重试后成功。")

    model = _ScriptedModel([
        ModelRequestError(
            "场景模拟限流", kind=ModelErrorKind.RATE_LIMIT,
            retry_after=0, request_attempts=1,
        ),
        _delayed_success,
    ])
    runtime = h.runtime(session_id=session_id, model=model, messages=messages)
    started = time.perf_counter()
    result = runtime.run()
    elapsed = time.perf_counter() - started
    retry_events = [
        row for row in h.store.list_events(session_id)
        if row["kind"] == "model_retry"
    ]
    expected_retry_payload = {
        "error_category": "rate_limit",
        "scope": "kernel",
        "attempt": 1,
        "next_attempt": 2,
        "delay_seconds": 0.0,
    }
    actual_retry_payload = retry_events[0]["payload"] if len(retry_events) == 1 else {}
    retry_payload_matches = (
        len(retry_events) == 1
        and all(actual_retry_payload.get(key) == value
                for key, value in expected_retry_payload.items())
    )
    h.checks.add("retry_event_observed", retry_payload_matches,
                 "SQLite 恰好记录关键字段匹配的 kernel model_retry",
                 f"events={len(retry_events)}, payload={actual_retry_payload}")
    h.checks.add("retry_made_second_request", model.calls == 2
                 and result.request_attempts >= 2,
                 "脚本模型两次请求且结果记录至少两次尝试",
                 f"模型请求={model.calls}, 账本尝试={result.request_attempts}")
    h.checks.add("retry_completed", result.status is RunStatus.COMPLETED,
                 "重试后 AgentRuntime 返回 completed", result.status.value)
    delay_observed = elapsed >= response_delay / 2
    h.checks.add("retry_delay_observed", delay_observed,
                 "成功的第二次请求产生可观察的小额实际延迟",
                 f"elapsed={elapsed:.4f}s, threshold={response_delay / 2:.4f}s")


def _scenario_budget(h: _Harness) -> None:
    if h.abort_if_cancelled():
        return
    attempt_prompt = "请求次数预算样例。"
    attempt_messages = [{"role": "user", "content": attempt_prompt}]
    attempt_session = h.ensure_primary(initial_messages=attempt_messages)
    attempt_model = _ScriptedModel([
        ModelRequestError(
            "场景限流", kind=ModelErrorKind.RATE_LIMIT,
            retry_after=0, request_attempts=1,
        ),
        _answer("不应越过次数预算。"),
    ])
    attempt_runtime = h.runtime(
        session_id=attempt_session, model=attempt_model,
        messages=attempt_messages, max_request_attempts=1,
    )
    attempt_result = attempt_runtime.run()
    attempt_used = attempt_runtime.request_budget.attempts_used
    attempt_event = any(
        row["kind"] == "budget_exceeded"
        and row["payload"].get("budget") == "request_attempts"
        for row in h.store.list_events(attempt_session)
    )
    h.checks.add("attempt_budget_enforced",
                 attempt_result.status is RunStatus.BUDGET_EXCEEDED
                 and attempt_used == 1 and attempt_model.calls == 1
                 and attempt_event,
                 "最多一次模型请求并以次数预算结束",
                 f"status={attempt_result.status.value}, used={attempt_used}, "
                 f"model_calls={attempt_model.calls}, event={attempt_event}")

    if h.abort_if_cancelled():
        return
    token_prompt = "token 预算样例。"
    token_messages = [{"role": "user", "content": token_prompt}]
    token_session = h.new_session("token-budget", initial_messages=token_messages)
    token_model = _ScriptedModel([
        ModelResponse(
            text="token 预算内完成。",
            history_items=({"role": "assistant", "content": "token 预算内完成。"},),
            input_tokens=12,
            output_tokens=4,
        )
    ])
    token_runtime = h.runtime(
        session_id=token_session, model=token_model,
        messages=token_messages, max_model_tokens=64,
    )
    token_result = token_runtime.run()
    token_used = token_runtime.request_budget.tokens_used
    h.checks.add("token_budget_accounted",
                 token_result.status is RunStatus.COMPLETED
                 and token_result.max_model_tokens == 64
                 and token_result.accounted_model_tokens == 16
                 and token_used == 16,
                 "64 token 上限下按 provider 用量记账 16 token",
                 f"status={token_result.status.value}, limit="
                 f"{token_result.max_model_tokens}, result_used="
                 f"{token_result.accounted_model_tokens}, budget_used={token_used}")
    token_events = h.store.list_events(token_session)
    h.checks.add("token_budget_run_persisted",
                 any(row["kind"] == "run_finished"
                     and row["payload"].get("status") == "completed"
                     for row in token_events),
                 "SQLite 记录 token 预算场景的 completed 运行",
                 f"run_finished={sum(row['kind'] == 'run_finished' for row in token_events)}")
    h.checks.add("primary_session_retained",
                 bool(h.session_id) and h.session_id == attempt_session,
                 "UI 返回预算场景首个主会话标识",
                 f"main={attempt_session}, returned={h.session_id or 'empty'}")


def _scenario_approval(h: _Harness) -> None:
    if h.abort_if_cancelled():
        return
    tool_specs = _fake_spec(
        "fake_write", effect=ToolEffect.WRITE, capability="scenario.approval")
    policy = CapabilityPolicy(
        set(), approval_required={"scenario.approval"},
        workspace=str(h.directory), version="tui-approval-v1",
    )
    call = ToolCall("approval-allow-1", "fake_write", {"value": "allow"})
    messages = [{"role": "user", "content": "等待审批后执行假工具。"}]
    session_id = h.ensure_primary(initial_messages=messages)
    executor = _FakeExecutor()
    start = h.runtime(
        session_id=session_id,
        model=_ScriptedModel([_tool_response(call)]),
        messages=messages, tools=executor, tool_specs=tool_specs, policy=policy,
    )
    waiting = start.run()
    pending = h.store.list_approval_requests(waiting.run_id)
    not_executed = not executor.calls
    h.checks.add("approval_waited",
                 waiting.status is RunStatus.WAITING_APPROVAL
                 and bool(pending) and pending[0]["status"] == "pending"
                 and not_executed,
                 "待审批已落账且批准前假工具未执行",
                 f"status={waiting.status.value}, approval="
                 f"{pending[0]['status'] if pending else 'missing'}, "
                 f"tool_calls={len(executor.calls)}")
    if h.abort_if_cancelled():
        return
    continuation = h.runtime(
        session_id=session_id,
        model=_ScriptedModel([]),
        messages=waiting.messages,
        tools=executor, tool_specs=tool_specs, policy=policy,
    )
    resumed = ApprovalResumer(continuation).resume(
        waiting.run_id, call.id, "离线场景审批人")
    final_approval = h.store.list_approval_requests(waiting.run_id)
    h.checks.add("approval_resume_completed",
                 resumed.status is RunStatus.COMPLETED
                 and len(executor.calls) == 1
                 and bool(final_approval)
                 and final_approval[0]["status"] == "consumed",
                 "批准后恢复原调用一次并将审批记为 consumed",
                 f"status={resumed.status.value}, tool_calls={len(executor.calls)}, "
                 f"approval={final_approval[0]['status'] if final_approval else 'missing'}")

    if h.abort_if_cancelled():
        return
    reject_call = ToolCall("approval-reject-1", "fake_write", {"value": "reject"})
    reject_messages = [{"role": "user", "content": "拒绝一个待审批假工具。"}]
    reject_session = h.new_session("approval-reject",
                                   initial_messages=reject_messages)
    reject_executor = _FakeExecutor()
    reject_runtime = h.runtime(
        session_id=reject_session,
        model=_ScriptedModel([_tool_response(reject_call)]),
        messages=reject_messages, tools=reject_executor,
        tool_specs=tool_specs, policy=policy,
    )
    reject_waiting = reject_runtime.run()
    rejection = h.store.reject_approval_request(
        reject_session, reject_waiting.run_id, reject_call.id, "离线场景审批人")
    rejected = h.store.list_approval_requests(reject_waiting.run_id)
    h.checks.add("approval_rejected_without_execution",
                 reject_waiting.status is RunStatus.WAITING_APPROVAL
                 and rejection["session_status"] == "idle"
                 and bool(rejected) and rejected[0]["status"] == "rejected"
                 and not reject_executor.calls,
                 "拒绝后审批为 rejected 且假工具零调用",
                 f"status={reject_waiting.status.value}, session="
                 f"{rejection['session_status']}, approval="
                 f"{rejected[0]['status'] if rejected else 'missing'}, "
                 f"tool_calls={len(reject_executor.calls)}")
    h.checks.add("primary_session_retained",
                 bool(h.session_id) and h.session_id == session_id,
                 "UI 返回审批场景首个主会话标识",
                 f"main={session_id}, returned={h.session_id or 'empty'}")


def _scenario_cancel(h: _Harness) -> None:
    prompt = "在模型请求中等待取消信号。"
    messages = [{"role": "user", "content": prompt}]
    session_id = h.ensure_primary(initial_messages=messages)
    if h.cancelled():
        h.abort_if_cancelled()
        return
    cancel_event = h.cancel or threading.Event()
    entered = threading.Event()
    model = _BlockingModel(entered)
    runtime = h.runtime(
        session_id=session_id, model=model, messages=messages,
        cancel_event=cancel_event,
    )
    outcomes: list[Any] = []

    def run() -> None:
        try:
            outcomes.append(runtime.run())
        except BaseException as exc:
            outcomes.append(exc)

    worker = threading.Thread(target=run, name="tui-scenario-cancel", daemon=True)
    worker.start()
    started = entered.wait(3)
    if started and not cancel_event.is_set():
        cancel_event.set()
    worker.join(6)
    if worker.is_alive():
        cancel_event.set()
        worker.join(2)
    result = outcomes[0] if outcomes and not isinstance(outcomes[0], BaseException) else None
    events = h.store.list_events(session_id)
    h.checks.add("cancel_model_request_started", started,
                 "模型请求已进入等待状态后再取消",
                 "请求已进入" if started else "请求未进入")
    h.checks.add("cancel_event_set_in_flight",
                 started and cancel_event.is_set(),
                 "模型请求等待期间取消事件已设置",
                 f"event_set={cancel_event.is_set()}, thread_alive={worker.is_alive()}")
    h.checks.add("runtime_cancelled_in_flight",
                 result is not None and result.status is RunStatus.CANCELLED,
                 "AgentRuntime 返回 cancelled",
                 result.status.value if result is not None else
                 (str(outcomes[0]) if outcomes else "无运行结果"))
    recorded = any(row["kind"] == "run_finished"
                   and row["payload"].get("status") == "cancelled"
                   for row in events)
    h.checks.add("cancel_status_persisted", recorded,
                 "SQLite run_finished 状态为 cancelled",
                 f"cancelled 结束事件={recorded}")


def _scenario_failure(h: _Harness) -> None:
    prompt = "验证协议错误收敛。"
    messages = [{"role": "user", "content": prompt}]
    session_id = h.ensure_primary(initial_messages=messages)
    if h.abort_if_cancelled():
        return
    protocol_runtime = h.runtime(
        session_id=session_id,
        model=_ScriptedModel([{"not": "a ModelResponse"}]),
        messages=messages,
    )
    protocol_result = protocol_runtime.run()
    protocol_event = any(
        row["kind"] == "runtime_error"
        and row["payload"].get("category") == "protocol"
        for row in h.store.list_events(session_id)
    )
    h.checks.add("model_protocol_error",
                 protocol_result.status is RunStatus.PROTOCOL_ERROR and protocol_event,
                 "非法模型响应收敛为 PROTOCOL_ERROR 并留下事件",
                 f"status={protocol_result.status.value}, event={protocol_event}")

    if h.abort_if_cancelled():
        return
    tool_call = ToolCall("fake-error-1", "fake_read", {"value": "read"})
    tool_messages = [{"role": "user", "content": "执行一个抛异常的假读取。"}]
    tool_session = h.new_session("tool-exception", initial_messages=tool_messages)
    executor = _FakeExecutor(failing_names=("fake_read",))
    tool_runtime = h.runtime(
        session_id=tool_session,
        model=_ScriptedModel([
            _tool_response(tool_call),
            _answer("假工具错误已返回给模型。"),
        ]),
        messages=tool_messages, tools=executor,
        tool_specs=_fake_spec("fake_read", effect=ToolEffect.READ),
    )
    tool_result = tool_runtime.run()
    failed_result = next(
        (item for item in tool_result.tool_results if item.call_id == tool_call.id),
        None,
    )
    h.checks.add("fake_tool_exception_captured",
                 failed_result is not None and failed_result.status == "failed"
                 and "预期中的场景假工具异常" in failed_result.error
                 and len(executor.calls) == 1,
                 "假工具异常作为 failed 结果记账，且只调用一次",
                 f"status={failed_result.status if failed_result else 'missing'}, "
                 f"calls={len(executor.calls)}")
    h.checks.add("tool_failure_run_completed",
                 tool_result.status is RunStatus.COMPLETED,
                 "已知只读假工具异常可由后续模型轮次收尾",
                 tool_result.status.value)
    h.checks.add("primary_session_retained",
                 bool(h.session_id) and h.session_id == session_id,
                 "UI 返回异常场景首个主会话标识",
                 f"main={session_id}, returned={h.session_id or 'empty'}")


_SCENARIO_RUNNERS: dict[str, Callable[[_Harness], None]] = {
    "basic": _scenario_basic,
    "tools": _scenario_tools,
    "compaction": _scenario_compaction,
    "retry": _scenario_retry,
    "budget": _scenario_budget,
    "approval": _scenario_approval,
    "cancel": _scenario_cancel,
    "failure": _scenario_failure,
    "task_resume": _scenario_task_resume,
    "reconciliation": _scenario_reconciliation,
}


def run_scenario(name: str, root: Path,
                 cancel: threading.Event | None = None) -> dict[str, Any]:
    """独立运行一个离线场景，保留 SQLite 账本供复盘。"""
    if name not in SCENARIOS:
        raise ValueError(f"未知 TUI 场景：{name}")
    harness: _Harness | None = None
    try:
        harness = _Harness(name, Path(root), cancel)
        if cancel is not None and cancel.is_set():
            harness.ensure_primary()
            harness.abort_if_cancelled()
        else:
            _SCENARIO_RUNNERS[name](harness)
    except Exception as exc:
        if harness is None:
            raise
        if not harness.session_id:
            harness.ensure_primary()
        harness.checks.add(
            "scenario_execution",
            False,
            "场景正常完成所有步骤",
            f"{type(exc).__name__}: {exc}",
        )
    finally:
        if harness is not None:
            harness.close()
    if harness is None:
        raise RuntimeError("TUI 场景运行器未能创建本地账本")
    return harness.result()
