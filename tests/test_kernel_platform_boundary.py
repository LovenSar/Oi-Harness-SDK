import ast
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from test_champion_agent import agent
from agent_runtime.verifier import COMPLETION_LABELS, VerifierDecision, completion_label

ROOT = Path(__file__).resolve().parents[1]
CORE_FILES = [
    "champion_agent.py",
    "agent_runtime/verifier.py",
    "agent_runtime/domains/ctf.py",
    "agent_runtime/domains/ctf_runtime.py",
    "agent_runtime/domains/ctf_submission.py",
    "agent_runtime/domains/ctf_run_adapter.py",
]
PLATFORM_RECONCILIATION = {
    "ctf_gateway_reconciliation", "gateway_domain_outcome",
    "reconcile_gateway_submissions",
}


class PlatformBoundaryTests(unittest.TestCase):
    def test_core_files_do_not_import_gateway_reconciliation(self):
        for relative in CORE_FILES:
            tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
            modules = [node.module or "" for node in ast.walk(tree)
                       if isinstance(node, ast.ImportFrom)]
            modules += [alias.name for node in ast.walk(tree)
                        if isinstance(node, ast.Import) for alias in node.names]
            with self.subTest(file=relative):
                for module in modules:
                    self.assertFalse(
                        any(name in module for name in PLATFORM_RECONCILIATION),
                        f"{relative} imports platform reconciliation module {module}")

    def test_gateway_owns_the_platform_reconciliation_import(self):
        source = (ROOT / "gateway.py").read_text(encoding="utf-8")
        self.assertIn("ctf_gateway_reconciliation", source)

    def test_gateway_does_not_import_champion_globals(self):
        tree = ast.parse((ROOT / "gateway.py").read_text(encoding="utf-8"))
        modules = [node.module or "" for node in ast.walk(tree)
                   if isinstance(node, ast.ImportFrom)]
        modules += [alias.name for node in ast.walk(tree)
                    if isinstance(node, ast.Import) for alias in node.names]
        self.assertNotIn("champion_agent", modules)

    def test_core_has_no_platform_only_completion_wording(self):
        for relative in ("champion_agent.py",
                         "agent_runtime/domains/ctf_run_adapter.py"):
            source = (ROOT / relative).read_text(encoding="utf-8")
            with self.subTest(file=relative):
                self.assertNotIn("platform-confirmed", source)


class CancellationTerminalStateTests(unittest.TestCase):
    def test_local_cancel_is_terminal(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(agent, "worker_mode", return_value=False):
            self.assertEqual(agent.cancellation_stop_reason(), "cancelled")

    def test_platform_cancel_needs_reconciliation(self):
        with patch.dict(os.environ, {"CTFY_PLATFORM_URL": "https://platform",
                                     "CTFY_TOKEN": "token"}, clear=True), \
                patch.object(agent, "worker_mode", return_value=False):
            self.assertEqual(agent.cancellation_stop_reason(),
                             "needs_reconciliation")

    def test_worker_cancel_needs_reconciliation(self):
        with patch.dict(os.environ, {}, clear=True), \
                patch.object(agent, "worker_mode", return_value=True):
            self.assertEqual(agent.cancellation_stop_reason(),
                             "needs_reconciliation")


class CompletionMappingTests(unittest.TestCase):
    def test_four_verifier_conclusions_have_distinct_labels(self):
        expected = {
            "accepted": "completed",
            "rejected": "unfinished",
            "not_evaluated": "undetermined",
            "needs_review": "needs_review",
        }
        self.assertEqual(COMPLETION_LABELS, expected)
        for status, label in expected.items():
            with self.subTest(status=status):
                self.assertEqual(completion_label(status), label)
                decision = VerifierDecision(
                    status, evidence_refs=("local-expected:flag",)
                    if status == "accepted" else ())
                outcome = decision.to_outcome("ctf", "task")
                self.assertEqual(outcome.status, status)
                self.assertEqual(completion_label(outcome.status), label)

    def test_unknown_status_is_rejected(self):
        with self.assertRaises(ValueError):
            completion_label("failed")


if __name__ == "__main__":
    unittest.main()
