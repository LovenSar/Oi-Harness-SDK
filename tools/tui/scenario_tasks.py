"""离线 TUI 的任务恢复与副作用协调场景。"""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence
from uuid import uuid4

from oi_core import (
    AgentRuntime,
    ModelResponse,
    SQLiteRuntimeStore,
    TaskAdapter,
    TaskDriver,
    ToolCall,
    ToolEffect,
    ToolSpec,
    TurnDecision,
)


def _answer(text: str) -> ModelResponse:
    return ModelResponse(
        text=text,
        history_items=({"role": "assistant", "content": text},),
    )


def _tool_response(call: ToolCall) -> ModelResponse:
    native_call = {
        "id": call.id,
        "type": "function",
        "function": {
            "name": call.name,
            "arguments": json.dumps(dict(call.arguments), ensure_ascii=False),
        },
    }
    return ModelResponse(
        tool_calls=(call,),
        history_items=({
            "role": "assistant",
            "content": "",
            "tool_calls": [native_call],
        },),
        finish_reason="tool_calls",
    )


def _fake_spec(name: str, *, effect: ToolEffect = ToolEffect.READ,
               capability: str = "scenario.fake") -> dict[str, ToolSpec]:
    return {
        name: ToolSpec(
            name=name,
            required=("value",),
            read_only=effect is ToolEffect.READ,
            effect=effect,
            network=False,
            capabilities=(capability,),
        )
    }


class _SimulatedProcessCrash(BaseException):
    """只用于留下可恢复的 running 调用，不执行真实副作用。"""


class _CrashExecutor:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> str:
        if call.name != "fake_write":
            raise AssertionError(f"禁止执行非场景工具：{call.name}")
        self.calls.append(call)
        raise _SimulatedProcessCrash("模拟工具派发期间进程中断")


class _RuntimeTaskAdapter(TaskAdapter):
    def __init__(self, harness: Any, session_id: str, task_id: str,
                 request_id: str, model: Any, tools: Any,
                 tool_specs: Mapping[str, ToolSpec],
                 decisions: Sequence[TurnDecision]) -> None:
        self.harness = harness
        self.session_id = session_id
        self.task_id = task_id
        self.request_id = request_id
        self.model = model
        self.tools = tools
        self.tool_specs = tool_specs
        self.decisions = list(decisions)
        self.runtimes: list[AgentRuntime] = []
        self.results: list[Any] = []
        self.resume_plans: list[dict[str, Any] | None] = []
        self.build_count = 0
        self.cancelled = False

    def task_budget(self) -> Mapping[str, Any]:
        return {"max_turns": 2}

    def task_deadline(self) -> float | None:
        return None

    def build_runtime(self, *, cancel_event: Any = None,
                      resume_plan: Any = None) -> AgentRuntime:
        self.build_count += 1
        self.resume_plans.append(resume_plan)
        messages = [{"role": "user", "content": "完成可恢复的离线任务。"}]
        runtime = self.harness.runtime(
            session_id=self.session_id,
            model=self.model,
            messages=messages,
            tools=self.tools,
            tool_specs=self.tool_specs,
            cancel_event=cancel_event,
            request_budget=(resume_plan.get("budget") if resume_plan else None),
        )
        self.runtimes.append(runtime)
        return runtime

    def handle_result(self, result: Any) -> TurnDecision:
        self.results.append(result)
        if self.decisions:
            return self.decisions.pop(0)
        return TurnDecision(True, "completed", "scenario task completed")

    def handle_skip(self) -> TurnDecision:
        return TurnDecision(True, "failed", "unexpected skipped work")

    def on_cancelled(self) -> None:
        self.cancelled = True


def _scenario_task_resume(h: Any) -> None:
    from .scenarios import _FakeExecutor, _ScriptedModel

    prompt = "完成可恢复的离线任务。"
    messages = [{"role": "user", "content": prompt}]
    session_id = h.ensure_primary(initial_messages=messages)
    if h.abort_if_cancelled():
        return
    task_id = f"task-{uuid4().hex}"
    request_id = f"request-{uuid4().hex}"
    first_adapter = _RuntimeTaskAdapter(
        h, session_id, task_id, request_id,
        _ScriptedModel([_answer("第一代已写入检查点。")]),
        _FakeExecutor(), {},
        [TurnDecision(True, "running", "模拟进程在工作单元后退出")],
    )
    first = TaskDriver(h.store, first_adapter, cancel_event=h.cancel).run()
    saved_task = h.store.task_by_request(session_id, request_id)
    checkpoint = h.store.load_latest_checkpoint(session_id)
    h.checks.add("first_generation_checkpointed",
                 first["status"] == "running" and first["generation"] == 1
                 and saved_task is not None and saved_task["status"] == "running"
                 and checkpoint is not None,
                 "第一代实际运行后任务保持 running 且已有 SQLite 检查点",
                 f"driver={first['status']}/g{first['generation']}, "
                 f"task={saved_task['status'] if saved_task else 'missing'}, "
                 f"checkpoint={checkpoint is not None}")
    if h.abort_if_cancelled():
        return
    h.close()
    h.store = SQLiteRuntimeStore(h.db_path)
    second_adapter = _RuntimeTaskAdapter(
        h, session_id, task_id, request_id,
        _ScriptedModel([_answer("第二代从 SQLite 恢复并完成。")]),
        _FakeExecutor(), {},
        [TurnDecision(True, "completed", "恢复后完成")],
    )
    resumed = TaskDriver(h.store, second_adapter, cancel_event=h.cancel).run(
        resume=True)
    plan = second_adapter.resume_plans[0] if second_adapter.resume_plans else None
    runs = h.store.list_runs(session_id)
    task = h.store.task_by_request(session_id, request_id)
    h.checks.add("resume_plan_loaded_after_reopen",
                 plan is not None and plan.get("status") == "resumable",
                 "重开数据库后 TaskAdapter 收到 resumable 计划",
                 f"plan={plan.get('status') if plan else 'missing'}")
    h.checks.add("second_generation_completed",
                 resumed["status"] == "completed" and resumed["generation"] == 2
                 and task is not None and task["status"] == "completed",
                 "TaskDriver 第二代完成并写回任务状态",
                 f"driver={resumed['status']}/g{resumed['generation']}, "
                 f"task={task['status'] if task else 'missing'}")
    h.checks.add("both_real_runtime_runs_recorded",
                 first_adapter.build_count == 1 and second_adapter.build_count == 1
                 and len(runs) == 2
                 and all(row["status"] == "completed" for row in runs),
                 "两代均运行真实 AgentRuntime 并写入 SQLite",
                 f"runtime_builds={first_adapter.build_count + second_adapter.build_count}, "
                 f"run_statuses={[row['status'] for row in runs]}")


def _scenario_reconciliation(h: Any) -> None:
    from .scenarios import _FakeExecutor, _ScriptedModel

    prompt = "完成可恢复的离线任务。"
    messages = [{"role": "user", "content": prompt}]
    session_id = h.ensure_primary(initial_messages=messages)
    if h.abort_if_cancelled():
        return
    call = ToolCall("fake-unknown-1", "fake_write", {"value": "uncertain"})
    crash_executor = _CrashExecutor()
    tool_specs = _fake_spec("fake_write", effect=ToolEffect.WRITE)
    task_id = f"task-{uuid4().hex}"
    request_id = f"request-{uuid4().hex}"
    crash_adapter = _RuntimeTaskAdapter(
        h, session_id, task_id, request_id,
        _ScriptedModel([_tool_response(call)]), crash_executor, tool_specs,
        [TurnDecision(True, "completed", "不会到达")],
    )
    try:
        TaskDriver(h.store, crash_adapter, cancel_event=h.cancel).run()
    except _SimulatedProcessCrash:
        pass
    else:
        h.checks.add("simulated_crash_left_running_call", False,
                     "假工具派发中断并留下 running 调用",
                     "未发生预期的模拟中断")
        return

    runtime = crash_adapter.runtimes[0]
    before = h.store.list_tool_invocations(runtime.run_id)
    running = next((row for row in before if row["call_id"] == call.id), {})
    h.store.save_checkpoint(session_id, runtime.run_id, {
        "turn": 1,
        "budget": {},
        "unfinished_calls": [call.id],
        "pending_approvals": [],
        "subtask_refs": [],
    })
    h.checks.add("simulated_crash_left_running_call",
                 len(crash_executor.calls) == 1 and running.get("state") == "running",
                 "仅调用一次假工具，SQLite 调用账保持 running",
                 f"fake_tool_calls={len(crash_executor.calls)}, "
                 f"invocation_state={running.get('state')}")
    if h.abort_if_cancelled():
        return
    h.close()
    h.store = SQLiteRuntimeStore(h.db_path)
    recovered = h.store.recover_interrupted(session_id)
    invocation = next(
        (row for row in h.store.list_tool_invocations(runtime.run_id)
         if row["call_id"] == call.id),
        {},
    )
    h.checks.add("unknown_side_effect_recovered",
                 invocation.get("state") == "unknown"
                 and any(row.get("status") == "needs_reconciliation"
                         for row in recovered),
                 "重开后 SQLite 将 running 调用恢复为 unknown",
                 f"state={invocation.get('state')}, recovery={recovered}")
    resume_adapter = _RuntimeTaskAdapter(
        h, session_id, task_id, request_id,
        _ScriptedModel([_answer("未知副作用不得自动重放。")]),
        _FakeExecutor(), tool_specs,
        [TurnDecision(True, "completed", "不应执行")],
    )
    outcome = TaskDriver(h.store, resume_adapter, cancel_event=h.cancel).run(
        resume=True)
    plan = outcome.get("resume_plan")
    unfinished = (plan or {}).get("unfinished_calls", [])
    task = h.store.task_by_request(session_id, request_id)
    h.checks.add("task_driver_blocks_unknown_call",
                 outcome["status"] == "needs_reconciliation"
                 and plan is not None
                 and plan.get("status") == "needs_reconciliation"
                 and any(item.get("call_id") == call.id for item in unfinished)
                 and resume_adapter.build_count == 0,
                 "TaskDriver 依据真实未知调用账阻止 runtime 和工具重放",
                 f"status={outcome['status']}, plan="
                 f"{plan.get('status') if plan else 'missing'}, "
                 f"runtime_builds={resume_adapter.build_count}")
    h.checks.add("task_reconciliation_state_persisted",
                 task is not None and task["status"] == "needs_reconciliation",
                 "SQLite 任务终态为 needs_reconciliation",
                 f"task={task['status'] if task else 'missing'}")
