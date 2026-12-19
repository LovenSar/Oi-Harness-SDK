from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
from pathlib import Path
import unittest

FUNCTIONAL_PACKAGES = (
    "engine", "contracts", "tools", "policy", "context", "storage",
    "resources", "tasks", "extensions", "observability",
)

class FunctionalPackageTests(unittest.TestCase):
    def test_authoritative_packages_importable(self):
        for name in FUNCTIONAL_PACKAGES:
            with self.subTest(package=name):
                module = importlib.import_module(f"oi_core.{name}")
                self.assertIsNotNone(module)

    def test_canonical_contracts_are_available(self):
        modules = {
            "oi_core.engine": "AgentRuntime",
            "oi_core.contracts": "RunStatus",
            "oi_core.context": "compact_messages",
            "oi_core.policy": "CapabilityPolicy",
            "oi_core.tools": "TOOL_SPECS",
            "oi_core.storage": "SQLiteRuntimeStore",
            "oi_core.budget": "RequestAttemptBudget",
            "oi_core.tasks.kernel": "SubtaskKernel",
            "adapters.ctf.ctf_run_adapter": "CTFRunAdapter",
            "adapters.programming": "programming_policy",
        }
        for module_name, attr in modules.items():
            with self.subTest(module=module_name):
                self.assertTrue(hasattr(importlib.import_module(module_name), attr))

    def test_package_and_top_level_share_same_objects(self):
        import oi_core
        from oi_core import engine, policy, tasks
        from oi_core.tasks import kernel
        self.assertIs(engine.AgentRuntime, oi_core.AgentRuntime)
        self.assertIs(policy.CapabilityPolicy, oi_core.CapabilityPolicy)
        self.assertIs(tasks.SubtaskKernel, kernel.SubtaskKernel)
        self.assertEqual(tasks.SubtaskKernel.__module__, "oi_core.tasks.kernel")

    def test_retired_package_absent_and_core_exports_available(self):
        runtime = importlib.import_module("oi_core")
        for name in ("AgentRuntime", "RunStatus", "RequestAttemptBudget",
                     "CapabilityPolicy", "ToolSpec"):
            self.assertTrue(hasattr(runtime, name))
        source_root = Path(__file__).resolve().parents[3] / "harness" / "src"
        self.assertIsNone(importlib.machinery.PathFinder.find_spec(
            "agent_runtime", [str(source_root)]))


if __name__ == "__main__":
    unittest.main()
