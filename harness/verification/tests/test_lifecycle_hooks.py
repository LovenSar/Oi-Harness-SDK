from __future__ import annotations

import time
import unittest

from oi_core.extensions.hooks import (
    CompactHookContext,
    LifecycleHookContext,
    HookTimeoutError,
    SessionStartHookContext,
    UserPromptHookContext,
    invoke_hook_with_timeout,
)


class LifecycleHookContextTests(unittest.TestCase):
    def test_context_carries_structured_fields(self):
        context = LifecycleHookContext(
            session_id="s1", run_id="r1", phase="stop",
            status="completed", reason="", turns=3)
        self.assertEqual(context.phase, "stop")
        self.assertEqual(context.status, "completed")
        self.assertEqual(context.turns, 3)

    def test_failure_context_requires_error_kind(self):
        context = LifecycleHookContext(
            session_id="s1", run_id="r1", phase="failure",
            status="model_error", reason="boom", turns=1,
            error_kind="compaction_failed")
        self.assertEqual(context.error_kind, "compaction_failed")
        self.assertIn("boom", context.reason)

    def test_invalid_phase_rejected(self):
        with self.assertRaises(ValueError):
            LifecycleHookContext(
                session_id="s1", run_id="r1", phase="bogus",
                status="completed", reason="", turns=0)


class LifecycleEventContextTests(unittest.TestCase):
    def test_session_start_rejects_blank_fields(self):
        with self.assertRaises(ValueError):
            SessionStartHookContext(
                session_id="", run_id="r1", source="startup", workspace="", turns=0)
        with self.assertRaises(ValueError):
            SessionStartHookContext(
                session_id="s1", run_id="r1", source="startup", workspace="", turns=-1)

    def test_user_prompt_rejects_non_text_and_non_objects(self):
        with self.assertRaises(ValueError):
            UserPromptHookContext(
                session_id="s1", run_id="r1", text="", messages=())
        with self.assertRaises(ValueError):
            UserPromptHookContext(
                session_id="s1", run_id="r1", text="hi", messages=("not-a-mapping",))

    def test_compact_context_rejects_bad_counts(self):
        with self.assertRaises(ValueError):
            CompactHookContext(
                session_id="s1", run_id="r1", trigger="", message_count=1,
                estimated_tokens=1, summary="")
        with self.assertRaises(ValueError):
            CompactHookContext(
                session_id="s1", run_id="r1", trigger="auto", message_count=-1,
                estimated_tokens=1, summary="")
        with self.assertRaises(ValueError):
            CompactHookContext(
                session_id="s1", run_id="r1", trigger="auto", message_count=1,
                estimated_tokens=-1, summary="")


class InvokeHookTimeoutTests(unittest.TestCase):
    def test_returns_hook_result_in_time(self):
        result = invoke_hook_with_timeout(
            lambda: "ok", timeout_seconds=1.0)
        self.assertEqual(result, "ok")

    def test_slow_hook_raises_timeout(self):
        def slow():
            time.sleep(2.0)

        with self.assertRaises(HookTimeoutError):
            invoke_hook_with_timeout(slow, timeout_seconds=0.2)

    def test_hook_exception_propagates_typed(self):
        def broken():
            raise RuntimeError("hook down")

        with self.assertRaises(RuntimeError):
            invoke_hook_with_timeout(broken, timeout_seconds=1.0)


if __name__ == "__main__":
    unittest.main()
