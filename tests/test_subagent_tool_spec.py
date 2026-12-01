"""The subagent tool surface must match across both chat front ends.

Local chat and web chat expose the same ``subagent`` tool. A divergence in
the spec means one front end cannot batch children while the other can, and
the model gets different behaviour for the same call.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

from oi_core.engine.tools import ToolExecutionMixin  # noqa: E402
from oi_core.tools import ToolEffect  # noqa: E402
from tools.local_chat_subagent import (  # noqa: E402
    SUBAGENT_TOOL_SPEC as LOCAL_SPEC,
)
from tools.web_chat.subagents import (  # noqa: E402
    SUBAGENT_TOOL_SPEC as WEB_SPEC,
)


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


if __name__ == "__main__":
    unittest.main()
