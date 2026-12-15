"""最小 adapter 示例：一个把用户输入原样回显的领域。

它演示 SDK 的三个接点：
- ``TaskAdapter``：构建一次运行并解释结果；
- ``AgentRuntime``：内核轮次循环；
- ``validate_adapter``：adapter 作者可自测的契约检查。

运行：``python -m harness.examples.minimal_adapter``
"""
from __future__ import annotations

from typing import Any, Mapping

from oi_core import (
    AgentRuntime,
    ModelResponse,
    RunResult,
    TaskAdapter,
    TurnDecision,
)
from oi_core.policy import AllowAllPolicy


class EchoModel:
    """不调用外部服务的最小模型：把最后一条 user 消息回显。"""

    def complete(self, messages):
        text = ""
        for message in reversed(list(messages)):
            if message.get("role") == "user":
                text = str(message.get("content") or "")
                break
        return ModelResponse(
            text=f"echo: {text}", tool_calls=(),
            history_items=({"role": "assistant", "content": f"echo: {text}"},))

    @staticmethod
    def format_tool_results(results):
        return ()


class _NoTools:
    def execute(self, call):  # pragma: no cover - defensive
        raise RuntimeError("the echo example registers no tools")


class EchoAdapter(TaskAdapter):
    """一个完整但最小的领域适配器。"""

    session_id = "example-session"
    task_id = "echo-task"
    request_id = "echo-request"

    def __init__(self, text: str):
        self.text = text

    def task_budget(self) -> Mapping[str, Any]:
        return {}

    def task_deadline(self) -> float | None:
        return None

    def build_runtime(self, *, cancel_event=None, resume_plan=None) -> AgentRuntime:
        return AgentRuntime(
            EchoModel(), _NoTools(),
            [{"role": "user", "content": self.text}],
            policy=AllowAllPolicy(), max_turns=1,
            cancel_event=cancel_event,
        )

    def handle_result(self, result: RunResult) -> TurnDecision:
        return TurnDecision(True, result.status.value, result.error)

    def handle_skip(self) -> TurnDecision:
        return TurnDecision(True, "skipped")


def run_echo(text: str = "hello sdk") -> str:
    """跑一次最小任务，返回最终 assistant 文本。"""
    adapter = EchoAdapter(text)
    result = adapter.build_runtime().run()
    decision = adapter.handle_result(result)
    assert decision.stop
    for message in reversed(result.messages):
        if message.get("role") == "assistant":
            return str(message.get("content") or "")
    return ""


def main() -> None:
    print(run_echo())


if __name__ == "__main__":
    main()
