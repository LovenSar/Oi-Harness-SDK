"""G0-3 轮中检查点/打断：工具结果边界生效用例。

覆盖验收：
  - 长单轮多工具批（>=3 个工具调用）时，截止检查点在工具边界触发，
    每个 lead 只注入一次，不是只在轮首注入；
  - 预算/上下文/轮数临近阈值时收束提示注入一次，不重复灌；
  - 工具边界收到打断/取消消息时立即生效，不等下一轮轮首；
  - 正常完成路径的 RunStatus 不受影响。

只依赖内核契约与假模型/假工具，不接网络、不读磁盘。
"""
from __future__ import annotations

import time
import unittest

from oi_core.contracts import (
    ModelResponse,
    RunStatus,
    ToolCall,
    ToolResult,
)
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.policy import AllowAllPolicy
from oi_core.tools import ToolSpec
from oi_core.orchestration.mailbox import (
    message_is_interrupt,
    route_worker_message,
)

PROBE_SPECS = {
    "probe": ToolSpec(name="probe", optional=("q",), read_only=True,
                      parallel_safe=True),
}


def _tool_response(call_id: str) -> ModelResponse:
    return ModelResponse(
        tool_calls=(ToolCall(id=call_id, name="probe",
                             arguments={"q": "x"}),),
        history_items=({"role": "assistant", "content": "call"},),
    )


def _text_response(text: str = "done") -> ModelResponse:
    return ModelResponse(
        text=text,
        history_items=({"role": "assistant", "content": text},),
    )


class FakeModel:
    """脚本化模型：依次吐出预置响应，支持上下文请求口径。"""

    def __init__(self, script: list[ModelResponse]) -> None:
        self.script = list(script)
        self.complete_calls = 0
        self.requests: list[list] = []

    def complete_with_context(self, messages, request_context):
        self.complete_calls += 1
        self.requests.append(list(messages))
        return self.script.pop(0)

    def complete(self, messages):
        return self.complete_with_context(messages, None)

    @staticmethod
    def format_tool_results(results):
        return [
            {"role": "tool", "tool_call_id": item.call_id,
             "content": item.output}
            for item in results
        ]

    @staticmethod
    def estimate_request_tokens(messages, max_output_tokens: int = 0) -> int:
        return 1


class FakeTools:
    """记录工具调用，返回固定成功结果。"""

    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    def execute(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(call_id=call.id, name=call.name, output="ok")


def _build(model: FakeModel, tools: FakeTools, **kwargs) -> AgentRuntime:
    kwargs.setdefault("policy", AllowAllPolicy())
    kwargs.setdefault("tool_specs", PROBE_SPECS)
    return AgentRuntime(model, tools, [
        {"role": "user", "content": "task"}], **kwargs)


class CheckpointBoundaryTests(unittest.TestCase):
    def test_checkpoint_fires_at_tool_boundary_once(self):
        """三个工具批后检查点在边界注入，每个 lead 仅一次。"""
        script = [
            _tool_response("c1"),
            _tool_response("c2"),
            _tool_response("c3"),
            _text_response(),
        ]
        model = FakeModel(script)
        tools = FakeTools()
        runtime = _build(model, tools, max_turns=4,
                         deadline=time.monotonic() + 30)
        # 截止前 30 秒提醒；构造后直接绑定 lead，避免依赖环境变量。
        runtime.checkpoint_leads_seconds = (30,)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertGreaterEqual(len(tools.calls), 3)
        prompts = [m for m in result.messages
                   if m.get("content", "").startswith("[MID-RUN CHECKPOINT]")]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(len(runtime._fired_checkpoint_leads), 1)

    def test_checkpoint_boundary_acts_when_head_did_not_fire(self):
        """头轮不在提醒窗口时，工具边界检查仍会按截止时间注入。"""
        script = [_tool_response("c1"), _text_response()]
        model = FakeModel(script)
        tools = FakeTools()
        runtime = _build(model, tools)
        runtime.checkpoint_leads_seconds = (30,)

        now = 1_000.0
        runtime._clock = lambda: now
        runtime.deadline = now + 60  # 剩余 60 秒 > lead 30，头轮不触发

        # 模拟工具批执行后时间推进：剩余 10 秒，进入提醒窗口。
        now = 1_050.0
        runtime._clock = lambda: now
        runtime._check_tool_result_boundary(turns=1)

        prompts = [m for m in runtime.messages
                   if m.get("content", "").startswith("[MID-RUN CHECKPOINT]")]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(len(runtime._fired_checkpoint_leads), 1)

    def test_budget_threshold_injected_once(self):
        """临近轮数上限时收束提示注入一次，不重复灌。"""
        script = [_tool_response("c1"), _text_response()]
        model = FakeModel(script)
        tools = FakeTools()
        runtime = _build(model, tools, max_turns=2)

        # 第 1 轮已处于最后一轮窗口（turns >= max_turns - 1）。
        runtime._maybe_inject_budget_threshold(turns=1)
        self.assertTrue(runtime._budget_threshold_prompted)

        # 再次检查不得重复注入。
        runtime._maybe_inject_budget_threshold(turns=1)
        prompts = [m for m in runtime.messages
                   if m.get("content", "").startswith("[BUDGET NEAR LIMIT]")]
        self.assertEqual(len(prompts), 1)

    def test_interrupt_takes_effect_at_boundary(self):
        """工具边界收到打断即取消，不等下一轮轮首。"""
        script = [
            _tool_response("c1"),
            _tool_response("c2"),
            _tool_response("c3"),
            _text_response(),
        ]
        model = FakeModel(script)
        tools = FakeTools()
        # 第一批之后出现打断请求：边界检查读到后置位 cancel_event。
        checker = CallsAfterFirstBatch()
        runtime = _build(model, tools, interrupt_checker=checker)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.CANCELLED)
        self.assertTrue(runtime.cancel_event.is_set())
        self.assertGreaterEqual(len(tools.calls), 1)
        self.assertGreaterEqual(checker.calls, 1)
        self.assertNotEqual(result.status, RunStatus.COMPLETED)

    def test_normal_completion_path_unaffected(self):
        """无打断时正常收尾，RunStatus 为 COMPLETED。"""
        script = [_tool_response("c1"), _text_response()]
        model = FakeModel(script)
        tools = FakeTools()
        runtime = _build(model, tools)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertFalse(runtime.cancel_event.is_set())


class CallsAfterFirstBatch:
    """第一批工具之后返回打断请求；之前返回 False。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls > 1


class MailboxInterruptTests(unittest.TestCase):
    def test_route_classifies_interrupt_kind_and_payload(self):
        running_queue: list[str] = []
        note = route_worker_message(
            running=True, instruction="keep working", queue=running_queue)
        self.assertFalse(note["interrupt"])

        command = route_worker_message(
            running=True, instruction="stop now", queue=running_queue,
            kind="command")
        self.assertTrue(command["interrupt"])

        cancel = route_worker_message(
            running=False, instruction="abort", queue=running_queue,
            payload={"cancel": True})
        self.assertTrue(cancel["interrupt"])

    def test_message_is_interrupt_classifier(self):
        self.assertTrue(message_is_interrupt(
            {"kind": "abort", "payload": {}}))
        self.assertTrue(message_is_interrupt(
            {"kind": "note", "payload": {"interrupt": True}}))
        self.assertFalse(message_is_interrupt(
            {"kind": "question", "payload": {}}))
        self.assertFalse(message_is_interrupt(
            {"kind": "note", "payload": {"interrupt": "no"}}))

    def test_old_call_signature_stays_compatible(self):
        queue: list[str] = []
        result = route_worker_message(
            running=False, instruction="resume", queue=queue)
        self.assertEqual(result["action"], "resume")
        self.assertEqual(result["prompt"], "resume")
        self.assertFalse(result["interrupt"])


if __name__ == "__main__":
    unittest.main()
