from __future__ import annotations

import unittest

from oi_core.contracts import ModelResponse, RunStatus, ToolCall, ToolHookDecision
from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.policy import (
    AllowAllPolicy, ApprovalGrant, CapabilityPolicy, PolicyRequest,
    arguments_digest,
)
from oi_core.tools import TOOL_SPECS


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": [
            {"id": result.call_id, "name": result.name, "status": result.status,
             "output": result.output} for result in results
        ]},)


class RecordingTools:
    def __init__(self, callback=None):
        self.calls = []
        self.callback = callback

    def execute(self, call):
        self.calls.append(call)
        return self.callback(call) if self.callback else f"result:{call.name}"


def tool_call(call_id, name, **arguments):
    return ToolCall(call_id, name, arguments)


def response(*calls, text=""):
    return ModelResponse(
        text=text,
        tool_calls=tuple(calls),
        history_items=({"role": "assistant", "content": text or "tool calls"},),
    )


class AgentRuntimeToolHookTests(unittest.TestCase):
    def test_before_tool_hook_gets_read_only_snapshot(self):
        model = ScriptedModel(
            response(ToolCall("mcp-1", "mcp", {
                "name": "lookup", "arguments": {"nested": [1]},
            })),
            response(text="done"),
        )
        tools = RecordingTools()
        observed = []

        def before_tool(context):
            observed.append(context)
            with self.assertRaises(TypeError):
                context.arguments["arguments"]["nested"][0] = 2
            return ToolHookDecision(True)

        result = AgentRuntime(model, tools, [], policy=AllowAllPolicy(),
                              hooks=RuntimeHooks(before_tool=before_tool)).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(observed[0].tool_name, "mcp")
        self.assertEqual(observed[0].arguments["arguments"]["nested"], (1,))
        self.assertEqual(tools.calls[0].arguments["arguments"], {"nested": [1]})

    def test_before_tool_hook_can_block_without_running_the_tool(self):
        model = ScriptedModel(
            response(tool_call("read-1", "read_file", path="private.txt")),
            response(text="done"),
        )
        tools = RecordingTools()
        events = []
        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(
                before_tool=lambda _context: ToolHookDecision(False, "manual gate"),
                on_event=events.append,
            ),
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(result.tool_results[0].status, "rejected")
        self.assertEqual(result.tool_results[0].error, "manual gate")
        self.assertEqual(tools.calls, [])
        self.assertTrue(any(event.kind == "tool_hook_blocked" for event in events))

    def test_before_tool_hook_cannot_grant_or_preserve_revoked_capability(self):
        denied_model = ScriptedModel(
            response(tool_call("read-1", "read_file", path="private.txt")),
            response(text="done"),
        )
        denied_tools = RecordingTools()
        denied_hook_calls = []
        denied = AgentRuntime(
            denied_model, denied_tools, [], policy=CapabilityPolicy(frozenset()),
            hooks=RuntimeHooks(before_tool=lambda context: (
                denied_hook_calls.append(context) or ToolHookDecision(True)
            )),
        ).run()
        self.assertEqual(denied.tool_results[0].status, "rejected")
        self.assertEqual(denied_hook_calls, [])
        self.assertEqual(denied_tools.calls, [])

        policy = CapabilityPolicy(frozenset({"filesystem.read"}))
        tools = RecordingTools()
        model = ScriptedModel(
            response(tool_call("read-2", "read_file", path="private.txt")),
            response(text="done"),
        )

        def revoke_in_hook(_context):
            policy.capabilities = frozenset()
            return ToolHookDecision(True)

        revoked = AgentRuntime(
            model, tools, [], policy=policy,
            hooks=RuntimeHooks(before_tool=revoke_in_hook),
        ).run()

        self.assertEqual(revoked.tool_results[0].status, "rejected")
        self.assertEqual(tools.calls, [])

    def test_invalid_and_unapproved_calls_do_not_run_hooks(self):
        call = tool_call("read-1", "read_file", path="manual.txt")
        approval = {"filesystem.read"}
        previous = CapabilityPolicy(set(), approval_required=approval, version="old")
        request = PolicyRequest("session", "run", "", call, TOOL_SPECS[call.name])
        stale = ApprovalGrant.from_decision(call, previous.authorize(request),
                                            approved_by="fixture-reviewer")
        for candidate, policy, expected in (
            (tool_call("read-1", "read_file", path=42), AllowAllPolicy(), "rejected"),
            (call, CapabilityPolicy(set(), approval_required=approval), "approval_required"),
            (call, CapabilityPolicy(set(), approval_required=approval, grants=(stale,),
                                    version="new"), "approval_required"),
        ):
            with self.subTest(expected=expected, policy=policy):
                model = ScriptedModel(response(candidate), response(text="done"))
                tools = RecordingTools()
                observed = []

                def before_tool(context):
                    observed.append(context)
                    return ToolHookDecision(True)

                result = AgentRuntime(model, tools, [], policy=policy,
                                      hooks=RuntimeHooks(before_tool=before_tool)).run()
                self.assertEqual(result.tool_results[0].status, expected)
                self.assertEqual(observed, [])
                self.assertEqual(tools.calls, [])

    def test_mixed_approval_batch_pauses_before_hooks(self):
        read = tool_call("read-1", "read_file", path="manual.txt")
        write = tool_call("write-1", "write_file", path="note.txt", content="fixture",
                          expected_sha256="missing")
        policy = CapabilityPolicy({"filesystem.read"}, approval_required={"filesystem.write"})
        tools = RecordingTools()
        observed = []

        def before_tool(context):
            observed.append(context.call_id)
            return ToolHookDecision(True)

        result = AgentRuntime(
            ScriptedModel(response(read, write)), tools, [], policy=policy,
            hooks=RuntimeHooks(before_tool=before_tool),
        ).run()
        self.assertEqual([item.status for item in result.tool_results], ["blocked", "approval_required"])
        self.assertEqual(observed, [])
        self.assertEqual(tools.calls, [])

    def test_revocation_before_a_sibling_hook_blocks_that_hook(self):
        first = tool_call("first", "read_file", path="manual.txt")
        second = tool_call("second", "read_file", path="glossary.txt")
        policy = CapabilityPolicy({"filesystem.read"})
        tools = RecordingTools()
        observed = []
        events = []

        def before_tool(context):
            observed.append(context.call_id)
            policy.capabilities = frozenset()
            return ToolHookDecision(True)

        result = AgentRuntime(
            ScriptedModel(response(first, second), response(text="done")),
            tools, [], policy=policy,
            hooks=RuntimeHooks(before_tool=before_tool, on_event=events.append),
        ).run()
        self.assertEqual([item.status for item in result.tool_results], ["rejected", "rejected"])
        self.assertEqual(observed, ["first"])
        self.assertEqual(tools.calls, [])
        self.assertTrue(any(event.kind == "tool_hook_authorization_rechecked"
                            and event.payload.get("call_id") == second.id
                            and event.payload.get("action") == "deny" for event in events))

    def test_before_tool_hook_exception_fails_closed(self):
        model = ScriptedModel(
            response(tool_call("read-1", "read_file", path="private.txt")),
            response(text="done"),
        )
        tools = RecordingTools()

        def fail_before_tool(_context):
            raise RuntimeError("hook unavailable")

        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_tool=fail_before_tool),
        ).run()

        self.assertEqual(result.tool_results[0].status, "not_started")
        self.assertIn("hook unavailable", result.tool_results[0].error)
        self.assertEqual(tools.calls, [])

    def test_before_tool_hook_rejects_unstructured_return(self):
        model = ScriptedModel(
            response(tool_call("read-1", "read_file", path="private.txt")),
            response(text="done"),
        )
        tools = RecordingTools()
        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_tool=lambda _context: None),
        ).run()

        self.assertEqual(result.tool_results[0].status, "not_started")
        self.assertIn("ToolHookDecision", result.tool_results[0].error)
        self.assertEqual(tools.calls, [])

    def test_after_tool_hook_failure_does_not_hide_tool_result(self):
        model = ScriptedModel(
            response(tool_call("read-1", "read_file", path="file.txt")),
            response(text="done"),
        )
        tools = RecordingTools(lambda _call: "read result")
        events = []

        def after_tool(_context, tool_result):
            self.assertEqual(tool_result.output, "read result")
            raise RuntimeError("observer unavailable")

        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(after_tool=after_tool, on_event=events.append),
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(result.tool_results[0].status, "completed")
        self.assertEqual(len(tools.calls), 1)
        self.assertTrue(any(event.kind == "tool_hook_error" and
                            event.payload.get("phase") == "after_tool" for event in events))

    def test_before_tool_hook_replacement_is_rechecked_before_execution(self):
        model = ScriptedModel(
            response(tool_call("read-1", "read_file", path="private.txt")),
            response(text="done"),
        )
        tools = RecordingTools()

        def before_tool(_context):
            return ToolHookDecision(True, arguments={"path": "public.txt"})

        result = AgentRuntime(
            model, tools, [], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_tool=before_tool),
        ).run()

        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(tools.calls[0].arguments["path"], "public.txt")

        rejected = AgentRuntime(
            ScriptedModel(response(tool_call("read-2", "read_file", path="private.txt")),
                          response(text="done")),
            RecordingTools(), [], policy=AllowAllPolicy(),
            hooks=RuntimeHooks(before_tool=lambda _context: ToolHookDecision(
                True, arguments={})),
        ).run()
        self.assertEqual(rejected.tool_results[0].status, "rejected")
        self.assertEqual(rejected.tool_results[0].name, "read_file")

    def test_hook_replacement_is_normalized_before_reauthorization_and_execution(self):
        class RecordingPolicy(AllowAllPolicy):
            def __init__(self):
                super().__init__()
                self.authorized = []

            def authorize(self, request):
                self.authorized.append((dict(request.call.arguments),
                                        arguments_digest(request.call)))
                return super().authorize(request)

        policy = RecordingPolicy()
        tools = RecordingTools()
        hook_arguments = []

        def before_tool(context):
            hook_arguments.append(context.arguments)
            return ToolHookDecision(True, arguments={
                "commands": '[{"command":"hook command","timeout":1.5}]',
                "max_parallel": 2,
            })

        result = AgentRuntime(
            ScriptedModel(
                response(ToolCall("batch", "bash_batch", {
                    "commands": '{"command":"model command","timeout":1.5}',
                    "max_parallel": 4,
                })),
                response(text="done"),
            ),
            tools, [], policy=policy,
            hooks=RuntimeHooks(before_tool=before_tool),
        ).run()

        assert result.tool_results[0].status == "completed"
        assert hook_arguments[0]["commands"] == ({
            "command": "model command", "timeout": 1.5,
        },)
        expected = {"commands": [{"command": "hook command", "timeout": 1.5}],
                    "max_parallel": 2}
        original = {"commands": [{"command": "model command", "timeout": 1.5}],
                    "max_parallel": 4}
        assert [item[0] for item in policy.authorized] == [
            original, original, expected, expected,
        ]
        assert all(digest == arguments_digest(
            ToolCall("batch", "bash_batch", arguments))
            for arguments, digest in policy.authorized)
        assert dict(tools.calls[0].arguments) == expected
        assert policy.authorized[-1][1] == arguments_digest(tools.calls[0])


if __name__ == "__main__":
    unittest.main()
