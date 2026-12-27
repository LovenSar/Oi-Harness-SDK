"""Declarative hook slots and trusted external command hooks."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from oi_core.contracts import ProtocolError, ToolHookDecision
from oi_core.engine.adapters import RuntimeHooks
from oi_core.extensions.hooks import (
    CommandHookError,
    CommandHookSpec,
    HOOK_SLOTS,
    HookRegistration,
    HookSlotSpec,
    TurnHookContext,
)


class HookSlotTests(unittest.TestCase):
    def test_the_table_covers_every_builtin_event(self):
        for event in RuntimeHooks._EVENTS:
            self.assertIn(event, HOOK_SLOTS)
            self.assertEqual(HOOK_SLOTS[event].name, event)

    def test_new_lifecycle_slots_are_declared(self):
        for name in ("session_end", "turn_start", "turn_end",
                     "permission_request", "checkpoint_saved",
                     "subagent_start", "subagent_stop", "post_tool_batch",
                     "permission_denied", "stop_failure", "interrupt"):
            self.assertIn(name, HOOK_SLOTS)
        for name in ("post_tool_batch", "permission_denied", "stop_failure", "interrupt"):
            with self.subTest(name=name):
                self.assertEqual(HOOK_SLOTS[name].policy, "observe")
                self.assertEqual(HOOK_SLOTS[name].error_policy, "swallow")

    def test_a_domain_slot_can_be_registered_at_runtime(self):
        seen = []
        hooks = RuntimeHooks()
        hooks.register_slot(HookSlotSpec(
            "ctf.before_submit", "observe", description="before flag submit"))
        hooks.register("ctf.before_submit",
                       HookRegistration("plugin", lambda payload: seen.append(payload)))
        hooks.call("ctf.before_submit", {"flag": "FLAG{x}"})
        self.assertEqual(seen, [{"flag": "FLAG{x}"}])

    def test_unknown_slots_are_rejected(self):
        hooks = RuntimeHooks()
        with self.assertRaises(ValueError):
            hooks.register("not.a.slot", HookRegistration("user", lambda: None))
        with self.assertRaises(ValueError):
            hooks.call("not.a.slot")

    def test_registering_a_different_spec_for_the_same_slot_is_rejected(self):
        hooks = RuntimeHooks()
        hooks.register_slot(HookSlotSpec("custom.slot", "observe"))
        with self.assertRaises(ValueError):
            hooks.register_slot(HookSlotSpec("custom.slot", "decide"))

    def test_swallow_error_policy_keeps_the_run_going(self):
        hooks = RuntimeHooks()
        hooks.register_slot(HookSlotSpec(
            "custom.observer", "observe", error_policy="swallow"))

        def broken(_payload):
            raise RuntimeError("observer failed")

        hooks.register("custom.observer", HookRegistration("user", broken))
        hooks.call("custom.observer", object())  # must not raise

    def test_raise_error_policy_surfaces_the_failure(self):
        hooks = RuntimeHooks()
        hooks.register_slot(HookSlotSpec("custom.strict", "observe"))

        def broken(_payload):
            raise RuntimeError("strict observer failed")

        hooks.register("custom.strict", HookRegistration("user", broken))
        with self.assertRaises(RuntimeError):
            hooks.call("custom.strict", object())

    def test_declared_context_type_is_checked_before_hooks_run(self):
        hooks = RuntimeHooks()
        with self.assertRaises(ProtocolError):
            hooks.call("session_end", object())


class CommandHookTests(unittest.TestCase):
    def test_untrusted_command_hooks_never_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "ran.txt"
            script = ("from pathlib import Path; "
                      f"Path({str(marker)!r}).write_text('ran')")
            hooks = RuntimeHooks()
            spec = hooks.register_command_hook(
                "turn_start", [sys.executable, "-c", script], trusted=False)
            self.assertEqual(hooks.pending_command_hooks, (spec,))
            hooks.call("turn_start", TurnHookContext("s", "r", 0, "start"))
            self.assertFalse(marker.exists())

    def test_trusting_the_digest_activates_a_command_hook(self):
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "ran.txt"
            script = ("from pathlib import Path; "
                      f"Path({str(marker)!r}).write_text('ran')")
            hooks = RuntimeHooks()
            spec = hooks.register_command_hook(
                "turn_start", [sys.executable, "-c", script], trusted=False)
            hooks.trust_command_hook(spec.digest)
            self.assertEqual(hooks.pending_command_hooks, ())
            hooks.call("turn_start", TurnHookContext("s", "r", 0, "start"))
            self.assertTrue(marker.exists())

    def test_a_command_hook_can_block_a_tool_call(self):
        script = (
            "import json, sys\n"
            "payload = json.load(sys.stdin)\n"
            "assert payload['slot'] == 'before_tool'\n"
            "print(json.dumps({'allow': False, 'reason': 'blocked by command'}))\n"
        )
        hooks = RuntimeHooks()
        hooks.register_command_hook(
            "before_tool", [sys.executable, "-c", script], trusted=True)
        decision = hooks.call("before_tool", object())
        self.assertIsInstance(decision, ToolHookDecision)
        self.assertFalse(decision.allow)
        self.assertIn("blocked by command", decision.reason)

    def test_exit_code_two_blocks_with_stderr(self):
        script = "import sys; sys.stderr.write('no shell for you'); sys.exit(2)"
        hooks = RuntimeHooks()
        hooks.register_command_hook(
            "before_tool", [sys.executable, "-c", script], trusted=True)
        decision = hooks.call("before_tool", object())
        self.assertFalse(decision.allow)
        self.assertIn("no shell for you", decision.reason)

    def test_missing_or_non_boolean_allow_fails_closed(self):
        for output in ("{}", '{"allow":"false"}'):
            with self.subTest(output=output):
                hooks = RuntimeHooks()
                script = f"print({output!r})"
                hooks.register_command_hook(
                    "before_tool", [sys.executable, "-c", script], trusted=True)
                with self.assertRaises(CommandHookError):
                    hooks.call("before_tool", object())

    def test_trust_digest_covers_timeout_policy(self):
        base = (sys.executable, "-c", "pass")
        short = CommandHookSpec("turn_start", base, timeout_seconds=1)
        long = CommandHookSpec("turn_start", base, timeout_seconds=10)
        self.assertNotEqual(short.digest, long.digest)


if __name__ == "__main__":
    unittest.main()
