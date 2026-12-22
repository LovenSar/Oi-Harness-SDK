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
from types import SimpleNamespace

from harness.tools.web_chat.subagents import WebSubagentBridge
from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.budget import RequestAttemptBudget
from oi_core.contracts import RunResult, RunStatus, ToolCall
from oi_core.tasks import ChildRuntime


class _NullHub:
    def publish(self, *_args, **_kwargs):
        return None


class _Session:
    def __init__(self) -> None:
        self.session_id = "web-parent"
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.hub = _NullHub()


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