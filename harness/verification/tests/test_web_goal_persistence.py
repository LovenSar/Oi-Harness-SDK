"""Web Goal projection persistence and restart recovery gates."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

from oi_core.contracts import ModelResponse
from harness.tools.web_chat.server import ChatSession


class _Model:
    output_token_limit = 1024

    def __init__(self):
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        return ModelResponse(
            text="done",
            history_items=({"role": "assistant", "content": "done"},),
        )

    def complete_with_context(self, messages, request_context):
        return self.complete(messages)

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class _Executor:
    def execute(self, call):
        return "ok"


def _wait_idle(session: ChatSession) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not session.busy:
            return
        time.sleep(0.01)
    raise AssertionError("session did not become idle")


class WebGoalPersistenceTests(unittest.TestCase):
    def test_idle_observation_sees_persisted_goal_projection(self):
        """busy=False is published only after goal.json matches durable state."""
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            mismatches: list[tuple[str, str]] = []
            original_publish = first._publish_goal_state
            goal_path = workspace / "journal" / "goal.json"
            durable_path = workspace / "journal" / "goal-state.json"

            def publish_and_probe():
                if not first.busy and goal_path.is_file() and durable_path.is_file():
                    projection = json.loads(goal_path.read_text(encoding="utf-8"))
                    durable = json.loads(durable_path.read_text(encoding="utf-8"))
                    projection_ref = projection.get("goal", {}).get("checkpoint_ref", "")
                    durable_ref = durable.get("checkpoint_ref", "")
                    if projection_ref != durable_ref:
                        mismatches.append((projection_ref, durable_ref))
                return original_publish()

            first._publish_goal_state = publish_and_probe
            try:
                result = first.goal_action({
                    "action": "start",
                    "objective": "persist before idle",
                    "acceptance": "response is recorded",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
                self.assertEqual(mismatches, [])
            finally:
                first.close()

    def test_unverified_goal_survives_new_chat_session(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                result = first.goal_action({
                    "action": "start",
                    "objective": "persist goal",
                    "acceptance": "response is recorded",
                })
                self.assertTrue(result["ok"])
                _wait_idle(first)
                goal_path = workspace / "journal" / "goal.json"
                self.assertTrue(goal_path.is_file())
                durable_goal = json.loads(
                    (workspace / "journal" / "goal-state.json").read_text(encoding="utf-8")
                )
                projection = json.loads(goal_path.read_text(encoding="utf-8"))
                goal_id = durable_goal["goal_id"]
                request_id = f"web-goal-request:{first.session_id}:{goal_id}"
                task = first.store.task_by_request(first.session_id, request_id)
                self.assertIsNotNone(task)
                self.assertTrue(durable_goal["checkpoint_ref"])
                self.assertEqual(
                    projection["goal"]["checkpoint_ref"],
                    durable_goal["checkpoint_ref"],
                )
                self.assertEqual(
                    task["checkpoint_ref"], durable_goal["checkpoint_ref"]
                )
                self.assertNotIn("RAW_TOOL_OUTPUT", goal_path.read_text(encoding="utf-8"))
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertIsNotNone(goal)
                self.assertEqual(goal["objective"], "persist goal")
                self.assertEqual(goal["status"], "paused")
                self.assertNotEqual(goal["status"], "needs_reconciliation")
                self.assertEqual(goal["next_action"], "verify")
                projection = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )
                durable_goal = json.loads(
                    (workspace / "journal" / "goal-state.json").read_text(encoding="utf-8")
                )
                task = second.store.task_by_request(second.session_id, request_id)
                self.assertIsNotNone(task)
                self.assertTrue(goal["checkpoint_ref"])
                self.assertEqual(
                    goal["checkpoint_ref"], projection["goal"]["checkpoint_ref"]
                )
                self.assertEqual(goal["checkpoint_ref"], durable_goal["checkpoint_ref"])
                self.assertEqual(goal["checkpoint_ref"], task["checkpoint_ref"])
            finally:
                second.close()

    def test_active_goal_becomes_recovery_required_after_restart(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-restart",
                    "objective": "resume goal",
                    "acceptance": "checkpoint exists",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 1,
                    "generation": 2,
                    "checkpoint_ref": "cp-1",
                    "evidence_refs": ["evidence:1"],
                    "owner": "advisor",
                    "run_id": "run-1",
                    "reason": "",
                    "can_resume": False,
                }
                first._publish_goal_state()
                payload = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )
                self.assertEqual(payload["goal"]["goal_id"], "goal-restart")
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "recovery_required")
                self.assertEqual(goal["next_action"], "recover")
                self.assertTrue(goal["can_resume"])
            finally:
                second.close()

    def test_goal_state_fallback_restores_projection_when_ui_cache_missing(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-durable-fallback",
                    "objective": "restore from durable state",
                    "acceptance": "status is visible",
                    "status": "paused",
                    "phase": "verification",
                    "next_action": "verify",
                    "beat_count": 2,
                    "generation": 1,
                    "checkpoint_ref": "cp-durable",
                    "evidence_refs": ["evidence:durable"],
                    "owner": "advisor",
                    "run_id": "run-durable",
                    "reason": "awaiting_verification",
                    "can_resume": True,
                }
                first._publish_goal_state()
                journal = workspace / "journal"
                projection = journal / "goal.json"
                payload = json.loads(projection.read_text(encoding="utf-8"))
                (journal / "goal-state.json").write_text(
                    json.dumps(payload["goal"], ensure_ascii=False), encoding="utf-8"
                )
                projection.replace(journal / "goal.json.saved")
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["goal_id"], "goal-durable-fallback")
                self.assertEqual(goal["status"], "paused")
                self.assertEqual(goal["checkpoint_ref"], "cp-durable")
                self.assertEqual(goal["evidence_refs"], ["evidence:durable"])
            finally:
                second.close()

    def test_malformed_durable_goal_state_is_rejected_without_starting_goal(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-malformed-durable",
                    "objective": "malformed durable state",
                    "acceptance": "must not run",
                    "status": "paused",
                    "phase": "verification",
                    "next_action": "verify",
                    "beat_count": 1,
                    "generation": 1,
                    "checkpoint_ref": "",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "",
                    "reason": "",
                    "can_resume": True,
                }
                first._publish_goal_state()
                journal = workspace / "journal"
                payload = json.loads(
                    (journal / "goal.json").read_text(encoding="utf-8")
                )
                payload["goal"]["beat_count"] = "abc"
                payload["goal"]["evidence_refs"] = 1
                (journal / "goal-state.json").write_text(
                    json.dumps(payload["goal"]), encoding="utf-8"
                )
                (journal / "goal.json").replace(journal / "goal.json.saved")
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                self.assertIsNone(second.goal_snapshot()["goal"])
            finally:
                second.close()

    def test_malformed_ui_projection_falls_back_to_valid_durable_state(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-ui-cache-corrupt",
                    "objective": "recover durable state",
                    "acceptance": "status is visible",
                    "status": "paused",
                    "phase": "verification",
                    "next_action": "verify",
                    "beat_count": 1,
                    "generation": 1,
                    "checkpoint_ref": "cp-ui",
                    "evidence_refs": ["evidence:ui"],
                    "owner": "advisor",
                    "run_id": "",
                    "reason": "",
                    "can_resume": True,
                }
                first._publish_goal_state()
                journal = workspace / "journal"
                payload = json.loads(
                    (journal / "goal.json").read_text(encoding="utf-8")
                )
                (journal / "goal-state.json").write_text(
                    json.dumps(payload["goal"], ensure_ascii=False), encoding="utf-8"
                )
                (journal / "goal.json").write_text(
                    json.dumps({"schema": 1, "session_id": first.session_id}),
                    encoding="utf-8",
                )
            finally:
                first.close()

            second = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["goal_id"], "goal-ui-cache-corrupt")
                self.assertEqual(goal["checkpoint_ref"], "cp-ui")
            finally:
                second.close()

    def test_restart_reconciles_lower_beat_task_binding_mismatch(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            goal_id = "goal-low-beat-task-binding"
            task_id = "right-task"
            request_id = f"web-goal-request:web-chat:{goal_id}"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": goal_id,
                    "objective": "reject stale task binding",
                    "acceptance": "task binding must reconcile before recovery",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 5,
                    "generation": 1,
                    "checkpoint_ref": "cp-projection",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-old",
                    "reason": "stale projection",
                    "can_resume": False,
                    "execution": None,
                    "task_id": "wrong-task",
                    "task_status": "running",
                    "task_generation": 2,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="running", checkpoint_ref="cp-durable",
                )
                first.store.renew_task_generation(task_id, status="running")
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 3,
                    "reason": "in_progress",
                    "checkpoint_ref": "cp-durable",
                    "task_id": task_id,
                    "task_generation": 2,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(
                workspace, adapter=resumed_model, executor=_Executor()
            )
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "needs_reconciliation")
                self.assertEqual(goal["reason"], "task_binding_mismatch")
                self.assertEqual(goal["beat_count"], 3)
                self.assertEqual(resumed_model.calls, 0)
            finally:
                second.close()

    def test_restart_requires_task_binding_when_snapshot_task_ids_missing(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            goal_id = "goal-missing-task-binding"
            task_id = "bound-task"
            request_id = f"web-goal-request:web-chat:{goal_id}"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": goal_id,
                    "objective": "reject missing task binding",
                    "acceptance": "both snapshots must bind the SQLite task",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 3,
                    "generation": 1,
                    "checkpoint_ref": "cp-projection",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-old",
                    "reason": "stale projection",
                    "can_resume": False,
                    "execution": None,
                    "task_id": None,
                    "task_status": "running",
                    "task_generation": 2,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="running", checkpoint_ref="cp-durable",
                )
                first.store.renew_task_generation(task_id, status="running")
                projection = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )
                projection["goal"].pop("task_id", None)
                (workspace / "journal" / "goal.json").write_text(
                    json.dumps(projection, ensure_ascii=False), encoding="utf-8"
                )
                durable = dict(projection["goal"])
                durable.update({
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 3,
                    "reason": "in_progress",
                    "checkpoint_ref": "cp-durable",
                    "task_generation": 2,
                })
                durable.pop("task_id", None)
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(
                workspace, adapter=resumed_model, executor=_Executor()
            )
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "needs_reconciliation")
                self.assertEqual(goal["reason"], "task_binding_mismatch")
                self.assertEqual(resumed_model.calls, 0)
            finally:
                second.close()

    def test_restart_fills_empty_projection_checkpoint_from_consistent_durable_state(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            goal_id = "goal-checkpoint-binding-repair"
            task_id = "checkpoint-bound-task"
            request_id = f"web-goal-request:web-chat:{goal_id}"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": goal_id,
                    "objective": "repair an empty projection checkpoint",
                    "acceptance": "consistent durable and task checkpoints are authoritative",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 2,
                    "generation": 1,
                    "checkpoint_ref": "",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-old",
                    "reason": "in_progress",
                    "can_resume": False,
                    "execution": None,
                    "task_id": task_id,
                    "task_status": "running",
                    "task_generation": 2,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="running", checkpoint_ref="cp-consistent",
                )
                first.store.renew_task_generation(task_id, status="running")
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 2,
                    "reason": "in_progress",
                    "checkpoint_ref": "cp-consistent",
                    "task_id": task_id,
                    "task_generation": 2,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(workspace, adapter=resumed_model, executor=_Executor())
            try:
                goal = second.goal_snapshot()["goal"]
                task = second.store.task_by_request(second.session_id, request_id)
                self.assertEqual(goal["status"], "recovery_required")
                self.assertEqual(goal["checkpoint_ref"], "cp-consistent")
                self.assertEqual(goal["task_id"], task_id)
                self.assertEqual(goal["task_generation"], 2)
                self.assertIsNotNone(task)
                self.assertEqual(task["checkpoint_ref"], "cp-consistent")
                self.assertEqual(resumed_model.calls, 0)
            finally:
                second.close()

    def test_restart_reconciles_checkpoint_ref_mismatch_after_sqlite_commit(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            goal_id = "goal-checkpoint-binding-mismatch"
            task_id = "checkpoint-bound-task"
            request_id = f"web-goal-request:web-chat:{goal_id}"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": goal_id,
                    "objective": "reject stale checkpoint binding",
                    "acceptance": "checkpoint binding must reconcile before recovery",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 2,
                    "generation": 1,
                    "checkpoint_ref": "cp-old",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-old",
                    "reason": "in_progress",
                    "can_resume": False,
                    "execution": None,
                    "task_id": task_id,
                    "task_status": "running",
                    "task_generation": 2,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="running", checkpoint_ref="cp-new",
                )
                first.store.renew_task_generation(task_id, status="running")
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 2,
                    "reason": "in_progress",
                    "checkpoint_ref": "cp-old",
                    "task_id": task_id,
                    "task_generation": 2,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(
                workspace, adapter=resumed_model, executor=_Executor()
            )
            try:
                goal = second.goal_snapshot()["goal"]
                task = second.store.task_by_request(second.session_id, request_id)
                self.assertEqual(goal["status"], "needs_reconciliation")
                self.assertEqual(goal["reason"], "checkpoint_ref_mismatch")
                self.assertEqual(resumed_model.calls, 0)
                self.assertFalse(second.busy)
                self.assertEqual(goal["checkpoint_ref"], "cp-old")
                self.assertEqual(goal["task_id"], task_id)
                self.assertEqual(goal["task_generation"], 2)
                self.assertEqual(goal["task_status"], "running")
                self.assertIsNotNone(task)
                self.assertEqual(task["generation"], 2)
                self.assertEqual(task["status"], "running")
                self.assertEqual(task["checkpoint_ref"], "cp-new")
            finally:
                second.close()

    def test_restart_accepts_budget_status_alias(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            goal_id = "goal-budget-status-alias"
            task_id = "budget-task"
            request_id = f"web-goal-request:web-chat:{goal_id}"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": goal_id,
                    "objective": "restore budget state",
                    "acceptance": "budget status remains actionable",
                    "status": "budget_exceeded",
                    "phase": "budget",
                    "next_action": "revise_budget",
                    "beat_count": 5,
                    "generation": 1,
                    "checkpoint_ref": "cp-budget-durable",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-budget",
                    "reason": "budget limit reached",
                    "can_resume": True,
                    "execution": None,
                    "task_id": task_id,
                    "task_status": "failed",
                    "task_generation": 2,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="running", checkpoint_ref="cp-budget-durable",
                )
                first.store.renew_task_generation(task_id, status="failed")
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "budget_exhausted",
                    "phase": "budget",
                    "next_action": "revise_budget",
                    "beat_count": 3,
                    "reason": "budget exhausted",
                    "checkpoint_ref": "cp-budget-durable",
                    "task_id": task_id,
                    "task_generation": 2,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(
                workspace, adapter=resumed_model, executor=_Executor()
            )
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "budget_exceeded")
                self.assertEqual(goal["phase"], "budget")
                self.assertEqual(goal["next_action"], "revise_budget")
                self.assertEqual(goal["beat_count"], 5)
                self.assertEqual(goal["task_id"], task_id)
                self.assertEqual(goal["task_generation"], 2)
                self.assertEqual(goal["task_status"], "failed")
                self.assertNotEqual(goal["status"], "needs_reconciliation")
                self.assertEqual(resumed_model.calls, 0)
            finally:
                second.close()

    def test_restart_reconciles_terminal_projection_to_active_durable_task(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            task_id = "web-goal-task:web-chat:goal-active-durable"
            request_id = "web-goal-request:web-chat:goal-active-durable"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-active-durable",
                    "objective": "restore active durable goal",
                    "acceptance": "durable task remains authoritative",
                    "status": "completed",
                    "phase": "done",
                    "next_action": "",
                    "beat_count": 3,
                    "generation": 1,
                    "checkpoint_ref": "cp-durable",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-old",
                    "reason": "stale projection",
                    "can_resume": False,
                    "execution": None,
                    "task_id": task_id,
                    "task_status": "running",
                    "task_generation": 2,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="running", checkpoint_ref="cp-durable",
                )
                first.store.renew_task_generation(task_id, status="running")
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 2,
                    "reason": "in_progress",
                    "checkpoint_ref": "cp-durable",
                    "task_id": task_id,
                    "task_generation": 2,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(
                workspace, adapter=resumed_model, executor=_Executor()
            )
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertNotEqual(goal["status"], "completed")
                self.assertEqual(goal["status"], "recovery_required")
                self.assertEqual(goal["beat_count"], 2)
                self.assertEqual(goal["checkpoint_ref"], "cp-durable")
                self.assertEqual(goal["task_id"], task_id)
                self.assertEqual(goal["task_generation"], 2)
                self.assertEqual(goal["task_status"], "running")
                self.assertFalse(second.busy)
                self.assertEqual(resumed_model.calls, 0)
            finally:
                second.close()

    def test_restart_converges_old_running_projection_to_completed_durable_task(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            task_id = "web-goal-task:web-chat:goal-completed-durable"
            request_id = "web-goal-request:web-chat:goal-completed-durable"
            first = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                first._goal = {
                    "goal_id": "goal-completed-durable",
                    "objective": "restore completed durable goal",
                    "acceptance": "completed task is final",
                    "status": "running",
                    "phase": "run",
                    "next_action": "model_run",
                    "beat_count": 2,
                    "generation": 1,
                    "checkpoint_ref": "cp-completed",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-old",
                    "reason": "stale projection",
                    "can_resume": False,
                    "execution": None,
                    "task_id": task_id,
                    "task_status": "completed",
                    "task_generation": 1,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                first._publish_goal_state()
                first.store.create_task(
                    first.session_id, task_id, request_id, {},
                    status="completed", checkpoint_ref="cp-completed",
                )
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "completed",
                    "phase": "done",
                    "next_action": "",
                    "reason": "verified",
                    "checkpoint_ref": "cp-completed",
                    "task_id": task_id,
                    "task_generation": 1,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )
            finally:
                first.close()

            resumed_model = _Model()
            second = ChatSession(
                workspace, adapter=resumed_model, executor=_Executor()
            )
            try:
                goal = second.goal_snapshot()["goal"]
                self.assertEqual(goal["status"], "completed")
                self.assertFalse(second.busy)
                self.assertEqual(resumed_model.calls, 0)
                self.assertEqual(goal["task_id"], task_id)
                self.assertEqual(goal["task_generation"], 1)
                self.assertEqual(goal["task_status"], "completed")
            finally:
                second.close()

    def test_runner_finish_repairs_stale_projection_after_durable_completion(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root)
            session = ChatSession(workspace, adapter=_Model(), executor=_Executor())
            try:
                task_id = "web-goal-task:web-chat:goal-finish-repair"
                request_id = "web-goal-request:web-chat:goal-finish-repair"
                session._goal = {
                    "goal_id": "goal-finish-repair",
                    "objective": "repair finished projection",
                    "acceptance": "durable completion is reflected",
                    "status": "needs_reconciliation",
                    "phase": "reconciliation",
                    "next_action": "reconcile",
                    "beat_count": 1,
                    "generation": 1,
                    "checkpoint_ref": "cp-finish",
                    "evidence_refs": [],
                    "owner": "advisor",
                    "run_id": "run-finish",
                    "reason": "goal_state_write_failed",
                    "can_resume": True,
                    "execution": {},
                    "task_id": task_id,
                    "task_status": "needs_reconciliation",
                    "task_generation": 1,
                    "contract_bound": False,
                    "intent_hash": "",
                    "envelope_hash": "",
                    "handoff_id": "",
                    "last_grade": None,
                }
                session._publish_goal_state()
                session.store.create_task(
                    session.session_id, task_id, request_id, {},
                    status="completed", checkpoint_ref="cp-finish",
                )
                durable = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                durable.update({
                    "status": "completed",
                    "phase": "done",
                    "next_action": "",
                    "reason": "verified",
                    "task_id": task_id,
                    "task_status": "completed",
                    "task_generation": 1,
                })
                (workspace / "journal" / "goal-state.json").write_text(
                    json.dumps(durable, ensure_ascii=False), encoding="utf-8"
                )

                session._goal_runner_finished({
                    "status": "needs_reconciliation",
                    "reason": "goal_state_write_failed",
                    "task_id": task_id,
                    "task_status": "needs_reconciliation",
                    "generation": 1,
                    "run_id": "run-finish",
                })

                projection = json.loads(
                    (workspace / "journal" / "goal.json").read_text(encoding="utf-8")
                )["goal"]
                self.assertEqual(projection["status"], "completed")
                self.assertEqual(projection["phase"], "done")
                self.assertEqual(projection["task_status"], "completed")
            finally:
                session.close()


if __name__ == "__main__":
    unittest.main()
