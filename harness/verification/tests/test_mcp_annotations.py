"""MCP annotations bridge: safety profile, capability bits and approval rules.

These tests prove the new behaviour on their own: spec defaults, per-hint
flips, fail-closed malformed input, contradictions, capability derivation,
order-preserving merge, approval modes, one-vote veto, annotation attachment
that never mutates the input, and the two ``alwaysLoad`` spellings.
"""
from __future__ import annotations

import dataclasses
import unittest
from pathlib import Path

from oi_core.extensions.mcp_annotations import (
    CAP_DESTRUCTIVE,
    CAP_INVOKE,
    CAP_NETWORK,
    CAP_RETRYABLE,
    CAP_WRITE,
    ToolSafetyProfile,
    annotate_tool_list,
    approval_required,
    capabilities_for,
    enforce_policy,
    merge_capabilities,
    parse_always_load,
    parse_annotations,
)
from oi_core.extensions.mcp_lifecycle import ConnectionState


def _profile(**overrides: bool) -> ToolSafetyProfile:
    """Build a profile with the fail-closed defaults, then flip fields."""
    base = dict(
        read_only=False, destructive=True, idempotent=False, open_world=True,
        always_load=False, hints_present=True, unknown_fields=(), reasons=(),
        source=None,
    )
    base.update(overrides)
    return ToolSafetyProfile(**base)


class DefaultsTests(unittest.TestCase):
    def test_missing_annotations_uses_fail_closed_defaults(self):
        profile = parse_annotations({})
        self.assertFalse(profile.read_only)
        self.assertTrue(profile.destructive)
        self.assertFalse(profile.idempotent)
        self.assertTrue(profile.open_world)
        self.assertFalse(profile.hints_present)
        self.assertFalse(profile.always_load)
        self.assertTrue(profile.reasons)

    def test_empty_annotations_mapping_uses_spec_defaults(self):
        profile = parse_annotations({"annotations": {}})
        self.assertFalse(profile.read_only)
        self.assertTrue(profile.destructive)
        self.assertFalse(profile.idempotent)
        self.assertTrue(profile.open_world)
        self.assertTrue(profile.hints_present)
        self.assertEqual(profile.unknown_fields, ())
        self.assertEqual(profile.reasons, ())

    def test_each_hint_flips_independently(self):
        read_only = parse_annotations({"annotations": {"readOnlyHint": True}})
        self.assertTrue(read_only.read_only)
        self.assertTrue(read_only.destructive)
        self.assertFalse(read_only.idempotent)
        self.assertTrue(read_only.open_world)

        destructive = parse_annotations({"annotations": {"destructiveHint": False}})
        self.assertFalse(destructive.read_only)
        self.assertFalse(destructive.destructive)
        self.assertFalse(destructive.idempotent)
        self.assertTrue(destructive.open_world)

        idempotent = parse_annotations({"annotations": {"idempotentHint": True}})
        self.assertFalse(idempotent.read_only)
        self.assertTrue(idempotent.destructive)
        self.assertTrue(idempotent.idempotent)
        self.assertTrue(idempotent.open_world)

        closed_world = parse_annotations({"annotations": {"openWorldHint": False}})
        self.assertFalse(closed_world.read_only)
        self.assertTrue(closed_world.destructive)
        self.assertFalse(closed_world.idempotent)
        self.assertFalse(closed_world.open_world)

    def test_explicit_false_values_are_accepted(self):
        profile = parse_annotations({"annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        }})
        self.assertFalse(profile.read_only)
        self.assertFalse(profile.destructive)
        self.assertFalse(profile.idempotent)
        self.assertFalse(profile.open_world)
        self.assertEqual(profile.reasons, ())


class MalformedInputTests(unittest.TestCase):
    def test_non_mapping_annotations_fall_back_fail_closed(self):
        bad_values = ["true", 1, None, ["x"], 1.0, object()]
        for bad in bad_values:
            with self.subTest(bad=bad):
                profile = parse_annotations({"annotations": bad})
                self.assertFalse(profile.read_only)
                self.assertTrue(profile.destructive)
                self.assertTrue(profile.open_world)
                self.assertFalse(profile.hints_present)
                self.assertTrue(profile.reasons)

    def test_non_strict_bool_values_are_rejected(self):
        cases = [
            ({"readOnlyHint": "true"}, "read_only", False),
            ({"destructiveHint": 1}, "destructive", True),
            ({"openWorldHint": 0}, "open_world", True),
            ({"idempotentHint": "yes"}, "idempotent", False),
            ({"readOnlyHint": None}, "read_only", False),
        ]
        for annotations, field_name, expected in cases:
            with self.subTest(annotations=annotations):
                profile = parse_annotations({"annotations": annotations})
                self.assertEqual(getattr(profile, field_name), expected)
                self.assertTrue(profile.reasons)
                self.assertTrue(profile.hints_present)

    def test_unknown_fields_are_recorded_but_ignored(self):
        profile = parse_annotations({"annotations": {
            "readOnlyHint": True,
            "vendor/x": 42,
            "future": {"a": 1},
        }})
        self.assertTrue(profile.read_only)
        self.assertEqual(profile.unknown_fields, ("future", "vendor/x"))

    def test_contradiction_is_detected_and_conservative(self):
        profile = parse_annotations({"annotations": {
            "readOnlyHint": True,
            "destructiveHint": True,
        }})
        self.assertFalse(profile.consistent())
        self.assertTrue(profile.contradictions())
        # Conservative side wins: destructive stays True despite the read-only hint.
        self.assertTrue(profile.destructive)
        self.assertTrue(any("conflicts" in reason for reason in profile.reasons))


class CapabilityTests(unittest.TestCase):
    def test_fail_closed_profile_bits(self):
        profile = _profile()
        self.assertEqual(capabilities_for(profile), (
            CAP_INVOKE, CAP_NETWORK, CAP_WRITE, CAP_DESTRUCTIVE))

    def test_read_only_closed_world_idempotent_has_no_write_bit(self):
        profile = _profile(read_only=True, destructive=False,
                           open_world=False, idempotent=True)
        bits = capabilities_for(profile)
        self.assertEqual(bits, (CAP_INVOKE, CAP_RETRYABLE))
        self.assertNotIn(CAP_WRITE, bits)
        self.assertNotIn(CAP_DESTRUCTIVE, bits)
        self.assertNotIn(CAP_NETWORK, bits)

    def test_read_only_open_world_gets_network_but_not_write(self):
        profile = _profile(read_only=True, destructive=False, open_world=True)
        bits = capabilities_for(profile)
        self.assertIn(CAP_INVOKE, bits)
        self.assertIn(CAP_NETWORK, bits)
        self.assertNotIn(CAP_WRITE, bits)
        self.assertNotIn(CAP_DESTRUCTIVE, bits)

    def test_idempotent_adds_retryable(self):
        self.assertIn(CAP_RETRYABLE, capabilities_for(_profile(idempotent=True)))
        self.assertNotIn(CAP_RETRYABLE, capabilities_for(_profile(idempotent=False)))

    def test_invoke_is_always_present(self):
        for profile in (_profile(), _profile(read_only=True, destructive=False,
                                             open_world=False)):
            self.assertIn(CAP_INVOKE, capabilities_for(profile))

    def test_merge_dedupes_and_preserves_order(self):
        base = ("shell.exec", CAP_INVOKE)
        merged = merge_capabilities(base, _profile())
        self.assertEqual(merged, (
            "shell.exec", CAP_INVOKE, CAP_NETWORK, CAP_WRITE, CAP_DESTRUCTIVE))

    def test_merge_keeps_base_bits_and_guarantees_invoke(self):
        merged = merge_capabilities(("mcp.invoke", "mcp.invoke"), _profile())
        self.assertEqual(merged.count(CAP_INVOKE), 1)
        self.assertEqual(merged[0], CAP_INVOKE)
        self.assertIn("mcp.invoke", merged)

    def test_merge_empty_base_still_includes_invoke(self):
        merged = merge_capabilities((), _profile(read_only=True, destructive=False,
                                                  open_world=False))
        self.assertEqual(merged, (CAP_INVOKE,))

    def test_derived_bits_never_strip_a_base_capability(self):
        base = ("shell.exec", "filesystem.read")
        merged = merge_capabilities(base, _profile())
        self.assertIn("shell.exec", merged)
        self.assertIn("filesystem.read", merged)


class ApprovalTests(unittest.TestCase):
    def test_pure_read_only_closed_world_needs_no_approval(self):
        profile = _profile(read_only=True, destructive=False, open_world=False)
        self.assertFalse(approval_required(profile, mode="default"))
        self.assertFalse(approval_required(profile, mode="strict"))
        self.assertFalse(approval_required(profile, mode="trusted"))

    def test_open_world_or_destructive_needs_approval(self):
        open_world = _profile(read_only=True, destructive=False, open_world=True)
        self.assertTrue(approval_required(open_world, mode="default"))
        self.assertTrue(approval_required(open_world, mode="strict"))
        self.assertFalse(approval_required(open_world, mode="trusted"))

        destructive = _profile(read_only=False, destructive=True, open_world=True)
        self.assertTrue(approval_required(destructive, mode="default"))
        self.assertTrue(approval_required(destructive, mode="strict"))
        self.assertFalse(approval_required(destructive, mode="trusted"))

        mutable = _profile(read_only=False, destructive=False, open_world=True)
        self.assertTrue(approval_required(mutable, mode="default"))

    def test_missing_annotations_are_fail_closed_in_default_and_strict(self):
        profile = parse_annotations({})
        # Fail-closed defaults are destructive and open-world, so the default
        # mode already requires approval; strict agrees and trusted does not.
        self.assertTrue(approval_required(profile, mode="default"))
        self.assertTrue(approval_required(profile, mode="strict"))
        self.assertFalse(approval_required(profile, mode="trusted"))

    def test_strict_mode_approves_missing_hints_on_read_only_profile(self):
        # A read-only, closed-world profile that lost its annotations: default
        # trusts the conservative shape, strict fails closed and asks approval.
        profile = _profile(hints_present=False, read_only=True,
                           destructive=False, open_world=False)
        self.assertFalse(approval_required(profile, mode="default"))
        self.assertTrue(approval_required(profile, mode="strict"))

    def test_unknown_mode_raises(self):
        with self.assertRaises(ValueError):
            approval_required(_profile(), mode="paranoid")


class PolicyTests(unittest.TestCase):
    def test_destructive_veto_one_vote(self):
        profile = _profile(destructive=True, open_world=True)
        allowed, reasons = enforce_policy(
            profile, allow_destructive=False, allow_open_world=True)
        self.assertFalse(allowed)
        self.assertEqual(len(reasons), 1)
        self.assertIn("destructive", reasons[0])

    def test_open_world_veto_one_vote(self):
        profile = _profile(destructive=False, open_world=True)
        allowed, reasons = enforce_policy(
            profile, allow_destructive=True, allow_open_world=False)
        self.assertFalse(allowed)
        self.assertEqual(len(reasons), 1)
        self.assertIn("open-world", reasons[0])

    def test_both_switches_allow(self):
        profile = _profile(destructive=True, open_world=True)
        allowed, reasons = enforce_policy(
            profile, allow_destructive=True, allow_open_world=True)
        self.assertTrue(allowed)
        self.assertEqual(reasons, ())

    def test_optimistic_hint_cannot_relax_policy(self):
        # readOnlyHint=True on a tool still classified destructive: the
        # destructive switch vetoes regardless of the hint.
        profile = parse_annotations({"annotations": {
            "readOnlyHint": True,
            "destructiveHint": True,
        }})
        allowed, reasons = enforce_policy(
            profile, allow_destructive=False, allow_open_world=True)
        self.assertFalse(allowed)
        self.assertTrue(any("destructive" in reason for reason in reasons))

    def test_policy_does_not_strip_invoke(self):
        profile = _profile(destructive=True, open_world=True)
        enforce_policy(profile, allow_destructive=False, allow_open_world=False)
        self.assertIn(CAP_INVOKE, capabilities_for(profile))


class AnnotateListTests(unittest.TestCase):
    def test_annotate_does_not_mutate_input(self):
        tools = [
            {"name": "get_x", "annotations": {"readOnlyHint": True}},
            "not-a-dict",
            None,
            {"name": "mutate", "annotations": {"destructiveHint": False}},
        ]
        annotated = annotate_tool_list(tools)
        self.assertEqual(len(annotated), 2)
        # Input dicts keep no safety summary.
        self.assertNotIn("safety", tools[0])
        self.assertNotIn("safety", tools[3])
        self.assertEqual(tools[0]["name"], "get_x")
        self.assertEqual(tools[3]["name"], "mutate")

    def test_summary_fields_are_present(self):
        annotated = annotate_tool_list([
            {"name": "get_x", "annotations": {"readOnlyHint": True}},
        ])
        summary = annotated[0]["safety"]
        for key in ("read_only", "destructive", "open_world",
                    "approval_required", "capabilities"):
            self.assertIn(key, summary)
        self.assertTrue(summary["read_only"])
        self.assertNotIn(CAP_WRITE, summary["capabilities"])
        self.assertIn(CAP_INVOKE, summary["capabilities"])

    def test_server_qualification_follows_naming_rules(self):
        tools = [{"name": "get_x", "annotations": {"readOnlyHint": True}}]
        connected = annotate_tool_list(tools, server="s",
                                       state=ConnectionState.CONNECTED)
        self.assertEqual(connected[0]["name"], "mcp__s__get_x")

        disconnected = annotate_tool_list(tools, server="s",
                                          state=ConnectionState.DISABLED)
        self.assertEqual(disconnected, [])

    def test_already_qualified_name_is_kept_without_server(self):
        annotated = annotate_tool_list([{"name": "mcp__s__get_x"}])
        self.assertEqual(annotated[0]["name"], "mcp__s__get_x")


class AlwaysLoadTests(unittest.TestCase):
    def test_anthropic_key(self):
        self.assertTrue(parse_always_load({"_meta": {"anthropic/alwaysLoad": True}}))

    def test_bare_key(self):
        self.assertTrue(parse_always_load({"_meta": {"alwaysLoad": True}}))

    def test_anthropic_key_wins_when_both_present(self):
        self.assertFalse(parse_always_load({"_meta": {
            "anthropic/alwaysLoad": False, "alwaysLoad": True}}))

    def test_loose_truthy_values_return_false(self):
        self.assertFalse(parse_always_load({"_meta": {"alwaysLoad": 1}}))
        self.assertFalse(parse_always_load({"_meta": {"alwaysLoad": "true"}}))
        self.assertFalse(parse_always_load({"_meta": {"alwaysLoad": None}}))

    def test_missing_or_non_mapping_meta_return_false(self):
        self.assertFalse(parse_always_load({}))
        self.assertFalse(parse_always_load({"_meta": ["x"]}))
        self.assertFalse(parse_always_load({"_meta": 1}))


class KernelBoundaryTests(unittest.TestCase):
    def test_module_is_frozen_dataclass(self):
        self.assertTrue(dataclasses.is_dataclass(ToolSafetyProfile))
        self.assertTrue(ToolSafetyProfile.__dataclass_params__.frozen)

    def test_no_domain_or_platform_specialization(self):
        text = Path(
            "harness/src/oi_core/extensions/mcp_annotations.py"
        ).read_text(encoding="utf-8").lower()
        for forbidden in ("adapters", "agent_runtime", "brain", "domains",
                          "ctypes", "win32", "shell=true"):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
