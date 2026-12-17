"""Synthetic-only tests for the local read-only Worker panel."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.request
from unittest.mock import patch
from typing import Any

from harness.tools.web_chat.server import _is_loopback_host, serve
from harness.tools.web_chat.page import PAGE
from harness.tools.web_chat.worker_slots import (
    project_worker_slots,
    read_worker_slots,
)


class WorkerSlotProjectionTests(unittest.TestCase):
    def test_worker_smoke_projection_is_fixed_safe_and_uses_synthetic_source(self) -> None:
        snapshot = {
            "source": "worker_smoke",
            "state": "running",
            "run_dir": "C:\\synthetic\\private-run",
            "generation_id": "generation-secret",
            "markers": {"secret": "marker-private"},
            "fingerprint": "fingerprint-secret",
            "progress": {"error": "synthetic traceback text"},
            "unknown": "unknown-field-secret",
            "workers": [
                {
                    "worker_id": "worker-5", "state": "running",
                    "mode": "synthetic_backup", "context_tokens": 1234,
                },
                {
                    "worker_id": "worker-1", "state": "preparing",
                    "mode": "synthetic_execution", "alive": True, "pid": 321,
                    "challenge_code": "Q-1", "intent_id": "intent-1",
                    "elapsed_seconds": 1.25, "context_tokens": 9999,
                    "error": "raw worker exception",
                },
                {"worker_id": "worker-2", "state": "completed", "mode": "other"},
                {"worker_id": "worker-3", "state": "cancelled",
                 "mode": "synthetic_backup"},
                {"worker_id": "worker-4", "state": "timed_out",
                 "mode": "synthetic_execution"},
                {"worker_id": "worker-99", "state": "failed",
                 "mode": "synthetic_execution"},
            ],
        }

        view = project_worker_slots(snapshot)

        self.assertEqual(view["source"], "worker_smoke")
        self.assertEqual(view["status"], "running")
        self.assertIsNone(view["active_leases"])
        self.assertIsNone(view["lease_limit"])
        self.assertIsNone(view["tick"])
        self.assertEqual([slot["worker_id"] for slot in view["workers"]], [
            "worker-1", "worker-2", "worker-3", "worker-4", "worker-5",
        ])
        self.assertEqual([slot["state"] for slot in view["workers"]], [
            "preparing", "completed", "cancelled", "timed_out", "running",
        ])
        self.assertEqual(view["workers"][0]["role"], "synthetic_execution")
        self.assertEqual(view["workers"][4]["role"], "synthetic_backup")
        self.assertIsNone(view["workers"][1]["role"])
        self.assertEqual(view["workers"][0]["pid"], 321)
        self.assertIsNone(view["workers"][0]["context_tokens"])
        self.assertIsNone(view["workers"][4]["context_tokens"])
        self.assertEqual(view["workers"][0]["challenge_code"], "Q-1")
        self.assertEqual(view["workers"][0]["intent_id"], "intent-1")

        for state in ("idle", "running", "completed", "failed", "cancelled", "timed_out"):
            with self.subTest(state=state):
                self.assertEqual(project_worker_slots({
                    "source": "worker_smoke", "state": state, "workers": [],
                })["status"], state)
        serialized = json.dumps(view, ensure_ascii=False)
        for excluded in (
            "run_dir", "C:\\synthetic", "generation-secret", "marker-private",
            "fingerprint-secret", "traceback", "raw worker exception",
            "unknown-field-secret", "context_tokens\": 1234",
        ):
            self.assertNotIn(excluded, serialized)

    def test_router_states_and_mode_fallback_are_projected_safely(self) -> None:
        snapshot = {
            "running": True,
            "workers": [
                {"worker_id": "worker-1", "state": "reserve", "mode": "reserve"},
                {"worker_id": "worker-2", "state": "exited", "mode": "solve"},
                {"worker_id": "worker-3", "state": "local", "mode": "local"},
                {"worker_id": "worker-4", "state": "running", "mode": "mystery"},
                {"worker_id": "worker-5", "state": "running", "role": "solver",
                 "mode": "scout"},
            ],
            "command": "synthetic command text",
        }

        view = project_worker_slots(snapshot)

        self.assertEqual([slot["state"] for slot in view["workers"]], [
            "reserve", "exited", "local", "running", "running",
        ])
        self.assertEqual([slot["role"] for slot in view["workers"]], [
            "reserve", "solve", "local", None, "solver",
        ])
        for mode in ("scout", "synthetic_execution", "synthetic_backup"):
            mode_view = project_worker_slots({
                "running": True,
                "workers": [{
                    "worker_id": "worker-1", "state": "running", "mode": mode,
                }],
            })
            self.assertEqual(mode_view["workers"][0]["role"], mode)
        serialized = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("mystery", serialized)
        self.assertNotIn("synthetic command text", serialized)

    @patch("harness.tools.local_chat_router.read_status")
    def test_default_source_reads_patched_parent_router(self, read_status: Any) -> None:
        read_status.return_value = {
            "running": True,
            "workers": [{"worker_id": "worker-1", "state": "local", "mode": "local"}],
        }

        view = read_worker_slots()

        read_status.assert_called_once_with()
        self.assertEqual(view["status"], "running")
        self.assertEqual(view["workers"][0]["state"], "local")
        self.assertEqual(view["workers"][0]["role"], "local")

    def test_fixed_order_and_allowlisted_projection(self) -> None:
        snapshot = {
            "running": True,
            "age_seconds": 0.4,
            "tick": 12,
            "active_leases": 2,
            "active_slots": 2,
            "token": "synthetic-secret",
            "address": "https://synthetic.invalid",
            "command": "synthetic command text",
            "workers": [
                {
                    "worker_id": "worker-5", "state": "idle",
                    "role": "checker", "summary": {"attempts": 4},
                },
                {
                    "worker_id": "worker-2", "state": "running",
                    "role": "solver", "challenge_code": "Q-2",
                    "intent_id": "intent-2", "alive": True, "pid": 24,
                    "elapsed_seconds": 8.25, "work_seconds": 6,
                    "context_tokens": 3200,
                    "summary": {
                        "attempts": 3, "tool_calls": 7,
                        "command": "synthetic command", "text": "synthetic chat",
                    },
                    "file_path": "C:\\synthetic\\private.txt",
                },
                {"worker_id": "worker-1", "state": "scouting"},
                {"worker_id": "worker-4", "state": "running",
                 "challenge_code": "127.0.0.1"},
            ],
        }

        view = project_worker_slots(snapshot)

        self.assertEqual([slot["worker_id"] for slot in view["workers"]], [
            "worker-1", "worker-2", "worker-3", "worker-4", "worker-5",
        ])
        self.assertEqual(view["status"], "running")
        self.assertEqual(view["active_leases"], 2)
        self.assertEqual(view["lease_limit"], 2)
        self.assertEqual(view["max_workers"], 5)
        self.assertEqual(view["workers"][1]["summary"], {
            "attempts": 3, "tool_calls": 7,
        })
        self.assertEqual(view["workers"][2]["state"], "missing")
        self.assertIsNone(view["workers"][2]["role"])
        self.assertIsNone(view["workers"][3]["challenge_code"])
        self.assertEqual(set(view), {
            "status", "reason", "source", "age_seconds", "active_leases",
            "lease_limit", "tick", "max_workers", "workers",
        })
        allowed_slot_fields = {
            "worker_id", "state", "role", "challenge_code", "intent_id",
            "alive", "pid", "elapsed_seconds", "work_seconds",
            "context_tokens", "summary",
        }
        self.assertTrue(all(set(slot) == allowed_slot_fields for slot in view["workers"]))
        serialized = json.dumps(view, ensure_ascii=False)
        for excluded in ("synthetic-secret", "synthetic.invalid", "command text",
                         "private.txt", "synthetic chat"):
            self.assertNotIn(excluded, serialized)

    def test_worker_projection_scales_to_eight_and_twelve_safely(self) -> None:
        for count in (8, 12):
            with self.subTest(count=count):
                raw_workers = [
                    {"worker_id": f"worker-{index}", "state": "running",
                     "summary": {"attempts": index, "secret": "must-not-pass"}}
                    for index in range(1, count + 1)
                ]
                raw_workers.extend([
                    {"worker_id": "worker-8", "state": "failed"},
                    {"worker_id": "worker-01", "state": "running"},
                    {"worker_id": "worker-65", "state": "running"},
                    {"worker_id": "worker-999", "state": "running"},
                    {"worker_id": "worker-1\n", "state": "running"},
                ])
                view = project_worker_slots({
                    "running": True, "max_workers": count,
                    "active_slots": 1, "lease_limit": 3,
                    "active_leases": 1, "workers": raw_workers,
                    "environment": "private",
                })
                self.assertEqual(view["max_workers"], count)
                self.assertEqual(len(view["workers"]), count)
                self.assertEqual(view["lease_limit"], 1)
                self.assertEqual(view["active_leases"], 1)
                self.assertEqual(view["workers"][0]["state"], "running")
                serialized = json.dumps(view)
                self.assertNotIn("must-not-pass", serialized)
                self.assertNotIn("environment", serialized)

    def test_lease_limit_falls_back_to_safe_snapshot_lease_limit(self) -> None:
        view = project_worker_slots({
            "running": True, "max_workers": 8,
            "active_slots": 4, "lease_limit": 2, "workers": [],
        })
        self.assertEqual(view["lease_limit"], 2)

    def test_stale_missing_and_invalid_values_are_explicit(self) -> None:
        view = project_worker_slots({
            "running": False,
            "reason": "router_status_stale",
            "age_seconds": float("inf"),
            "tick": "12",
            "active_leases": "2",
            "workers": [{
                "worker_id": "worker-3", "state": "Traceback secret",
                "role": "command with secret", "challenge_code": "https://secret.invalid",
                "intent_id": "C:\\secret", "alive": "yes", "pid": False,
                "elapsed_seconds": float("nan"), "work_seconds": -1,
                "context_tokens": True,
                "summary": {"attempts": True, "tool_calls": float("inf")},
                "exception": "synthetic secret text",
            }],
        })

        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["reason"], "router_status_stale")
        self.assertIsNone(view["age_seconds"])
        self.assertIsNone(view["tick"])
        self.assertIsNone(view["active_leases"])
        self.assertEqual(len(view["workers"]), 5)
        slot = view["workers"][2]
        self.assertEqual(slot["state"], "unknown")
        for field in ("role", "challenge_code", "intent_id", "alive", "pid",
                      "elapsed_seconds", "work_seconds", "context_tokens"):
            self.assertIsNone(slot[field])
        self.assertEqual(slot["summary"], {})
        for other in (view["workers"][0], view["workers"][1],
                      view["workers"][3], view["workers"][4]):
            self.assertEqual(other["state"], "missing")
        serialized = json.dumps(view, ensure_ascii=False)
        for excluded in ("secret", "Traceback", "https://", "synthetic"):
            self.assertNotIn(excluded, serialized)

    def test_missing_snapshot_and_source_exception_keep_five_slots(self) -> None:
        missing = project_worker_slots({
            "running": False, "reason": "router_status_missing", "workers": [],
        })
        self.assertEqual(missing["status"], "unavailable")
        self.assertIsNone(missing["active_leases"])
        self.assertTrue(all(slot["state"] == "no_snapshot" for slot in missing["workers"]))

        def fail() -> Any:
            raise RuntimeError("synthetic secret exception")

        unavailable = read_worker_slots(fail)
        self.assertEqual(unavailable["reason"], "status_read_failed")
        self.assertEqual(len(unavailable["workers"]), 5)
        self.assertTrue(all(slot["state"] == "unavailable"
                            for slot in unavailable["workers"]))
        self.assertNotIn("synthetic secret", json.dumps(unavailable))


class _FakeSession:
    def __init__(self) -> None:
        self.snapshot_calls = 0
        self.started: list[str] = []
        self.busy = False

    def snapshot(self) -> dict[str, Any]:
        self.snapshot_calls += 1
        return {"status": "idle", "messages": []}

    def start_run(self, message: str) -> bool:
        self.started.append(message)
        return True


class _FakeManager:
    def __init__(self) -> None:
        self.active = _FakeSession()
        self.snapshot_calls = 0

    def snapshot(self) -> dict[str, Any]:
        self.snapshot_calls += 1
        return {"active_id": "synthetic-session"}


class WorkerSlotHTTPTests(unittest.TestCase):
    def test_page_mounts_dynamic_safe_worker_panel(self) -> None:
        # Router 槽位不再占独立页签：它只作为 header 目标选择器里的只读分组出现，
        # 模型派生的 worker 才是可点进去看对话/轨迹/日志/状态的目标。
        self.assertNotIn('data-pane="worker-slots"', PAGE)
        self.assertNotIn('id="pane-worker-slots"', PAGE)
        self.assertNotIn('id="worker-slots-list"', PAGE)
        self.assertNotIn('data-pane="subagents"', PAGE)
        self.assertNotIn('id="subagent-list"', PAGE)
        self.assertNotIn("__WEB_CHAT_WORKER_SLOTS_", PAGE)
        self.assertNotIn('data-worker-id="worker-', PAGE)
        for removed in (
            'id="panel"', 'id="panel-toggle"', 'id="split-aside"',
            'id="view-target"', 'id="log-list"', 'id="u-out"',
        ):
            self.assertNotIn(removed, PAGE)
        for text in (
            'id="target-btn"', 'id="target-popover"', 'id="view-tabs"',
            "Router 槽位（只读）", "/api/router/status", "oiRouterSlots",
            'data-view="trajectory"', 'data-view="logs"', 'data-view="state"',
            'id="metric-strip"', 'id="usage-strip"', 'id="model-picker"',
            'id="stats-trigger"', 'id="stats-popover"', 'id="effort-picker"',
            'id="model-picker-wrap"', 'id="root-log-toolbar"', 'id="event-list"',
            'id="sessions-toggle"', 'id="target-stop"',
        ):
            self.assertIn(text, PAGE)

    def test_loopback_get_query_and_chat_route_remain_isolated(self) -> None:
        manager = _FakeManager()
        source_calls: list[int] = []

        def source() -> dict[str, Any]:
            source_calls.append(1)
            return {
                "running": True,
                "workers": [{"worker_id": "worker-4", "state": "running"}],
            }

        server = serve(manager, "127.0.0.1", 0, worker_status_source=source)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/api/router/status?view=synthetic", timeout=3) as response:
                status = json.loads(response.read())
            self.assertEqual(status["workers"][3]["state"], "running")
            self.assertEqual(len(status["workers"]), 5)
            self.assertEqual(source_calls, [1])
            self.assertEqual(manager.snapshot_calls, 0)
            self.assertEqual(manager.active.snapshot_calls, 0)

            with urllib.request.urlopen(base + "/api/state?view=synthetic", timeout=3) as response:
                chat_state = json.loads(response.read())
            self.assertEqual(chat_state["status"], "idle")
            self.assertEqual(manager.snapshot_calls, 1)
            self.assertEqual(source_calls, [1])

            request = urllib.request.Request(
                base + "/api/chat?view=synthetic",
                data=json.dumps({"message": "synthetic chat", "mode": "send"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=3) as response:
                chat_reply = json.loads(response.read())
            self.assertTrue(chat_reply["accepted"])
            self.assertEqual(manager.active.started, ["synthetic chat"])
            self.assertEqual(source_calls, [1])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_http_status_route_injects_and_projects_synthetic_snapshot(self) -> None:
        manager = _FakeManager()
        source_calls: list[int] = []
        fixture_snapshot = {
            "source": "worker_smoke", "state": "completed",
            "run_dir": "C:\\synthetic\\private-run",
            "generation_id": "generation-secret", "markers": {"secret": "private"},
            "workers": [
                {
                    "worker_id": f"worker-{index}", "state": "completed",
                    "mode": "synthetic_execution" if index <= 3 else "synthetic_backup",
                    "pid": 40000 + index, "alive": False, "context_tokens": 42,
                }
                for index in range(1, 6)
            ],
        }

        def source() -> dict[str, Any]:
            source_calls.append(1)
            return fixture_snapshot

        server = serve(manager, "127.0.0.1", 0, worker_status_source=source)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/api/router/status", timeout=3) as response:
                body = response.read()
                status = json.loads(body)
            self.assertEqual(status["source"], "worker_smoke")
            self.assertEqual(status["status"], "completed")
            self.assertEqual(len(status["workers"]), 5)
            self.assertEqual(status["workers"][0]["role"], "synthetic_execution")
            self.assertIsNone(status["workers"][0]["context_tokens"])
            self.assertIsNone(status["lease_limit"])
            self.assertEqual(source_calls, [1])
            for excluded in ("private-run", "generation-secret", "markers", "private"):
                self.assertNotIn(excluded, body.decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_status_route_is_loopback_only(self) -> None:
        self.assertTrue(_is_loopback_host("127.0.0.1"))
        self.assertTrue(_is_loopback_host("localhost"))
        self.assertTrue(_is_loopback_host("::1"))
        self.assertFalse(_is_loopback_host("0.0.0.0"))
        self.assertFalse(_is_loopback_host("192.0.2.20"))


if __name__ == "__main__":
    unittest.main()
