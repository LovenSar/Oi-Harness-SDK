"""The subagent tool surface must match across both chat front ends.

Local chat and web chat expose the same ``subagent`` tool. A divergence in
the spec means one front end cannot batch children while the other can, and
the model gets different behaviour for the same call.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))

from oi_core.engine.tools import ToolExecutionMixin  # noqa: E402
from oi_core.tools import ToolEffect  # noqa: E402
from harness.tools.local_chat_subagent import (  # noqa: E402
    SUBAGENT_CANCEL_TOOL_SPEC as LOCAL_CANCEL_SPEC,
    SUBAGENT_RESULT_TOOL_SPEC as LOCAL_RESULT_SPEC,
    SUBAGENT_START_TOOL_SPEC as LOCAL_START_SPEC,
    SUBAGENT_TOOL_SPEC as LOCAL_SPEC,
    subagent_tool_specs as local_tool_specs,
)
from harness.tools.web_chat.subagents import (  # noqa: E402
    SUBAGENT_CANCEL_TOOL_SPEC as WEB_CANCEL_SPEC,
    SUBAGENT_RESULT_TOOL_SPEC as WEB_RESULT_SPEC,
    SUBAGENT_START_TOOL_SPEC as WEB_START_SPEC,
    SUBAGENT_TOOL_SPEC as WEB_SPEC,
)
from harness.tools.web_chat.server import WEB_TOOL_SPECS  # noqa: E402
from harness.tools.subagent_tools import child_tool_specs  # noqa: E402


class SubagentToolSpecTests(unittest.TestCase):
    def test_both_front_ends_declare_the_same_required_arguments(self):
        self.assertEqual(LOCAL_SPEC.required, WEB_SPEC.required)
        self.assertEqual(set(LOCAL_SPEC.optional), set(WEB_SPEC.optional))

    def test_each_front_end_declares_the_capability_it_grants(self):
        # The two front ends use separate policy namespaces: local chat
        # grants "agent.dispatch", web chat grants "subagent.dispatch".
        # Each spec must name the capability its own policy grants.
        self.assertEqual(set(LOCAL_SPEC.capabilities), {"agent.dispatch"})
        self.assertEqual(set(WEB_SPEC.capabilities), {"subagent.dispatch"})

    def test_both_front_ends_mark_the_call_as_a_write(self):
        self.assertEqual(LOCAL_SPEC.effect, ToolEffect.WRITE)
        self.assertEqual(WEB_SPEC.effect, ToolEffect.WRITE)

    def test_both_front_ends_allow_several_children_in_one_batch(self):
        # Every call owns its own child session, so a batch of subagent
        # calls may run at the same time.
        self.assertTrue(LOCAL_SPEC.concurrent_safe)
        self.assertTrue(WEB_SPEC.concurrent_safe)
        self.assertTrue(ToolExecutionMixin._can_parallelize(LOCAL_SPEC))
        self.assertTrue(ToolExecutionMixin._can_parallelize(WEB_SPEC))

    def test_child_tool_surface_hides_all_subagent_management_tools(self):
        names = {"bash", "subagent", "subagent_start", "subagent_result",
                 "subagent_cancel", "subagent_future"}
        child = child_tool_specs({name: object() for name in names})
        self.assertEqual(set(child), {"bash"})

    def test_async_tools_are_registered_by_both_front_ends(self):
        names = {"subagent_start", "subagent_result", "subagent_cancel"}
        local_names = set(local_tool_specs({}))
        self.assertTrue(names.issubset(local_names))
        self.assertTrue(names.issubset(WEB_TOOL_SPECS))

    def test_async_tool_specs_match_across_front_ends(self):
        pairs = ((LOCAL_START_SPEC, WEB_START_SPEC),
                 (LOCAL_RESULT_SPEC, WEB_RESULT_SPEC),
                 (LOCAL_CANCEL_SPEC, WEB_CANCEL_SPEC))
        for local, web in pairs:
            with self.subTest(name=local.name):
                self.assertEqual(local.name, web.name)
                self.assertEqual(local.required, web.required)
                self.assertEqual(set(local.optional), set(web.optional))
                self.assertEqual(local.effect, web.effect)
                self.assertEqual(set(local.capabilities), {"agent.dispatch"})
                self.assertEqual(set(web.capabilities), {"subagent.dispatch"})

    def test_async_start_and_result_are_parallel_safe_but_cancel_is_serial(self):
        for spec in (LOCAL_START_SPEC, WEB_START_SPEC,
                     LOCAL_RESULT_SPEC, WEB_RESULT_SPEC):
            with self.subTest(name=spec.name):
                self.assertTrue(ToolExecutionMixin._can_parallelize(spec))
        for spec in (LOCAL_CANCEL_SPEC, WEB_CANCEL_SPEC):
            with self.subTest(name=spec.name):
                self.assertFalse(ToolExecutionMixin._can_parallelize(spec))


if __name__ == "__main__":
    unittest.main()
