"""Read-only Router worker projection and web-console routing tests."""
from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any
from unittest.mock import patch

from harness.tools.web_chat import router_worker_view
from harness.tools.web_chat.server import serve


def _sample_trace() -> dict[str, Any]:
    return {
        "available": True,
        "source": "worker",
        "session_id": "runtime-session-1",
        "worker_id": "worker-2",
        "challenge_code": "a-07",
        "worker_state": "running",
        "events": [
            {
                "seq": 1, "run_id": "run-1", "turn": 1, "time": 100.0,
                "kind": "model_started",
                "summary": "model start",
                "data": {"estimated_request_tokens": 500},
            },
            {
                "seq": 2, "run_id": "run-1", "turn": 1, "time": 102.0,
                "kind": "model_completed",
                "summary": "model reply",
                "data": {
                    "duration_seconds": 2.0, "input_tokens": 500,
                    "output_tokens": 50, "ttft_seconds": 0.3,
                    "request_attempts": 2, "finish_reason": "stop",
                    "reasoning": "inspect the service", "text": "found the leak",
                    "metrics": {"cache_read_tokens": 100},
                    "blocked": False,
                },
            },
            {
                "seq": 3, "run_id": "run-1", "turn": 1, "time": 103.0,
                "kind": "tool_started",
                "summary": "bash start",
                "data": {"call_id": "call-1", "name": "bash",
                         "arguments": {"command": "ls"}},
            },
            {
                "seq": 4, "run_id": "run-1", "turn": 1, "time": 104.0,
                "kind": "tool_completed",
                "summary": "bash completed",
                "data": {
                    "call_id": "call-1", "name": "bash", "status": "completed",
                    "duration_seconds": 1.0, "output_preview": "app.py",
                },
            },
            {
                "seq": 5, "run_id": "run-1", "turn": 1, "time": 105.0,
                "kind": "run_finished",
                "summary": "run finished",
                "data": {"status": "completed", "duration_seconds": 5.0},
            },
            {
                "seq": 6, "run_id": "run-2", "turn": 1, "time": 200.0,
                "kind": "model_completed",
                "summary": "second run",
                "data": {
                    "duration_seconds": 1.5, "input_tokens": 20,
                    "output_tokens": 10, "text": "second answer",
                },
            },
            {
                "seq": 7, "run_id": "run-2", "turn": 1, "time": 201.0,
                "kind": "runtime_error",
                "summary": "upstream timeout",
                "data": {"secret": "must-not-render"},
            },
        ],
    }


class RouterWorkerSnapshotTests(unittest.TestCase):
    def test_snapshot_maps_safe_worker_conversation_logs_and_state(self) -> None:
        detail = {
            "available": True,
            "worker": {
                "worker_id": "worker-2", "state": "running", "mode": "solve",
                "challenge_code": "a-07", "intent_id": "intent-2",
                "alive": True, "pid": 1234,
                "work_dir": "C:\\synthetic\\private-worker",
                "elapsed_seconds": 12.5, "work_seconds": 40.0,
                "context_tokens": 3200,
                "summary": {"attempts": 2, "tool_calls": 5,
                            "command": "private command"},
                "token": "private-token",
            },
            "conversation": [
                {"ordinal": 1, "role": "assistant", "content": "working on it"},
                {"ordinal": 2, "role": "tool", "content": "ok"},
            ],
            "stats": {
                "attempts": 2, "model_calls": 3, "tool_calls": 5,
                "input_tokens": 800, "output_tokens": 120,
                "ttft_seconds": 0.4, "secret": "private-stat",
            },
            "worker_log": "private log",
            "notes": "private notes",
            "related_events": [{"secret": "private event"}],
        }
        nodes = [{"id": "root", "name": "主会话", "role": "root", "status": "idle"}]
        with patch.object(router_worker_view.router_console, "worker_detail",
                          return_value=detail) as detail_call, \
                patch.object(router_worker_view.router_console, "worker_trace_page",
                             return_value=_sample_trace()) as trace_call:
            payload = router_worker_view.snapshot(
                "router:worker-2", web_nodes=nodes)

        detail_call.assert_called_once_with("worker-2", limit=120)
        trace_call.assert_called_once_with("worker-2", 0, 500)
        self.assertEqual(payload["state"], "ok")
        self.assertEqual(payload["selected"], "router:worker-2")
        self.assertEqual(payload["nodes"], nodes)
        self.assertEqual(payload["target"]["name"], "worker-2")
        self.assertEqual(payload["target"]["role"], "router-worker")
        self.assertEqual(payload["target"]["status"], "running")
        self.assertEqual(payload["target"]["seconds"], 12.5)
        self.assertEqual(payload["conversation"], [
            {"role": "assistant", "content": "working on it", "chars": 13,
             "truncated": False, "thinking": "", "tools": []},
            {"role": "tool", "content": "ok", "chars": 2,
             "truncated": False, "thinking": "", "tools": []},
        ])
        worker_state = payload["session"]["router_worker"]
        self.assertEqual(worker_state["challenge_code"], "a-07")
        self.assertEqual(worker_state["summary"], {"attempts": 2, "tool_calls": 5})
        self.assertEqual(payload["session"]["stats"]["input_tokens"], 800)
        self.assertEqual(len(payload["logs"]), 7)
        self.assertEqual(payload["logs"][0]["kind"], "model_started")
        serialized = json.dumps(payload, ensure_ascii=False)
        for excluded in (
            "private-worker", "private command", "private-token",
            "private-stat", "private log", "private notes", "private event",
            "must-not-render",
        ):
            self.assertNotIn(excluded, serialized)

    def test_invalid_or_missing_worker_does_not_fabricate_a_target(self) -> None:
        nodes = [{"id": "root"}]
        invalid = router_worker_view.snapshot("router:worker-99", web_nodes=nodes)
        self.assertEqual(invalid["state"], "not_found")
        self.assertEqual(invalid["nodes"], nodes)

        with patch.object(router_worker_view.router_console, "worker_detail",
                          return_value={"available": False, "reason": "worker_not_found"}):
            missing = router_worker_view.snapshot("router:worker-9")
        self.assertEqual(missing["state"], "not_found")
        self.assertEqual(missing["reason"], "worker_not_found")
        self.assertNotIn("target", missing)


class RouterWorkerTrajectoryTests(unittest.TestCase):
    def test_trajectory_keeps_runs_separate_and_projects_thinking_tools(self) -> None:
        with patch.object(router_worker_view.router_console, "worker_trace_page",
                          return_value=_sample_trace()) as trace_call:
            payload = router_worker_view.trajectory("router:worker-2")

        trace_call.assert_called_once_with("worker-2", 0, 1000)
        self.assertTrue(payload["available"])
        self.assertTrue(payload["active"])
        self.assertEqual(len(payload["runs"]), 2)
        first, second = payload["runs"]
        self.assertEqual(first["run_id"], "run-1")
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["summary"]["duration_seconds"], 5.0)
        self.assertEqual(len(first["turns"]), 1)
        turn = first["turns"][0]
        self.assertEqual(turn["model_status"], "completed")
        self.assertEqual(turn["model_reasoning"], "inspect the service")
        self.assertEqual(turn["model_text"], "found the leak")
        self.assertEqual(turn["input_tokens"], 500)
        self.assertEqual(turn["output_tokens"], 50)
        self.assertEqual(turn["request_attempts"], 2)
        self.assertEqual(turn["model_metrics"], {"cache_read_tokens": 100})
        self.assertEqual(len(turn["tools"]), 1)
        tool = turn["tools"][0]
        self.assertEqual(tool["name"], "bash")
        self.assertEqual(tool["status"], "completed")
        self.assertEqual(tool["duration_seconds"], 1.0)
        self.assertIn("ls", tool["arguments_preview"])
        self.assertEqual(tool["output_preview"], "app.py")
        self.assertEqual(second["run_id"], "run-2")
        self.assertEqual(len(second["turns"]), 1)
        self.assertEqual(second["turns"][0]["model_text"], "second answer")
        self.assertEqual(payload["diagnostics"], [{
            "severity": "error", "category": "runtime_error",
            "title": "upstream timeout",
        }])
        self.assertNotIn("must-not-render", json.dumps(payload))

    def test_unavailable_trace_returns_empty_runs(self) -> None:
        with patch.object(router_worker_view.router_console, "worker_trace_page",
                          return_value={"available": False, "reason": "work_dir_missing"}):
            payload = router_worker_view.trajectory("router:worker-2")
        self.assertFalse(payload["available"])
        self.assertEqual(payload["reason"], "work_dir_missing")
        self.assertEqual(payload["runs"], [])


class _FakeSession:
    def snapshot(self) -> dict[str, Any]:
        return {"status": "idle", "messages": []}


class _FakeManager:
    def __init__(self) -> None:
        self.active = _FakeSession()

    def snapshot(self) -> dict[str, Any]:
        return {"active_id": "synthetic-session"}


class RouterWorkerHTTPTests(unittest.TestCase):
    def test_router_worker_routes_use_unified_process_and_trajectory_envelopes(self) -> None:
        snapshot_payload = {
            "state": "ok", "nodes": [], "selected": "router:worker-2",
            "target": {"name": "worker-2", "role": "router-worker",
                       "status": "running", "seconds": 3.0},
            "conversation": [], "session": None, "logs": [],
        }
        trajectory_payload = {
            "available": True, "worker_id": "worker-2",
            "runs": [{"run_id": "run-1", "turns": []}], "diagnostics": [],
        }
        server = serve(_FakeManager(), "127.0.0.1", 0,
                       worker_status_source=lambda: {"workers": []})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with patch.object(router_worker_view, "snapshot",
                              return_value=snapshot_payload) as snapshot_call, \
                    patch.object(router_worker_view, "trajectory",
                                 return_value=trajectory_payload) as trajectory_call:
                with urllib.request.urlopen(
                        base + "/api/process-view?node=router%3Aworker-2",
                        timeout=3) as response:
                    process_body = json.loads(response.read())
                with urllib.request.urlopen(
                        base + "/api/trajectory?node=router%3Aworker-2",
                        timeout=3) as response:
                    trajectory_body = json.loads(response.read())
            self.assertEqual(process_body, snapshot_payload)
            self.assertEqual(trajectory_body, trajectory_payload)
            self.assertEqual(snapshot_call.call_args.args, ("router:worker-2",))
            self.assertEqual(snapshot_call.call_args.kwargs, {"web_nodes": []})
            trajectory_call.assert_called_once_with("router:worker-2")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_router_worker_routes_are_loopback_only(self) -> None:
        server = serve(_FakeManager(), "127.0.0.1", 0,
                       worker_status_source=lambda: {"workers": []})
        server.worker_status_enabled = False
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            for path in (
                "/api/process-view?node=router%3Aworker-2",
                "/api/trajectory?node=router%3Aworker-2",
            ):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(base + path, timeout=3)
                self.assertEqual(caught.exception.code, 404)
                caught.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
