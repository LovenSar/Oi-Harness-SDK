"""Crash-window tests for child-owned engineer terminal evidence markers."""
from __future__ import annotations

import multiprocessing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from oi_core.contracts import PromptProfile
from oi_core.engineer_envelope import BinaryRubric, EngineerTaskEnvelope
from oi_core.goal import GoalContractBundle, GoalContractBundleSet
from oi_core.intent_contract import IntentSlice
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from harness.tools.web_chat.process_subagent import (
    _EngineerTerminalMarkerRuntime,
)
from harness.tools.web_chat.server import ChatSession


class _Model:
    output_token_limit = 256

    def complete(self, _messages):
        raise AssertionError("recovery must not call the model")

    def complete_with_context(self, messages, _request_context):
        return self.complete(messages)

    def estimate_request_tokens(self, _messages, output_tokens: int = 0) -> int:
        return 8 + output_tokens

    def format_tool_results(self, _results):
        return []


class _Executor:
    def execute(self, _call):
        return "unused"


class _InnerRuntime:
    def __init__(self, result):
        self.result = result

    def run(self):
        return self.result


def _run_engineer_terminal_marker_child(
        database: str, bundle_payload: dict) -> None:
    """Run the marker wrapper in a real spawned child process."""
    from harness.tools.web_chat.process_subagent import (
        _EngineerTerminalMarkerRuntime,
    )

    bundle = GoalContractBundle.from_dict(bundle_payload)
    runtime = _EngineerTerminalMarkerRuntime(
        _InnerRuntime(SimpleNamespace(status="completed", run_id="child-run")),
        SimpleNamespace(evidence_refs={"tool_success"}),
        {
            "store_path": database,
            "session_id": "web-chat",
            "batch_id": "batch-marker",
            "child_id": "child-marker",
        },
        bundle.engineer_envelope,
        "",
    )
    result = runtime.run()
    if (getattr(result, "status", None) != "completed"
            or getattr(result, "run_id", None) != "child-run"):
        raise AssertionError("child runtime result contract failed")


def _run_blocked_engineer_terminal_marker_child(
        database: str, bundle_payload: dict, error_kind: str) -> None:
    """Persist one blocked child's known classification from a spawned process."""
    bundle = GoalContractBundle.from_dict(bundle_payload)
    runtime = _EngineerTerminalMarkerRuntime(
        _InnerRuntime(SimpleNamespace(
            status="blocked",
            run_id="child-run",
            error_kind=error_kind,
            error="REFUSAL_SECRET",
        )),
        SimpleNamespace(evidence_refs=set()),
        {
            "store_path": database,
            "session_id": "web-chat",
            "batch_id": "batch-marker",
            "child_id": "child-marker",
        },
        bundle.engineer_envelope,
        "",
    )
    runtime.run()


def _bundle() -> GoalContractBundle:
    intent = IntentSlice(
        intent_id="intent-marker",
        parent_goal_id="goal-marker",
        parent_intent_hash="a" * 64,
        step_id="step-marker",
        objective="read one authorized file",
        authorization_scope=("workspace/artifact.txt",),
        prohibitions=("read outside the allowlist",),
        acceptance="authorized file was read",
        status="verified",
        evidence_refs=("intent_verified",),
        generation=1,
    )
    envelope = EngineerTaskEnvelope(
        task_id="task-marker",
        goal_id="goal-marker",
        generation=1,
        intent_slice=intent,
        tool_allowlist=("read_file",),
        path_allowlist=("workspace/artifact.txt",),
        acceptance_rubric=(
            BinaryRubric("read", "the file was read", ("tool_success",)),
        ),
        required_evidence=("tool_success",),
        report_schema="oi.engineer.report.v1",
        prompt_profile=PromptProfile(
            prompt_id="engineer.authorization_first",
            prompt_version="1",
            model_id="gpt-6.3-astra",
            task_types=("goal_engineer",),
            template_sha256="c" * 64,
        ),
    )
    return GoalContractBundle(intent, envelope)


def _create_running_batch(store: SQLiteRuntimeStore, bundle: GoalContractBundle,
                          batch_id: str = "batch-marker") -> None:
    if store.get_session("web-chat") is None:
        store.create_session("web-chat", {"kind": "web-chat"})
    store.create_engineer_batch(
        "web-chat", batch_id, bundle.engineer_envelope.goal_id, "parent-run",
        "proposal-marker", GoalContractBundleSet((bundle,)).bundle_set_hash,
        [bundle.engineer_envelope.task_id],
    )
    store.update_engineer_batch(
        "web-chat", batch_id, "running", expected_status="starting",
        children=[{
            "child_id": "child-marker",
            "task_id": bundle.engineer_envelope.task_id,
            "generation": bundle.engineer_envelope.generation,
            "envelope_hash": bundle.envelope_hash,
            "prompt_profile_id": bundle.engineer_envelope.prompt_profile.prompt_id,
            "prompt_profile_version": "1",
            "prompt_profile_model_id": "gpt-6.3-astra",
            "prompt_profile_template_sha256": "c" * 64,
            "status": "running",
        }],
    )


def _approved_proposal(bundle: GoalContractBundle) -> dict:
    return {
        "proposal_id": "proposal-marker",
        "session_id": "web-chat",
        "goal_id": bundle.engineer_envelope.goal_id,
        "generation": bundle.engineer_envelope.generation,
        "task_id": bundle.engineer_envelope.task_id,
        "intent_hash": bundle.intent_hash,
        "envelope_hash": bundle.envelope_hash,
        "handoff_id": bundle.handoff_id,
        "response_sha256": "d" * 64,
        "status": "approved",
        "bundles": [bundle.to_dict()],
        "bundle_set_hash": GoalContractBundleSet((bundle,)).bundle_set_hash,
    }


class EngineerTerminalMarkerTests(unittest.TestCase):
    def test_blocked_marker_keeps_only_known_classification_after_reopen(self):
        for error_kind in ("MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER"):
            with self.subTest(error_kind=error_kind), TemporaryDirectory() as root:
                bundle = _bundle()
                database = Path(root) / "runtime.sqlite3"
                store = SQLiteRuntimeStore(database)
                try:
                    _create_running_batch(store, bundle)
                    runtime = _EngineerTerminalMarkerRuntime(
                        _InnerRuntime(SimpleNamespace(
                            status="blocked",
                            run_id="child-run",
                            error_kind=error_kind,
                            error="REFUSAL_SECRET",
                        )),
                        SimpleNamespace(evidence_refs=set()),
                        {
                            "store_path": str(database),
                            "session_id": "web-chat",
                            "batch_id": "batch-marker",
                            "child_id": "child-marker",
                        },
                        bundle.engineer_envelope,
                        root,
                    )
                    runtime.run()
                finally:
                    store.close()

                reopened = SQLiteRuntimeStore(database)
                try:
                    marker = reopened.list_engineer_terminal_markers(
                        "web-chat", "batch-marker")[0]
                    self.assertEqual(marker["status"], "failed")
                    self.assertFalse(marker["needs_reconciliation"])
                    self.assertEqual(marker["reason_code"], error_kind)
                    self.assertNotIn("REFUSAL_SECRET", str(marker))
                finally:
                    reopened.close()

    def test_unclassified_blocked_and_waiting_approval_keep_reconciliation(self):
        cases = (
            ("blocked", "UNRECOGNIZED_SECRET"),
            ("waiting_approval", "MODEL_REFUSAL"),
        )
        for status, error_kind in cases:
            with self.subTest(status=status), TemporaryDirectory() as root:
                bundle = _bundle()
                database = Path(root) / "runtime.sqlite3"
                store = SQLiteRuntimeStore(database)
                try:
                    _create_running_batch(store, bundle)
                    runtime = _EngineerTerminalMarkerRuntime(
                        _InnerRuntime(SimpleNamespace(
                            status=status,
                            run_id="child-run",
                            error_kind=error_kind,
                            error="REFUSAL_SECRET",
                        )),
                        SimpleNamespace(evidence_refs=set()),
                        {
                            "store_path": str(database),
                            "session_id": "web-chat",
                            "batch_id": "batch-marker",
                            "child_id": "child-marker",
                        },
                        bundle.engineer_envelope,
                        root,
                    )
                    runtime.run()
                    marker = store.list_engineer_terminal_markers(
                        "web-chat", "batch-marker")[0]
                    self.assertEqual(marker["status"], "failed")
                    self.assertTrue(marker["needs_reconciliation"])
                    self.assertEqual(marker["reason_code"], "evidence_incomplete")
                    self.assertNotIn("SECRET", str(marker))
                finally:
                    store.close()

    def test_spawned_blocked_marker_preserves_classification_after_reopen(self):
        for error_kind in ("MODEL_REFUSAL", "PROVIDER_CONTENT_FILTER"):
            with self.subTest(error_kind=error_kind), TemporaryDirectory() as root:
                bundle = _bundle()
                database = Path(root) / "runtime.sqlite3"
                store = SQLiteRuntimeStore(database)
                try:
                    _create_running_batch(store, bundle)
                finally:
                    store.close()
                context = multiprocessing.get_context("spawn")
                child = context.Process(
                    target=_run_blocked_engineer_terminal_marker_child,
                    args=(str(database), bundle.to_dict(), error_kind),
                )
                child.start()
                try:
                    child.join(timeout=30)
                    if child.is_alive():
                        child.terminate()
                        child.join(timeout=5)
                        self.fail("blocked marker child did not exit")
                    self.assertEqual(child.exitcode, 0)
                finally:
                    if child.is_alive():
                        child.terminate()
                        child.join(timeout=5)

                reopened = SQLiteRuntimeStore(database)
                try:
                    marker = reopened.list_engineer_terminal_markers(
                        "web-chat", "batch-marker")[0]
                    self.assertEqual(marker["status"], "failed")
                    self.assertFalse(marker["needs_reconciliation"])
                    self.assertEqual(marker["reason_code"], error_kind)
                    self.assertNotIn("REFUSAL_SECRET", str(marker))
                finally:
                    reopened.close()

    def test_child_terminal_marker_is_secret_free_and_idempotent(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            store = SQLiteRuntimeStore(database)
            try:
                _create_running_batch(store, bundle)
                executor = SimpleNamespace(evidence_refs={"tool_success"})
                result = SimpleNamespace(status="completed", run_id="child-run")
                runtime = _EngineerTerminalMarkerRuntime(
                    _InnerRuntime(result), executor,
                    {
                        "store_path": str(database),
                        "session_id": "web-chat",
                        "batch_id": "batch-marker",
                        "child_id": "child-marker",
                    }, bundle.engineer_envelope, str(Path(root)),
                )
                runtime.run()
                marker = store.list_engineer_terminal_markers(
                    "web-chat", "batch-marker")[0]
                self.assertEqual(marker["status"], "completed")
                self.assertFalse(marker["needs_reconciliation"])
                self.assertEqual(marker["evidence_refs"], ["tool_success"])
                self.assertEqual(marker["run_id"], "child-run")
                self.assertNotIn("prompt", str(marker).lower())
                self.assertNotIn("secret", str(marker).lower())
                same = store.record_engineer_terminal_marker(
                    "web-chat", "batch-marker", "child-marker",
                    bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "completed", "child-run",
                    ["tool_success"], False, "",
                )
                self.assertEqual(same, marker)
            finally:
                store.close()

    def test_restart_discovers_marker_without_parent_reconcile(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            database = Path(root) / "runtime.sqlite3"
            first = SQLiteRuntimeStore(database)
            try:
                _create_running_batch(first, bundle)
                first.record_engineer_terminal_marker(
                    "web-chat", "batch-marker", "child-marker",
                    bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "failed", "child-run",
                )
            finally:
                first.close()
            second = SQLiteRuntimeStore(database)
            try:
                discovered = second.list_engineer_terminal_markers(
                    "web-chat", "batch-marker")
                self.assertEqual(len(discovered), 1)
                self.assertEqual(discovered[0]["child_id"], "child-marker")
                self.assertEqual(discovered[0]["status"], "failed")
                self.assertEqual(
                    second.get_engineer_batch("batch-marker")["terminal_markers"],
                    discovered,
                )
            finally:
                second.close()

    def test_missing_evidence_marker_keeps_recovery_blocked(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            workspace = Path(root)
            session = ChatSession(
                workspace, adapter=_Model(), executor=_Executor(),
                goal_contract_bundle=bundle,
            )
            try:
                session._goal_proposal = _approved_proposal(bundle)
                _create_running_batch(session.store, bundle)
                session.store.record_engineer_terminal_marker(
                    session.session_id, "batch-marker", "child-marker",
                    bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "completed", "child-run",
                    [], True, "evidence_incomplete",
                )
                session._promote_engineer_terminal_markers()
                child = session.store.get_engineer_batch(
                    "batch-marker")["children"][0]
                self.assertEqual(child["status"], "needs_reconciliation")
                self.assertNotIn("receipt_hash", child)
            finally:
                session.close()

    def test_wrong_binding_marker_is_rejected_before_recovery(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            workspace = Path(root)
            session = ChatSession(
                workspace, adapter=_Model(), executor=_Executor(),
                goal_contract_bundle=bundle,
            )
            try:
                session._goal_proposal = _approved_proposal(bundle)
                _create_running_batch(session.store, bundle)
                with self.assertRaises(RuntimeStoreError):
                    session.store.record_engineer_terminal_marker(
                        session.session_id, "batch-marker", "child-marker",
                        bundle.engineer_envelope.task_id,
                        bundle.engineer_envelope.generation,
                        "f" * 64, "failed", "child-run",
                    )
                self.assertEqual(
                    session.store.list_engineer_terminal_markers(
                        session.session_id, "batch-marker"), [])
                child = session.store.get_engineer_batch(
                    "batch-marker")["children"][0]
                self.assertEqual(child["status"], "running")
                self.assertNotIn("receipt_hash", child)
            finally:
                session.close()

    def test_complete_marker_is_promoted_to_existing_receipt_contract(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            workspace = Path(root)
            session = ChatSession(
                workspace, adapter=_Model(), executor=_Executor(),
                goal_contract_bundle=bundle,
            )
            try:
                session._goal_proposal = _approved_proposal(bundle)
                _create_running_batch(session.store, bundle)
                session.store.record_engineer_terminal_marker(
                    session.session_id, "batch-marker", "child-marker",
                    bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "completed", "child-run",
                    ["tool_success"], False, "",
                )
                session._promote_engineer_terminal_markers()
                child = session.store.get_engineer_batch(
                    "batch-marker")["children"][0]
                self.assertEqual(child["status"], "completed")
                self.assertEqual(child["receipt_authority"], "oi_supervisor")
                self.assertEqual(len(child["receipt_hash"]), 64)
                self.assertEqual(child["grade"]["status"], "accepted")
            finally:
                session.close()

    def test_auto_reconcile_promotes_failed_marker_before_stale_snapshot(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            session = ChatSession(
                Path(root), adapter=_Model(), executor=_Executor(),
                goal_contract_bundle=bundle,
            )
            try:
                session._goal_proposal = _approved_proposal(bundle)
                _create_running_batch(session.store, bundle)
                session.store.record_engineer_terminal_marker(
                    session.session_id, "batch-marker", "child-marker",
                    bundle.engineer_envelope.task_id,
                    bundle.engineer_envelope.generation,
                    bundle.envelope_hash, "failed", "child-run",
                    ["tool_success"], False, "",
                )

                class _StaleSnapshotBridge:
                    dispatcher = SimpleNamespace(_parent_run_id="parent-run")

                    @staticmethod
                    def snapshot():
                        return [{
                            "child_id": "child-marker",
                            "status": "needs_reconciliation",
                        }]

                session.subagent_bridge = _StaleSnapshotBridge()
                session._auto_reconcile_engineer_batches("parent-run")

                batch = session.store.get_engineer_batch("batch-marker")
                child = batch["children"][0]
                self.assertEqual(batch["status"], "failed")
                self.assertEqual(child["status"], "failed")
                self.assertEqual(child["receipt_authority"], "oi_supervisor")
                self.assertNotEqual(child["status"], "cancelled")
            finally:
                session.close()

    def test_parent_reconcile_still_owns_normal_receipt_path(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            store = SQLiteRuntimeStore(Path(root) / "runtime.sqlite3")
            try:
                _create_running_batch(store, bundle)
                reconciled = store.reconcile_engineer_batch(
                    "web-chat", "batch-marker",
                    [{"child_id": "child-marker", "status": "failed"}],
                    expected_status="running",
                    evidence_allowlist={"child-marker": ("tool_success",)},
                    rubric_hashes={"child-marker": "0" * 64},
                    expected_generations={"child-marker": 1},
                )
                child = reconciled["children"][0]
                self.assertEqual(child["status"], "failed")
                self.assertNotIn("terminal_marker", child)
            finally:
                store.close()

    def test_spawned_child_marker_is_promoted_after_parent_reopen(self):
        bundle = _bundle()
        with TemporaryDirectory() as root:
            workspace = Path(root)
            parent = ChatSession(
                workspace, adapter=_Model(), executor=_Executor(),
                goal_contract_bundle=bundle,
            )
            database = workspace / "journal" / "runtime.db"
            try:
                _create_running_batch(parent.store, bundle)
            finally:
                parent.close()

            context = multiprocessing.get_context("spawn")
            child = context.Process(
                target=_run_engineer_terminal_marker_child,
                args=(str(database), bundle.to_dict()),
            )
            child.start()
            try:
                child.join(timeout=30)
                if child.is_alive():
                    child.terminate()
                    child.join(timeout=5)
                    self.fail("spawned marker child did not exit")
                self.assertEqual(child.exitcode, 0)
            finally:
                if child.is_alive():
                    child.terminate()
                    child.join(timeout=5)

            session = ChatSession(
                workspace, adapter=_Model(), executor=_Executor(),
                goal_contract_bundle=bundle,
            )
            try:
                session._goal_proposal = _approved_proposal(bundle)
                markers = session.store.list_engineer_terminal_markers(
                    "web-chat", "batch-marker")
                self.assertEqual(len(markers), 1)
                self.assertEqual(markers[0]["status"], "completed")
                self.assertEqual(markers[0]["run_id"], "child-run")
                self.assertEqual(markers[0]["evidence_refs"], ["tool_success"])

                session._promote_engineer_terminal_markers()
                child_record = session.store.get_engineer_batch(
                    "batch-marker")["children"][0]
                self.assertEqual(child_record["status"], "completed")
                self.assertEqual(
                    child_record["receipt_authority"], "oi_supervisor")
                self.assertEqual(child_record["grade"]["status"], "accepted")
                self.assertEqual(len(child_record["receipt_hash"]), 64)
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
