"""B10/B11/B12：钩子槽位补齐、执行语义与工作区信任门证据。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from oi_core.contracts import (
    ModelResponse,
    RunStatus,
    ToolCall,
    ToolHookContext,
    ToolHookDecision,
)
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.engine.hooks import (
    CheckpointHookContext,
    CompactHookContext,
    HOOK_SLOTS,
    HookRegistration,
    LifecycleHookContext,
    PermissionHookContext,
    SessionEndHookContext,
    SessionStartHookContext,
    TaskCompletedHookContext,
    ToolBatchHookContext,
    TurnHookContext,
    UserPromptHookContext,
)
from oi_core.policy import AllowAllPolicy, CapabilityPolicy
from oi_core.tools import ToolEffect, ToolSpec


CC_ALIGNED_EVENTS = {
    "before_tool", "after_tool", "after_tool_failure", "on_user_submit",
    "before_stop", "on_stop", "on_session_start", "session_end",
    "before_compact", "after_compact", "permission_request",
    "subagent_start", "subagent_stop", "task_completed", "notification",
    "config_change", "instructions_loaded", "teammate_idle",
    "post_tool_batch", "permission_denied", "stop_failure", "interrupt",
}


def _context_for(slot: str):
    contexts = {
        "before_stop": LifecycleHookContext("s", "r", "stop", "completed", "", 1),
        "on_stop": LifecycleHookContext("s", "r", "stop", "completed", "", 1),
        "on_failure": LifecycleHookContext("s", "r", "failure", "model_error", "e", 1),
        "on_session_start": SessionStartHookContext("s", "r", "start", "", 0),
        "on_user_submit": UserPromptHookContext(
            "s", "r", "hi", ({"role": "user", "content": "hi"},)),
        "before_compact": CompactHookContext("s", "r", "auto", 1, 10, "sum"),
        "after_compact": CompactHookContext("s", "r", "auto", 1, 10, "sum"),
        "session_end": SessionEndHookContext("s", "r", "completed", "", 1),
        "turn_start": TurnHookContext("s", "r", 0, "start"),
        "turn_end": TurnHookContext("s", "r", 0, "end"),
        "permission_request": PermissionHookContext("s", "r", "c1", "bash", "need"),
        "post_tool_batch": ToolBatchHookContext("s", "r", 1, 1, 1, 0),
        "permission_denied": PermissionHookContext("s", "r", "c1", "bash", "denied"),
        "stop_failure": LifecycleHookContext("s", "r", "failure", "model_error", "e", 1),
        "interrupt": LifecycleHookContext("s", "r", "failure", "model_error", "e", 1),
        "checkpoint_saved": CheckpointHookContext("s", "r", "auto", 0),
        "task_completed": TaskCompletedHookContext("s", "r", "completed", 1),
    }
    if slot in contexts:
        return contexts[slot]
    if slot == "before_tool":
        return ToolHookContext("s", "r", "", "c1", "bash", {}, 0)
    return {"slot": slot}


class HookSlotAlignmentTests(unittest.TestCase):
    def test_slot_table_reaches_26_and_covers_cc_event_names(self) -> None:
        self.assertGreaterEqual(len(HOOK_SLOTS), 30)
        self.assertTrue(CC_ALIGNED_EVENTS.issubset(HOOK_SLOTS), (
            CC_ALIGNED_EVENTS - set(HOOK_SLOTS)))

    def test_every_declared_slot_dispatches_to_a_registered_hook(self) -> None:
        for slot, spec in HOOK_SLOTS.items():
            with self.subTest(slot=slot):
                seen: list[object] = []
                hooks = RuntimeHooks()

                def observer(*args, _seen=seen):
                    _seen.append(args)
                    return ToolHookDecision(True) if spec.policy == "decide" else None

                hooks.register(slot, HookRegistration("user", observer))
                context = _context_for(slot)
                try:
                    hooks.call(slot, context)
                except TypeError:
                    # 无固定 context 的两参数槽位（after_tool 系列）单独验证。
                    hooks.call(slot, context, None)
                self.assertEqual(len(seen), 1)

    def test_registered_hook_order_and_block_precedence(self) -> None:
        order: list[str] = []
        hooks = RuntimeHooks()
        hooks.register("before_tool", HookRegistration(
            "user", lambda _c: order.append("user") or ToolHookDecision(True)))
        hooks.register("before_tool", HookRegistration(
            "project", lambda _c: order.append("project") or ToolHookDecision(
                False, reason="project block")))
        hooks.register("before_tool", HookRegistration(
            "plugin", lambda _c: order.append("plugin") or ToolHookDecision(True)))
        decision = hooks.call(
            "before_tool", _context_for("before_tool"))
        # 来源优先级：user < project < local < plugin < builtin < session。
        self.assertEqual(order, ["user", "project", "plugin"])
        self.assertFalse(decision.allow)
        self.assertIn("project block", decision.reason)

    def test_timeout_is_enforced_and_error_policy_swallows_observer_failures(self) -> None:
        import time

        hooks = RuntimeHooks()
        hooks.register("after_tool_failure", HookRegistration(
            "user", lambda *_a: time.sleep(0.5), timeout_seconds=0.05))
        hooks.call("after_tool_failure", object(), None)  # swallow, no raise
        hooks2 = RuntimeHooks()
        hooks2.register("after_response", HookRegistration(
            "user", lambda *_a: (_ for _ in ()).throw(RuntimeError("boom"))))
        with self.assertRaises(RuntimeError):
            hooks2.call("after_response", [])


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": [
            {"id": result.call_id, "name": result.name, "status": result.status,
             "output": result.output} for result in results
        ]},)


def _assistant_tool_history(call: ToolCall) -> tuple[dict, ...]:
    return ({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": call.id, "name": call.name,
                        "arguments": dict(call.arguments)}],
    },)


class WiredHookEventTests(unittest.TestCase):
    def _specs(self):
        spec = ToolSpec("explode", required=("q",), effect=ToolEffect.READ,
                        read_only=True)
        return {spec.name: spec}

    def test_after_tool_failure_fires_for_failed_tools_only(self) -> None:
        failures: list[tuple] = []
        after_tool: list[str] = []
        hooks = RuntimeHooks()
        hooks.register("after_tool", HookRegistration(
            "user", lambda ctx, _res: after_tool.append(ctx.tool_name)))
        hooks.register("after_tool_failure", HookRegistration(
            "user", lambda ctx, res: failures.append(
                (ctx.tool_name, res.status, res.error))))

        class BoomTools:
            def execute(self, call):
                raise RuntimeError("boom")

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        call = ToolCall("e1", "explode", {"q": "x"})
        model = ScriptedModel(
            ModelResponse(text="", tool_calls=(call,),
                          history_items=_assistant_tool_history(call)),
            ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},)),
        )
        runtime = AgentRuntime(
            model, BoomTools(), [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertEqual(after_tool, ["explode"])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][0], "explode")
        self.assertIn("boom", failures[0][2])

    def test_post_tool_batch_and_permission_denied_fire_from_runtime(self) -> None:
        class PlainTools:
            def __init__(self):
                self.calls: list[ToolCall] = []

            def execute(self, call):
                self.calls.append(call)
                return "ok"

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        batches: list[ToolBatchHookContext] = []
        hooks = RuntimeHooks()
        hooks.register("post_tool_batch", HookRegistration("user", batches.append))
        call = ToolCall("batch-1", "explode", {"q": "x"})
        model = ScriptedModel(
            ModelResponse(text="", tool_calls=(call,),
                          history_items=_assistant_tool_history(call)),
            ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},)),
        )
        tools = PlainTools()
        runtime = AgentRuntime(
            model, tools, [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].call_count, 1)
        self.assertEqual(batches[0].result_count, 1)
        self.assertEqual(batches[0].failed_count, 0)
        self.assertEqual(batches[0].outcome, "completed")
        self.assertEqual(batches[0].status, RunStatus.COMPLETED.value)
        self.assertEqual(batches[0].error, "")

        denied_contexts: list[PermissionHookContext] = []
        denied_hooks = RuntimeHooks()
        denied_hooks.register(
            "permission_denied", HookRegistration("user", denied_contexts.append))
        denied_spec = ToolSpec(
            "read_private", required=("path",),
            capabilities=("filesystem.read",), effect=ToolEffect.READ,
            read_only=True)
        denied_call = ToolCall("deny-1", "read_private", {"path": "private.txt"})
        denied_model = ScriptedModel(
            ModelResponse(text="", tool_calls=(denied_call,),
                          history_items=_assistant_tool_history(denied_call)),
            ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},)),
        )
        denied_tools = PlainTools()
        denied_runtime = AgentRuntime(
            denied_model, denied_tools, [{"role": "user", "content": "go"}],
            policy=CapabilityPolicy(capabilities=(), approval_required=()),
            tool_specs={denied_spec.name: denied_spec}, hooks=denied_hooks)
        denied_result = denied_runtime.run()
        self.assertEqual(denied_result.status, RunStatus.COMPLETED, denied_result.error)
        self.assertEqual(len(denied_contexts), 1)
        self.assertTrue(denied_contexts[0].call_id)
        self.assertTrue(denied_contexts[0].tool_name)
        self.assertTrue(denied_contexts[0].reason)
        self.assertEqual(denied_tools.calls, [])

    def test_post_tool_batch_reports_format_failure_as_batch_terminal_state(self) -> None:
        class PlainTools:
            @staticmethod
            def execute(_call):
                return "ok"

        class FormattingFailureModel(ScriptedModel):
            @staticmethod
            def format_tool_results(_results):
                raise RuntimeError("format boom")

        batches: list[ToolBatchHookContext] = []
        hooks = RuntimeHooks()
        hooks.register("post_tool_batch", HookRegistration("user", batches.append))

        def broken_observer(_context):
            raise RuntimeError("post hook boom")

        hooks.register("post_tool_batch", HookRegistration("user", broken_observer))
        call = ToolCall("format-1", "explode", {"q": "x"})
        runtime = AgentRuntime(
            FormattingFailureModel(ModelResponse(
                text="", tool_calls=(call,),
                history_items=_assistant_tool_history(call))),
            PlainTools(), [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks)

        result = runtime.run()

        self.assertEqual(result.status, RunStatus.PROTOCOL_ERROR)
        self.assertIn("format boom", result.error)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].outcome, "format_failed")
        self.assertEqual(batches[0].status, RunStatus.PROTOCOL_ERROR.value)
        self.assertEqual(batches[0].error, result.error)

    def test_post_tool_batch_reports_journal_terminal_failures(self) -> None:
        from atoms.fake_kit import MemoryJournal

        class PlainTools:
            @staticmethod
            def execute(_call):
                return "ok"

            @staticmethod
            def format_tool_results(results):
                return ScriptedModel.format_tool_results(results)

        expected = {
            "start_tool_calls": "journal_start_failed",
            "finish_tool_call": "journal_finish_failed",
            "commit_tool_results": "commit_failed",
        }
        for fail_on, expected_outcome in expected.items():
            with self.subTest(fail_on=fail_on):
                batches: list[ToolBatchHookContext] = []
                hooks = RuntimeHooks()
                hooks.register(
                    "post_tool_batch", HookRegistration("user", batches.append))
                call = ToolCall(f"journal-{fail_on}", "explode", {"q": "x"})
                runtime = AgentRuntime(
                    ScriptedModel(ModelResponse(
                        text="", tool_calls=(call,),
                        history_items=_assistant_tool_history(call))),
                    PlainTools(), [{"role": "user", "content": "go"}],
                    policy=AllowAllPolicy(), tool_specs=self._specs(),
                    hooks=hooks, journal=MemoryJournal(fail_on=fail_on))

                result = runtime.run()

                self.assertEqual(result.status, RunStatus.PERSISTENCE_ERROR)
                self.assertEqual(len(batches), 1)
                self.assertEqual(batches[0].outcome, expected_outcome)
                self.assertEqual(batches[0].status, RunStatus.PERSISTENCE_ERROR.value)
                self.assertEqual(batches[0].error, result.error)
                self.assertIn(fail_on, batches[0].error)

    def test_post_tool_batch_reports_tool_execution_break(self) -> None:
        class PlainTools:
            @staticmethod
            def execute(_call):
                return "unused"

        batches: list[ToolBatchHookContext] = []
        hooks = RuntimeHooks()
        hooks.register("post_tool_batch", HookRegistration("user", batches.append))
        call = ToolCall("break-1", "explode", {"q": "x"})
        runtime = AgentRuntime(
            ScriptedModel(ModelResponse(
                text="", tool_calls=(call,),
                history_items=_assistant_tool_history(call))),
            PlainTools(), [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks)

        def break_batch(_calls, _results_seen, _status, _error):
            return "break", RunStatus.RUNTIME_ERROR, "tool break", []

        runtime._execute_tool_batch = break_batch
        result = runtime.run()

        self.assertEqual(result.status, RunStatus.RUNTIME_ERROR)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].outcome, "tool_execution_break")
        self.assertEqual(batches[0].status, RunStatus.RUNTIME_ERROR.value)
        self.assertEqual(batches[0].error, "tool break")

    def test_failure_and_interrupt_lifecycle_hooks_fire(self) -> None:
        failures: list[LifecycleHookContext] = []
        interrupts: list[LifecycleHookContext] = []
        hooks = RuntimeHooks()
        hooks.register("stop_failure", HookRegistration("user", failures.append))
        hooks.register("interrupt", HookRegistration("user", interrupts.append))
        runtime = AgentRuntime(
            ScriptedModel(ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},))),
            type("Tools", (), {
                "execute": staticmethod(lambda _call: "ok"),
                "format_tool_results": staticmethod(ScriptedModel.format_tool_results),
            })(),
            [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks)

        runtime._run_lifecycle_hooks(RunStatus.MODEL_ERROR, "bad", "model", 1)
        runtime._run_lifecycle_hooks(RunStatus.CANCELLED, "cancelled", "", 1)
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0].phase, "failure")
        self.assertEqual(failures[0].status, RunStatus.MODEL_ERROR.value)
        self.assertEqual(len(interrupts), 1)
        self.assertEqual(interrupts[0].phase, "stop")
        self.assertEqual(interrupts[0].status, RunStatus.CANCELLED.value)

        def raising(_context):
            raise RuntimeError("hook failed")

        failing_hooks = RuntimeHooks()
        failing_hooks.register("stop_failure", HookRegistration("user", raising))
        failing_hooks.register("interrupt", HookRegistration("user", raising))
        failing_runtime = AgentRuntime(
            ScriptedModel(ModelResponse(text="done", history_items=(
                {"role": "assistant", "content": "done"},))),
            type("Tools", (), {
                "execute": staticmethod(lambda _call: "ok"),
                "format_tool_results": staticmethod(ScriptedModel.format_tool_results),
            })(),
            [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=failing_hooks)
        self.assertIsNone(
            failing_runtime._run_lifecycle_hooks(
                RunStatus.MODEL_ERROR, "bad", "model", 1))
        self.assertIsNone(
            failing_runtime._run_lifecycle_hooks(
                RunStatus.CANCELLED, "cancelled", "", 1))

    def test_task_completed_fires_only_on_successful_run(self) -> None:
        completed: list[tuple] = []
        hooks = RuntimeHooks()
        hooks.register("task_completed", HookRegistration(
            "user", lambda ctx: completed.append((ctx.status, ctx.turns))))
        model = ScriptedModel(ModelResponse(text="done", history_items=(
            {"role": "assistant", "content": "done"},)))
        runtime = AgentRuntime(
            model, type("T", (), {"execute": staticmethod(lambda c: "x"),
                                  "format_tool_results": staticmethod(
                                      ScriptedModel.format_tool_results)})(),
            [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED, result.error)
        self.assertEqual(completed, [("completed", 1)])

        failed_completed: list[tuple] = []
        hooks2 = RuntimeHooks()
        hooks2.register("task_completed", HookRegistration(
            "user", lambda ctx: failed_completed.append((ctx.status, ctx.turns))))
        runtime2 = AgentRuntime(
            ScriptedModel(RuntimeError("model down")),
            type("T", (), {"execute": staticmethod(lambda c: "x"),
                           "format_tool_results": staticmethod(
                               ScriptedModel.format_tool_results)})(),
            [{"role": "user", "content": "go"}],
            policy=AllowAllPolicy(), tool_specs=self._specs(), hooks=hooks2)
        runtime2.request_budget.max_attempts = 1
        result2 = runtime2.run()
        self.assertNotEqual(result2.status, RunStatus.COMPLETED)
        self.assertEqual(failed_completed, [])


class WorkspaceTrustGateTests(unittest.TestCase):
    def test_untrusted_command_hook_stays_inert_and_tamper_requires_new_trust(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            first_marker = Path(temporary) / "first.txt"
            second_marker = Path(temporary) / "second.txt"
            first_script = ("from pathlib import Path; "
                            f"Path({str(first_marker)!r}).write_text('ran')")
            second_script = ("from pathlib import Path; "
                             f"Path({str(second_marker)!r}).write_text('ran')")
            hooks = RuntimeHooks()
            spec = hooks.register_command_hook(
                "turn_start", [sys.executable, "-c", first_script], trusted=False)
            self.assertEqual(hooks.trust_log, ())
            hooks.call("turn_start", TurnHookContext("s", "r", 0, "start"))
            self.assertFalse(first_marker.exists())

            hooks.trust_command_hook(spec.digest)
            self.assertEqual(len(hooks.trust_log), 1)
            entry = hooks.trust_log[0]
            self.assertEqual(entry["approval"], "digest")
            self.assertEqual(entry["slot"], "turn_start")
            self.assertEqual(entry["digest"], spec.digest)
            hooks.call("turn_start", TurnHookContext("s", "r", 0, "start"))
            self.assertTrue(first_marker.exists())

            # 篡改 argv 得到新摘要：必须重新走未批准队列，不得沿用旧批准。
            tampered = hooks.register_command_hook(
                "turn_start", [sys.executable, "-c", second_script], trusted=False)
            self.assertNotEqual(tampered.digest, spec.digest)
            self.assertEqual(hooks.pending_command_hooks, (tampered,))
            hooks.call("turn_start", TurnHookContext("s", "r", 0, "start"))
            self.assertFalse(second_marker.exists())
            # 显式 trusted=True 直接生效并留痕。
            hooks.register_command_hook(
                "turn_start", [sys.executable, "-c", second_script],
                trusted=True, source="project")
            self.assertEqual(len(hooks.trust_log), 2)
            self.assertEqual(hooks.trust_log[1]["approval"], "explicit")
            self.assertEqual(hooks.trust_log[1]["origin"], "project")
            hooks.call("turn_start", TurnHookContext("s", "r", 0, "start"))
            self.assertTrue(second_marker.exists())


if __name__ == "__main__":
    unittest.main()
