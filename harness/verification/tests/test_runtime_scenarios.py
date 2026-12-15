from __future__ import annotations

import http.client
import socket
import tempfile
import unittest
import urllib.request
from pathlib import Path
from threading import Event
from unittest.mock import patch

from oi_core import SQLiteRuntimeStore
from harness.verification.bench.scenarios import SCENARIOS, run_scenario


_REQUIRED_CHECKS = {
    "basic": {
        "runtime_completed", "answer_persisted", "sqlite_run_recorded",
    },
    "tools": {
        "tool_run_completed", "fake_tool_called_once", "tool_ledger_committed",
    },
    "compaction": {
        "compaction_runtime_completed", "compaction_event_emitted",
        "compaction_changed_request",
    },
    "retry": {
        "retry_event_observed", "retry_made_second_request", "retry_completed",
    },
    "budget": {
        "attempt_budget_enforced", "token_budget_accounted",
        "token_budget_run_persisted",
    },
    "approval": {
        "approval_waited", "approval_resume_completed",
        "approval_rejected_without_execution",
    },
    "cancel": {
        "cancel_model_request_started", "cancel_event_set_in_flight",
        "runtime_cancelled_in_flight", "cancel_status_persisted",
    },
    "failure": {
        "model_protocol_error", "fake_tool_exception_captured",
        "tool_failure_run_completed",
    },
    "task_resume": {
        "first_generation_checkpointed", "resume_plan_loaded_after_reopen",
        "second_generation_completed", "both_real_runtime_runs_recorded",
    },
    "reconciliation": {
        "simulated_crash_left_running_call", "unknown_side_effect_recovered",
        "task_driver_blocks_unknown_call", "task_reconciliation_state_persisted",
    },
}


class TuiScenarioTests(unittest.TestCase):
    def _network_guards(self):
        denied = AssertionError("离线场景不得发起网络请求")
        return (
            patch.object(socket.socket, "connect", side_effect=denied),
            patch.object(socket.socket, "connect_ex", side_effect=denied),
            patch.object(socket, "create_connection", side_effect=denied),
            patch.object(urllib.request, "urlopen", side_effect=denied),
            patch.object(http.client.HTTPConnection, "request", side_effect=denied),
        )

    def test_each_scenario_passes_every_binary_check_without_network(self):
        self.assertEqual(set(SCENARIOS), set(_REQUIRED_CHECKS))
        with tempfile.TemporaryDirectory() as temp_root:
            root = Path(temp_root)
            for name, required in _REQUIRED_CHECKS.items():
                with self.subTest(scenario=name):
                    guards = self._network_guards()
                    with guards[0] as socket_connect, \
                            guards[1] as socket_connect_ex, \
                            guards[2] as create_connection, \
                            guards[3] as urlopen, \
                            guards[4] as http_request:
                        result = run_scenario(name, root)
                        self.assertEqual(result["name"], name)
                        self.assertTrue(result["passed"], result["detail"])
                        self.assertIsInstance(result["checks"], dict)
                        self.assertTrue(required.issubset(result["checks"]))
                        self.assertTrue(result["checks"])
                        for key, value in result["checks"].items():
                            with self.subTest(scenario=name, check=key):
                                self.assertIs(value, True, result["detail"])
                        self.assertIsInstance(result["db_path"], Path)
                        self.assertTrue(result["db_path"].is_file())
                        self.assertTrue(result["session_id"])
                        for guard in (socket_connect, socket_connect_ex,
                                      create_connection, urlopen, http_request):
                            guard.assert_not_called()

                    store = SQLiteRuntimeStore(result["db_path"])
                    try:
                        self.assertIsNotNone(store.get_session(result["session_id"]))
                    finally:
                        store.close()

    def test_pre_cancelled_scenario_stops_before_creating_a_run(self):
        with tempfile.TemporaryDirectory() as temp_root:
            cancel = Event()
            cancel.set()
            result = run_scenario("basic", Path(temp_root), cancel=cancel)

            self.assertFalse(result["passed"])
            self.assertIs(result["checks"].get("scenario_cancelled"), True)
            self.assertNotIn("runtime_completed", result["checks"])
            store = SQLiteRuntimeStore(result["db_path"])
            try:
                self.assertEqual(store.list_runs(result["session_id"]), [])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
