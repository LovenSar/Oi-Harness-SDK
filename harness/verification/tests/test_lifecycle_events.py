"""B1：SessionStart / UserPromptSubmit / PreCompact / PostCompact。"""
from __future__ import annotations

import json
import unittest

from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import AllowAllPolicy


def _done(text="done"):
    return ModelResponse(
        text=text,
        history_items=({"role": "assistant", "content": text},),
    )


class _Model:
    output_token_limit = 80

    def __init__(self, *responses):
        self.responses = list(responses)

    def complete(self, _messages):
        return self.responses.pop(0)

    @staticmethod
    def estimate_request_tokens(messages, max_output_tokens=0):
        encoded = json.dumps(list(messages), ensure_ascii=False).encode("utf-8")
        return len(encoded) + 16 + max_output_tokens

    def complete_with_context(self, _messages, _context):
        return self.responses.pop(0)


class _Tools:
    def execute(self, _call):
        return "ok"


class LifecycleEventTests(unittest.TestCase):
    def test_default_hooks_do_not_change_a_run(self):
        result = AgentRuntime(
            _Model(_done()), _Tools(), [{"role": "user", "content": "hello"}],
            policy=AllowAllPolicy(),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)

    def test_session_and_user_prompt_fire_once(self):
        seen = {"start": [], "user": []}

        def on_session_start(context):
            seen["start"].append(context)

        def on_user_submit(context):
            seen["user"].append(context)

        result = AgentRuntime(
            _Model(_done()), _Tools(), [{"role": "user", "content": "solve the task"}],
            policy=AllowAllPolicy(),
            hooks=RuntimeHooks(on_session_start=on_session_start, on_user_submit=on_user_submit),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(len(seen["start"]), 1)
        self.assertEqual(seen["start"][0].source, "startup")
        self.assertEqual(len(seen["user"]), 1)
        self.assertEqual(seen["user"][0].text, "solve the task")
        self.assertEqual(seen["user"][0].messages[0]["content"], "solve the task")

    def test_compact_hooks_follow_compaction(self):
        seen = {"before": [], "after": []}

        def before_compact(context):
            seen["before"].append(context.trigger)

        def after_compact(context):
            seen["after"].append(context.trigger)

        messages = [
            {"role": "system", "content": "Keep the active task and constraints."},
            {"role": "user", "content": "Initial task: retain the original objective."},
        ]
        messages.extend(
            {"role": "user" if index % 2 == 0 else "assistant",
             "content": f"history-{index}: " + ("context " * 24)}
            for index in range(40))
        messages.append({"role": "user", "content": "Keep this newest instruction."})
        hooks = RuntimeHooks(before_compact=before_compact, after_compact=after_compact)
        result = AgentRuntime(
            _Model(_done()), _Tools(), messages, policy=AllowAllPolicy(),
            context_window_tokens=5000, hooks=hooks,
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(len(seen["before"]), 1)
        self.assertEqual(len(seen["after"]), 1)

        quiet = {"before": [], "after": []}
        AgentRuntime(
            _Model(_done()), _Tools(), [{"role": "user", "content": "short"}],
            policy=AllowAllPolicy(),
            hooks=RuntimeHooks(
                before_compact=lambda context: quiet["before"].append(context),
                after_compact=lambda context: quiet["after"].append(context),
            ),
        ).run()
        self.assertEqual(quiet["after"], [])

    def test_hook_error_is_recorded_and_run_completes(self):
        events = []

        def on_session_start(_context):
            raise RuntimeError("hook down")

        result = AgentRuntime(
            _Model(_done()), _Tools(), [{"role": "user", "content": "hello"}],
            policy=AllowAllPolicy(),
            hooks=RuntimeHooks(
                on_session_start=on_session_start,
                on_event=events.append,
            ),
        ).run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        failure = next(event for event in events if event.kind == "runtime_error")
        self.assertEqual(failure.payload["category"], "hook")
        self.assertIn("hook down", failure.payload["error"])


if __name__ == "__main__":
    unittest.main()
