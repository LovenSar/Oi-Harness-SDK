"""A timed-out command hook must not leave processes behind.

``subprocess.run`` only kills the direct child on timeout, so a hook that
spawned helpers left them running. The hook path now holds the process
handle and clears the whole tree.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from oi_core.extensions.hooks import (
    CommandHookSpec,
    HookTimeoutError,
    run_command_hook,
)

# Spawns a grandchild that writes a marker after a delay, then sleeps.
# If the tree is not cleared, the marker appears after the timeout.
_TREE_SCRIPT = (
    "import subprocess, sys, time;"
    "subprocess.Popen([sys.executable, '-c', "
    "'import time,sys; time.sleep(6); open(sys.argv[1],\"w\").write(\"leaked\")', "
    "sys.argv[1]]);"
    "time.sleep(30)"
)


class HookProcessTreeTests(unittest.TestCase):
    def test_a_timed_out_hook_leaves_no_grandchild_running(self):
        marker = Path(tempfile.gettempdir()) / "oi_hook_tree_marker.txt"
        marker.unlink(missing_ok=True)
        spec = CommandHookSpec(
            slot="before_tool",
            argv=(sys.executable, "-c", _TREE_SCRIPT, str(marker)),
            source="user", timeout_seconds=2.0)
        try:
            with self.assertRaises(HookTimeoutError):
                run_command_hook(spec, {"slot": "before_tool"}, decide=False)
            # The grandchild writes its marker six seconds in.
            time.sleep(7.0)
            self.assertFalse(marker.exists(),
                             "the hook left a descendant process running")
        finally:
            marker.unlink(missing_ok=True)

    def test_a_hook_that_finishes_in_time_is_unaffected(self):
        spec = CommandHookSpec(
            slot="before_tool",
            argv=(sys.executable, "-c", "print('{\"allow\": true}')"),
            source="user", timeout_seconds=10.0)
        decision = run_command_hook(spec, {"slot": "before_tool"}, decide=True)
        self.assertIsNotNone(decision)
        self.assertTrue(decision.allow)


if __name__ == "__main__":
    unittest.main()
