"""A8 并发调度（默认并行度≥10）与 A9 兄弟失败取消语义。"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from harness.tools.web_chat.tools import WebToolExecutor
from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.engine import AgentRuntime
from oi_core.engine import tools as tools_module
from oi_core.policy import AllowAllPolicy
from oi_core.tools import TOOL_SPECS, ToolEffect, ToolSpec


PROBE = ToolSpec("probe", required=("q",), read_only=True, parallel_safe=True,
                 effect=ToolEffect.READ)
SPECS = {"probe": PROBE}


class ConcurrencyTools:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def execute(self, call: ToolCall) -> str:
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.06)
        with self.lock:
            self.active -= 1
        return f"ok:{call.arguments.get('q')}"

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": [
            {"id": item.call_id, "name": item.name, "status": item.status,
             "output": item.output} for item in results
        ]},)


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ConcurrencyTools.format_tool_results(results)


def _batch_responses(count: int):
    calls = [ToolCall(f"c{i}", "probe", {"q": f"v{i}"}) for i in range(count)]
    history = ({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": call.id, "name": call.name,
                        "arguments": dict(call.arguments)} for call in calls],
    },)
    return [
        ModelResponse(text="", tool_calls=tuple(calls), history_items=history),
        ModelResponse(text="done", history_items=(
            {"role": "assistant", "content": "done"},)),
    ]


class ParallelSchedulingTests(unittest.TestCase):
    def test_list_dir_effect_and_prestart_policy(self) -> None:
        from harness.tools.web_chat.server import WEB_TOOL_SPECS

        spec = WEB_TOOL_SPECS["list_dir"]
        self.assertIs(spec.effect, ToolEffect.READ)
        self.assertIn("filesystem.read", spec.capabilities)
        self.assertTrue(AgentRuntime._can_parallelize(spec))
        self.assertTrue(AgentRuntime._can_prestart(spec))
        for name in ("job", "subagent_start"):
            self.assertTrue(AgentRuntime._can_parallelize(WEB_TOOL_SPECS[name]))
            self.assertFalse(AgentRuntime._can_prestart(WEB_TOOL_SPECS[name]))

    def test_default_parallel_tool_limit_is_at_least_ten(self) -> None:
        runtime = AgentRuntime(
            ScriptedModel(), ConcurrencyTools(), [],
            policy=AllowAllPolicy(), tool_specs=SPECS)
        self.assertGreaterEqual(runtime.max_parallel_tools, 10)

    def test_twelve_parallel_safe_tools_run_at_least_ten_at_once(self) -> None:
        tools = ConcurrencyTools()
        model = ScriptedModel(*_batch_responses(12))
        runtime = AgentRuntime(model, tools, [{"role": "user", "content": "go"}],
                               policy=AllowAllPolicy(), tool_specs=SPECS)
        started = time.monotonic()
        result = runtime.run()
        elapsed = time.monotonic() - started
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertGreaterEqual(tools.peak, 10)
        self.assertLessEqual(tools.peak, 12)
        # 串行 12×0.06=0.72s；并发度 ≥10 时应明显更快。
        self.assertLess(elapsed, 0.55)

    def test_explicit_limit_is_still_honored(self) -> None:
        tools = ConcurrencyTools()
        model = ScriptedModel(*_batch_responses(6))
        runtime = AgentRuntime(model, tools, [{"role": "user", "content": "go"}],
                               policy=AllowAllPolicy(), tool_specs=SPECS,
                               max_parallel_tools=2)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertLessEqual(tools.peak, 2)


class SiblingCancelSemanticsTests(unittest.TestCase):
    def _runtime(self) -> AgentRuntime:
        return AgentRuntime(ScriptedModel(), ConcurrencyTools(), [],
                            policy=AllowAllPolicy(), tool_specs=SPECS)

    def test_unknown_write_failure_cancels_siblings(self) -> None:
        runtime = self._runtime()
        runtime._sibling_cancel = threading.Event()
        spec = ToolSpec("mutate", required=("q",), effect=ToolEffect.WRITE)
        result = ToolResult("c1", "mutate", "", "failed", "boom",
                            side_effect_unknown=True)
        runtime._notify_sibling_failure(spec, result)
        self.assertTrue(runtime._sibling_cancel.is_set())

    def test_write_failure_without_exit_code_cancels_siblings(self) -> None:
        runtime = self._runtime()
        runtime._sibling_cancel = threading.Event()
        spec = ToolSpec("mutate", required=("q",), effect=ToolEffect.WRITE)
        result = ToolResult("c1", "mutate", "", "failed", "interrupted")
        self.assertTrue(tools_module.ToolExecutionMixin._cancels_siblings(spec, result))
        runtime._notify_sibling_failure(spec, result)
        self.assertTrue(runtime._sibling_cancel.is_set())

    def test_known_nonzero_exit_does_not_cancel_siblings(self) -> None:
        runtime = self._runtime()
        runtime._sibling_cancel = threading.Event()
        spec = ToolSpec("mutate", required=("q",), effect=ToolEffect.WRITE)
        result = ToolResult("c1", "mutate", "", "failed", "exit 2", exit_code=2)
        self.assertFalse(tools_module.ToolExecutionMixin._cancels_siblings(spec, result))
        runtime._notify_sibling_failure(spec, result)
        self.assertFalse(runtime._sibling_cancel.is_set())

    def test_parallel_safe_read_failure_never_cancels_siblings(self) -> None:
        spec = PROBE
        result = ToolResult("c1", "probe", "", "failed", "timeout")
        self.assertFalse(tools_module.ToolExecutionMixin._cancels_siblings(spec, result))

    def test_write_file_path_escape_has_clean_exit_and_keeps_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                os.environ, {"TMPDIR": ""}):
            root = Path(tmp) / "ws"
            root.mkdir()
            executor = WebToolExecutor(root)
            result = executor.execute(ToolCall(
                "c1", "write_file",
                {"path": "../escape.txt", "content": "must not be written"}))
            self.assertFalse((root.parent / "escape.txt").exists())
        self.assertEqual(result.status, "failed")
        self.assertIn("path escapes workspace", result.error)
        self.assertEqual(result.exit_code, 2)
        self.assertFalse(result.side_effect_unknown)
        # 路径越界是写入前的确定性拒绝，不得按“副作用未知”取消同批兄弟调用。
        self.assertFalse(tools_module.ToolExecutionMixin._cancels_siblings(
            TOOL_SPECS["write_file"], result))

    def test_bash_timeout_has_deterministic_exit_code_and_keeps_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch(
                "harness.tools.web_chat.tools._run_process",
                return_value=(b"partial", b"", -9, True, False)):
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall(
                "c1", "bash", {"command": "sleep 5", "timeout": 1}))
        self.assertEqual(result.status, "failed")
        self.assertIn("[TIMEOUT 1s]", result.output)
        self.assertEqual(result.error, "timeout after 1s")
        self.assertEqual(result.exit_code, 124)
        self.assertFalse(result.side_effect_unknown)
        # 超时进程树已确认终止，确定性退出码不得触发 A9 同批兄弟取消。
        self.assertFalse(tools_module.ToolExecutionMixin._cancels_siblings(
            TOOL_SPECS["bash"], result))


if __name__ == "__main__":
    unittest.main()