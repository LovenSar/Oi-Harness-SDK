"""A5 工具协议补充：每工具渲染方法 + 工具执行后的上下文修正。"""
from __future__ import annotations

import unittest
from typing import Any, Mapping, Sequence

from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolResult
from oi_core.engine import AgentRuntime
from oi_core.policy import AllowAllPolicy
from oi_core.tools import (
    TOOL_SPECS,
    ToolContextPatch,
    ToolPresentation,
    default_presentation,
)
from oi_core.tools import ToolEffect, ToolSpec


REMEMBER = ToolSpec("remember", required=("note",), read_only=True,
                    parallel_safe=True, effect=ToolEffect.READ)
SPECS = {REMEMBER.name: REMEMBER}


def _history(call: ToolCall) -> tuple[dict[str, Any], ...]:
    return ({"role": "assistant", "content": "",
             "tool_calls": [{"id": call.id, "name": call.name,
                             "arguments": dict(call.arguments)}]},)


class _Tools:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, call: ToolCall) -> str:
        self.executed.append(call.name)
        return "remembered"

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return ({"role": "user", "content": [
            {"id": r.call_id, "name": r.name, "status": r.status,
             "output": r.output} for r in results]},)


class _Model:
    def __init__(self) -> None:
        self.turn = 0
        self.second_turn_messages: list[dict[str, Any]] = []

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self.complete_with_context(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              ctx: Any = None) -> ModelResponse:
        self.turn += 1
        if self.turn == 1:
            call = ToolCall("call-1", "remember", {"note": "x"})
            return ModelResponse(text="call", tool_calls=(call,),
                                 history_items=_history(call),
                                 finish_reason="tool_calls")
        self.second_turn_messages = [dict(m) for m in messages]
        return ModelResponse(text="done", history_items=(
            {"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return _Tools.format_tool_results(results)


class RenderingTests(unittest.TestCase):
    def test_every_builtin_tool_has_a_render_method(self) -> None:
        presentation = default_presentation()
        for name in TOOL_SPECS:
            self.assertTrue(presentation.has_renderer(name), f"{name} missing renderer")

    def test_builtin_render_call_and_result_summaries(self) -> None:
        presentation = default_presentation()
        bash_call = ToolCall("c1", "bash", {"command": "echo hi"})
        self.assertEqual(presentation.render_call(bash_call), "$ echo hi")
        ok = ToolResult("c1", "bash", "hi\nsecond line", status="success",
                        exit_code=0)
        self.assertEqual(presentation.render_result(bash_call, ok),
                         "bash ok (exit 0): hi")
        failed = ToolResult("c2", "bash", "", status="failed", error="boom")
        self.assertEqual(presentation.render_result(bash_call, failed),
                         "bash failed: boom")

        write_call = ToolCall("c3", "write_file",
                              {"path": "a.txt", "content": "12345"})
        self.assertEqual(presentation.render_call(write_call),
                         "Write a.txt (5 chars)")
        write_result = ToolResult("c3", "write_file", "written")
        self.assertEqual(presentation.render_result(write_call, write_result),
                         "write_file ok: a.txt")
        read_call = ToolCall("c4", "read_file", {"path": "b.py"})
        self.assertEqual(presentation.render_call(read_call), "Read b.py")
        files_call = ToolCall("c5", "read_files", {"paths": ["a", "b", "c"]})
        self.assertEqual(presentation.render_call(files_call), "Read 3 file(s)")

    def test_custom_tool_renderer_and_error_isolation(self) -> None:
        presentation = ToolPresentation()

        def render_call(call: Any) -> str:
            return f"custom:{call.arguments.get('note')}"

        def render_result(call: Any, result: Any) -> str:
            return f"done:{result.output}"

        presentation.register_tool("remember", render_call=render_call,
                                   render_result=render_result)
        call = ToolCall("c1", "remember", {"note": "n1"})
        result = ToolResult("c1", "remember", "stored")
        self.assertEqual(presentation.render_call(call), "custom:n1")
        self.assertEqual(presentation.render_result(call, result), "done:stored")
        self.assertEqual(presentation.render(call, result), "done:stored")

        @presentation.renderer("single")
        def single(call: Any, result: Any) -> str:
            return "call-view" if result is None else f"result-view:{result.output}"

        s_call = ToolCall("c2", "single", {})
        self.assertEqual(presentation.render_call(s_call), "call-view")
        self.assertEqual(presentation.render_result(
            s_call, ToolResult("c2", "single", "x")), "result-view:x")

        def broken(call: Any) -> str:
            raise RuntimeError("render failed")

        presentation.register_call_renderer("broken", broken)
        self.assertIn("render error", presentation.render_call(
            ToolCall("c3", "broken", {})))
        self.assertEqual(presentation.render_call(ToolCall("c4", "unknown", {"a": 1})),
                         'unknown({"a": 1})')
        with self.assertRaises(ValueError):
            presentation.register_tool("", render_call=render_call)
        with self.assertRaises(ValueError):
            presentation.register_tool("x", render=lambda c, r: "", render_call=render_call)


class ContextModifierTests(unittest.TestCase):
    def test_patch_validation_and_merge(self) -> None:
        patch = ToolContextPatch.coerce({"append_messages": [
            {"role": "user", "content": "note"}], "state": {"cwd": "/a"}})
        self.assertEqual(len(patch.append_messages), 1)
        self.assertEqual(patch.state, {"cwd": "/a"})
        merged = patch.merge(ToolContextPatch(state={"cwd": "/b", "x": 1}))
        self.assertEqual(merged.state, {"cwd": "/b", "x": 1})
        self.assertEqual(len(merged.append_messages), 1)
        self.assertIsNone(ToolContextPatch.coerce(None).append_messages or None)
        self.assertEqual(ToolContextPatch.coerce(None), ToolContextPatch())
        with self.assertRaises(TypeError):
            ToolContextPatch.coerce({"unknown": 1})
        with self.assertRaises(TypeError):
            ToolContextPatch(append_messages=["not-a-mapping"])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            ToolContextPatch(state=["not-a-mapping"])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ToolContextPatch(append_messages={"role": "user"})  # type: ignore[arg-type]

    def test_modifier_composition_order_and_error_isolation(self) -> None:
        presentation = ToolPresentation()
        calls: list[str] = []

        def global_one(state: Any, call: Any, result: Any) -> dict[str, Any]:
            calls.append(f"g1:{state['base']}:{state.get('step', 0)}")
            return {"append_messages": [{"role": "user", "content": "g1"}],
                    "state": {"step": state.get("step", 0) + 1}}

        def tool_one(state: Any, call: Any, result: Any) -> ToolContextPatch:
            calls.append("tool")
            return ToolContextPatch(state={"tool": call.name})

        def broken(state: Any, call: Any, result: Any) -> Any:
            raise ValueError("modifier exploded")

        presentation.add_context_modifier(global_one)
        presentation.add_context_modifier(tool_one, tool="remember")
        presentation.add_context_modifier(broken, tool="remember")
        self.assertTrue(presentation.has_context_modifiers())
        self.assertTrue(presentation.has_context_modifiers("remember"))
        self.assertTrue(presentation.has_context_modifiers("other"))
        scoped = ToolPresentation()
        scoped.add_context_modifier(tool_one, tool="remember")
        self.assertTrue(scoped.has_context_modifiers("remember"))
        self.assertFalse(scoped.has_context_modifiers("other"))
        call = ToolCall("c1", "remember", {"note": "x"})
        result = ToolResult("c1", "remember", "ok")
        outcome = presentation.apply_context_modifiers({"base": 7}, call, result)
        self.assertEqual(calls, ["g1:7:0", "tool"])
        self.assertEqual(outcome.applied, 2)
        self.assertEqual(len(outcome.errors), 1)
        self.assertIn("ValueError", outcome.errors[0])
        self.assertEqual([m["content"] for m in outcome.patch.append_messages],
                         ["g1"])
        self.assertEqual(outcome.patch.state, {"step": 1, "tool": "remember"})

    def test_runtime_applies_context_modifier_and_renders_tool(self) -> None:
        presentation = default_presentation()
        presentation.register_tool(
            "remember",
            render_call=lambda call: f"Remember {call.arguments.get('note')}",
            render_result=lambda call, result: f"Remembered: {result.output}")
        seen_views: list[dict[str, Any]] = []

        def modifier(state: Any, call: Any, result: Any) -> dict[str, Any]:
            seen_views.append(dict(state))
            return {
                "append_messages": [{"role": "user",
                                     "content": "[tool-context] remembered"}],
                "state": {"last_tool": call.name, "notes": ["x"]},
            }

        presentation.add_context_modifier(modifier, tool="remember")
        model, tools = _Model(), _Tools()
        events: list[Any] = []
        runtime = AgentRuntime(
            model, tools, [{"role": "user", "content": "start"}],
            policy=AllowAllPolicy(), tool_specs=SPECS,
            max_parallel_tools=2, tool_presentation=presentation)
        runtime._deliver_hook = lambda event: events.append(event)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(tools.executed, ["remember"])
        self.assertEqual(len(seen_views), 1)
        self.assertEqual(seen_views[0]["session_id"], runtime.session_id)
        self.assertEqual(seen_views[0]["run_id"], runtime.run_id)
        self.assertEqual(runtime.tool_context_state["last_tool"], "remember")
        self.assertEqual(runtime.tool_context_state["notes"], ["x"])
        contents = [m.get("content") for m in model.second_turn_messages]
        self.assertIn("[tool-context] remembered", contents)
        modified = [e for e in events if e.kind == "tool_context_modified"]
        self.assertEqual(len(modified), 1)
        self.assertEqual(modified[0].payload["appended"], 1)
        self.assertEqual(modified[0].payload["state_keys"], ["last_tool", "notes"])

        call = ToolCall("c9", "remember", {"note": "abc"})
        self.assertEqual(runtime.render_tool_call(call), "Remember abc")
        self.assertEqual(runtime.render_tool_result(
            call, ToolResult("c9", "remember", "saved")), "Remembered: saved")

    def test_modifier_failure_does_not_stop_run(self) -> None:
        presentation = ToolPresentation()
        presentation.add_context_modifier(
            lambda state, call, result: (_ for _ in ()).throw(RuntimeError("bad")),
            tool="remember")
        events: list[Any] = []
        model, tools = _Model(), _Tools()
        runtime = AgentRuntime(
            model, tools, [{"role": "user", "content": "start"}],
            policy=AllowAllPolicy(), tool_specs=SPECS,
            max_parallel_tools=2, tool_presentation=presentation)
        runtime._deliver_hook = lambda event: events.append(event)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(tools.executed, ["remember"])
        errors = [e for e in events if e.kind == "tool_context_modifier_error"]
        self.assertEqual(len(errors), 1)
        self.assertIn("RuntimeError", errors[0].payload["error"])
        self.assertFalse(any(m.get("content") == "[tool-context] remembered"
                             for m in model.second_turn_messages))


if __name__ == "__main__":
    unittest.main()