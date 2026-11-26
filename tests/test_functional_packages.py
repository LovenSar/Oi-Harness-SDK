from __future__ import annotations

import importlib
import unittest

FUNCTIONAL_PACKAGES = (
    "sessions", "engine", "models", "tools", "policy", "context",
    "storage", "resources", "tasks", "extensions", "domains",
    "observability",
)


class FunctionalPackageTests(unittest.TestCase):
    def test_all_twelve_packages_importable(self):
        for name in FUNCTIONAL_PACKAGES:
            with self.subTest(package=name):
                module = importlib.import_module(f"agent_runtime.{name}")
                self.assertTrue(hasattr(module, "__all__"))
                self.assertTrue(module.__all__)

    def test_legacy_flat_imports_continue_to_work(self):
        legacy = {
            "agent_runtime.engine": "AgentRuntime",
            "agent_runtime.contracts": "RunStatus",
            "agent_runtime.context": "compact_messages",
            "agent_runtime.policy": "CapabilityPolicy",
            "agent_runtime.tools": "TOOL_SPECS",
            "agent_runtime.storage": "SQLiteRuntimeStore",
            "agent_runtime.budget": "RequestAttemptBudget",
            "agent_runtime.subtask": "SubtaskKernel",
        }
        for module_name, attr in legacy.items():
            with self.subTest(module=module_name):
                module = importlib.import_module(module_name)
                self.assertTrue(hasattr(module, attr))

    def test_package_and_top_level_share_same_objects(self):
        runtime = importlib.import_module("agent_runtime")
        engine_pkg = importlib.import_module("agent_runtime.engine")
        policy_pkg = importlib.import_module("agent_runtime.policy")
        self.assertIs(engine_pkg.AgentRuntime, runtime.AgentRuntime)
        self.assertIs(policy_pkg.CapabilityPolicy, runtime.CapabilityPolicy)
        tasks = importlib.import_module("agent_runtime.tasks")
        subtask = importlib.import_module("agent_runtime.subtask")
        self.assertIs(tasks.SubtaskKernel, subtask.SubtaskKernel)
        self.assertEqual(tasks.SubtaskKernel.__module__, "oi_core.tasks.kernel")

    def test_top_level_exports_remain_available(self):
        runtime = importlib.import_module("agent_runtime")
        for name in ("AgentRuntime", "RunStatus", "RequestAttemptBudget",
                     "CapabilityPolicy", "ToolSpec"):
            self.assertTrue(hasattr(runtime, name))


if __name__ == "__main__":
    unittest.main()
