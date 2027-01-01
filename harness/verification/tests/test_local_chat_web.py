"""HTTP and terminal event delivery tests for local chat."""
from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat
import local_chat_router
import local_chat_web
from oi_core.storage import SQLiteRuntimeStore
from local_chat_fakes import AmbiguousToolAgent, FakeAgent


class LocalChatWebTests(unittest.TestCase):
    def test_web_keeps_newlines_and_sends_on_enter(self):
        agent = FakeAgent()
        chat = local_chat.Chat(agent, Path("."), None)
        server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
        port = server.server_address[1]
        try:
            page = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
            self.assertIn("Shift+回车换行", page)
            self.assertIn("if (event.shiftKey) return;", page)
            self.assertIn("event.ctrlKey || event.metaKey", page)
            self.assertIn("steerText", page)
            self.assertIn("EventSource", page)
            self.assertIn("批准并执行此调用一次", page)
            self.assertIn('action: "reject"', page)
            body = json.dumps({"action": "send", "text": "第一行\n第二行"}).encode("utf-8")
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/input", data=body,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(payload["status"], "started")
            status = {}
            for _ in range(100):
                status = json.loads(urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/status").read().decode("utf-8"))
                if any(event.get("kind") == "answer" for event in status["events"]):
                    break
                time.sleep(0.02)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(chat.messages[1]["content"], "第一行\n第二行")
        kinds = [event["kind"] for event in status["events"]]
        self.assertIn("think", kinds)
        self.assertIn("tool", kinds)
        self.assertIn("answer", kinds)

    def test_event_stream_emits_a_session_scoped_reconnect_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(FakeAgent(), work, None, store=store)
            server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
            stream = None
            try:
                stream = urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_address[1]}/api/events", timeout=3)
                body = json.dumps({"action": "send", "text": "resume me"}).encode("utf-8")
                request = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_address[1]}/api/input", data=body,
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=3) as response:
                    self.assertEqual(json.loads(response.read().decode("utf-8"))["status"], "started")
                event_id = stream.readline().decode("utf-8").strip()
                self.assertEqual(event_id, f"id: {chat.session_id}:1")
            finally:
                if stream:
                    stream.close()
                server.shutdown()
                server.server_close()
                self.assertTrue(chat.shutdown(3))
                store.close()

    def test_web_reject_endpoint_records_the_local_decision(self):
        class ApprovalChat:
            session_id = "approval-session"

            def __init__(self):
                self.rejections = []

            def reject_tool_call(self, run_id, call_id, rejected_by):
                self.rejections.append((run_id, call_id, rejected_by))
                return {"session_status": "idle"}

        chat = ApprovalChat()
        server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
        try:
            body = json.dumps({"action": "reject", "run_id": "source-run",
                               "call_id": "call-1"}).encode("utf-8")
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_address[1]}/api/input", data=body,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request) as response:
                result = json.loads(response.read().decode("utf-8"))
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(result, {"status": "idle", "decision": "rejected"})
        self.assertEqual(chat.rejections,
                         [("source-run", "call-1", "local-web-user")])

    def test_web_reconciliation_lists_exact_call_and_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            chat = local_chat.Chat(AmbiguousToolAgent(), work, None, store=store)
            try:
                chat.run_turn("检查结果")
                server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
                port = server.server_address[1]
                try:
                    rows = json.loads(urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/reconciliation").read().decode("utf-8"))
                    self.assertEqual(rows[0]["arguments"], {"command": "submit"})
                    operation = rows[0]

                    def post(confirmed):
                        body = json.dumps({"action": "reconcile",
                                           "run_id": operation["run_id"],
                                           "call_id": operation["call_id"],
                                           "outcome": "completed",
                                           "evidence": "verified external receipt 22",
                                           "confirmed": confirmed}).encode("utf-8")
                        return urllib.request.urlopen(urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/input", data=body,
                            headers={"Content-Type": "application/json"}))

                    with self.assertRaises(urllib.error.HTTPError) as rejected:
                        post(False)
                    self.assertEqual(rejected.exception.code, 409)
                    rejected.exception.close()
                    with post(True) as response:
                        result = json.loads(response.read().decode("utf-8"))
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                store.close()

        self.assertEqual(result["session_status"], "idle")
        self.assertFalse(result["automatic_replay"])

    def test_durable_ui_events_resume_from_the_last_cursor(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(FakeAgent(), work, None, store=store)
                with redirect_stdout(io.StringIO()):
                    chat._emit({"kind": "note", "text": "first"})
                first, cursor = chat.wait_events(0, timeout=0)
                self.assertEqual(first[-1]["text"], "first")

                store.close()
                store = SQLiteRuntimeStore(root / "runtime.sqlite3")
                resumed = local_chat.Chat(FakeAgent(), work, None, store=store,
                                          session_id=chat.session_id)
                with redirect_stdout(io.StringIO()):
                    resumed._emit({"kind": "answer", "text": "second"})
                events, next_cursor = resumed.wait_events(cursor, timeout=0)
                self.assertEqual([event["text"] for event in events], ["second"])
                self.assertGreater(next_cursor, cursor)
            finally:
                store.close()

    def test_durable_ui_events_poll_across_processes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            database = root / "runtime.sqlite3"
            writer_store = SQLiteRuntimeStore(database)
            reader_store = None
            process = None
            try:
                writer = local_chat.Chat(FakeAgent(), work, None, store=writer_store)
                reader_store = SQLiteRuntimeStore(database)
                reader = local_chat.Chat(
                    FakeAgent(), work, None, store=reader_store,
                    session_id=writer.session_id)
                child_code = (
                    "import sys,time; "
                    "from pathlib import Path; "
                    "sys.path.insert(0, str(Path(sys.argv[1]) / 'harness' / 'src')); "
                    "from oi_core.storage import SQLiteRuntimeStore; "
                    "time.sleep(0.35); "
                    "s=SQLiteRuntimeStore(sys.argv[2]); "
                    "s.append_ui_event(sys.argv[3], {'kind':'external_process','text':'from-process-a'}); "
                    "s.close()"
                )
                process = subprocess.Popen(
                    [sys.executable, "-c", child_code, str(Path.cwd()),
                     str(database), writer.session_id],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                started = time.monotonic()
                events, cursor = reader.wait_events(0, timeout=2.0)
                elapsed = time.monotonic() - started
                stdout, stderr = process.communicate(timeout=3)
                self.assertEqual(process.returncode, 0, stderr or stdout)
                self.assertLess(elapsed, 2.0)
                self.assertEqual([event["kind"] for event in events],
                                 ["external_process"])
                self.assertEqual([event["sequence"] for event in events], [1])
                self.assertEqual(cursor, 1)
            finally:
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
                if reader_store is not None:
                    reader_store.close()
                writer_store.close()

    def test_web_run_request_replay_is_idempotent_and_status_is_queryable(self):
        class ContextualAgent(FakeAgent):
            def llm(self, messages, attempt_guard=None, cancel_event=None, deadline=None,
                    max_tokens=None):
                if attempt_guard is not None and not attempt_guard():
                    return "", "attempt budget denied"
                return super().llm(messages)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            work = root / "work"
            work.mkdir()
            store = SQLiteRuntimeStore(root / "runtime.sqlite3")
            agent = ContextualAgent()
            chat = local_chat.Chat(
                agent, work, None, max_request_attempts=6,
                run_timeout_seconds=20, store=store)
            server = local_chat_web.serve_background(chat, "127.0.0.1", 0)
            endpoint = f"http://127.0.0.1:{server.server_address[1]}/api/input"

            def post(payload):
                request = urllib.request.Request(
                    endpoint, data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(request) as response:
                    return json.loads(response.read().decode("utf-8"))

            request_id = "browser-request-42"
            try:
                first = post({"action": "send", "text": "inspect", "request_id": request_id})
                self.assertEqual(first["status"], "started")
                self.assertTrue(chat.wait_until_idle(3))
                duplicate = post({"action": "send", "text": "inspect",
                                  "request_id": request_id})
                state = post({"action": "request_status", "request_id": request_id})
                saved = store.get_session_input(chat.session_id, request_id)
                with self.assertRaises(urllib.error.HTTPError) as error:
                    post({"action": "send", "text": "different input",
                          "request_id": request_id})
                self.assertEqual(error.exception.code, 409)
                conflict = json.loads(error.exception.read().decode("utf-8"))
                error.exception.close()
            finally:
                server.shutdown()
                server.server_close()
                store.close()

        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(state["request"]["status"], "consumed")
        self.assertEqual(state["request"]["run_status"], "completed")
        projection = state["request"]["request_status"]
        self.assertEqual(projection["authority"], "runtime")
        self.assertEqual(projection["owner_id"], chat.session_id)
        self.assertEqual(projection["phase"], "completed")
        self.assertEqual(projection["run_id"], state["request"]["run_id"])
        self.assertIsNone(projection["domain_outcome"])
        self.assertEqual(conflict["error"], "request_id is already bound to different input")
        self.assertNotIn("request_status", conflict)
        self.assertEqual(saved["request"]["max_request_attempts"], 6)
        self.assertEqual(saved["request"]["timeout_seconds"], 20)
        self.assertEqual(len(agent.seen), 2)


class WebBindTests(unittest.TestCase):
    def test_the_server_does_not_fall_back_to_another_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            busy = blocker.getsockname()[1]
            with self.assertRaises(OSError):
                local_chat_web._bind("127.0.0.1", busy)

    @unittest.skipUnless(socket.has_ipv6, "IPv6 is unavailable")
    def test_ipv6_loopback_binds_when_available(self):
        try:
            server = local_chat_web._bind("::1", 0)
        except OSError as exc:
            self.skipTest(f"IPv6 loopback is unavailable: {exc}")
        server.server_close()


class SessionBrowserTests(unittest.TestCase):
    """The read-only session browser and trajectory projection."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.work = root / "work"
        self.work.mkdir()
        self.store = SQLiteRuntimeStore(root / "runtime.sqlite3")
        self.chat = local_chat.Chat(FakeAgent(), self.work, None, store=self.store)
        self.assertEqual(self.chat.submit("看看目录"), "started")
        self.assertTrue(self.chat.wait_until_idle(5))
        self.server = local_chat_web.serve_background(self.chat, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.assertTrue(self.chat.shutdown(3))
        self.store.close()
        self.temp.cleanup()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path) as response:
            return json.loads(response.read().decode("utf-8"))

    def test_session_list_and_transcript(self):
        data = self._get("/api/sessions")
        self.assertEqual(data["active"], self.chat.session_id)
        current = next(item for item in data["sessions"]
                       if item["session_id"] == self.chat.session_id)
        self.assertEqual(current["last_input"], "看看目录")
        self.assertGreater(current["message_count"], 0)
        self.assertEqual(current["run_count"], 1)
        transcript = self._get(f"/api/sessions/{self.chat.session_id}")
        self.assertTrue(transcript["active"])
        self.assertFalse(transcript["truncated"])
        kinds = [event["kind"] for event in transcript["events"]]
        for kind in ("you", "think", "tool", "answer"):
            self.assertIn(kind, kinds)

    def test_trajectory_and_tool_detail(self):
        trajectory = self._get(f"/api/sessions/{self.chat.session_id}/trajectory")
        self.assertEqual(len(trajectory["runs"]), 1)
        run = trajectory["runs"][0]
        self.assertEqual(run["status"], "completed")
        tools = [tool for turn in run["turns"] for tool in turn["tools"]]
        self.assertTrue(tools)
        self.assertEqual(tools[0]["name"], "bash")
        detail = self._get(f"/api/runs/{run['run_id']}/calls/{tools[0]['call_id']}")
        self.assertIn("command", detail["arguments"])

    def test_router_trace_endpoints_page_both_sources(self):
        root = Path(self.temp.name)
        board = root / "board.sqlite3"
        connection = sqlite3.connect(board)
        connection.execute(
            "CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "kind TEXT, payload_json TEXT, created_at REAL)")
        connection.execute(
            "INSERT INTO events(kind,payload_json,created_at) VALUES (?,?,?)",
            ("worker_started",
             json.dumps({"worker_id": "worker-1", "challenge_code": "C1"}), 1.0))
        connection.commit()
        connection.close()
        work = root / "work" / "C1"
        work.mkdir(parents=True)
        runtime = sqlite3.connect(work / "runtime.sqlite3")
        runtime.executescript(
            "CREATE TABLE sessions (id TEXT, updated_at REAL);"
            "CREATE TABLE events (session_id TEXT, sequence INTEGER, run_id TEXT, "
            "turn_id TEXT, kind TEXT, payload_json TEXT, created_at REAL, "
            "PRIMARY KEY(session_id, sequence));")
        runtime.execute("INSERT INTO sessions VALUES ('s1', 2.0)")
        runtime.execute(
            "INSERT INTO events VALUES ('s1', 1, 'r1', 't1', 'model_started', ?, 1.0)",
            (json.dumps({"turn": 1, "message_count": 2}),))
        runtime.execute(
            "INSERT INTO events VALUES ('s1', 2, 'r1', 't1', 'tool_started', ?, 2.0)",
            (json.dumps({"call_id": "c1", "name": "bash"}),))
        runtime.commit()
        runtime.close()
        status = root / "status.json"
        status.write_text(json.dumps({
            "schema": 1, "pid": 1, "updated_ts": time.time(),
            "workers": [{"worker_id": "worker-1", "state": "running",
                         "challenge_code": "C1", "work_dir": str(work)}],
        }), encoding="utf-8")
        environment = {"CTF_ROUTER_DB": str(board), "CTF_ROUTER_STATUS": str(status)}
        with mock.patch.object(local_chat_router, "ROOT", root), \
                mock.patch.dict(os.environ, environment):
            router_page = self._get("/api/router/trace?after=0&limit=10")
            self.assertTrue(router_page["available"])
            self.assertEqual(router_page["source"], "router")
            self.assertEqual(router_page["events"][0]["type"], "worker_started")
            worker_page = self._get(
                "/api/router/worker/trace?worker_id=worker-1&after=0&limit=10")
            self.assertTrue(worker_page["available"])
            self.assertEqual(worker_page["worker_id"], "worker-1")
            self.assertEqual([event["type"] for event in worker_page["events"]],
                             ["step/start", "tool/call"])
            missing = self._get(
                "/api/router/worker/trace?worker_id=worker-9&after=0&limit=10")
            self.assertFalse(missing["available"])
            self.assertEqual(missing["reason"], "worker_not_found")

    def test_other_session_is_read_only(self):
        other_work = Path(self.temp.name) / "other"
        other_work.mkdir()
        other = local_chat.Chat(FakeAgent(), other_work, None, store=self.store)
        self.assertEqual(other.submit("另一个会话"), "started")
        self.assertTrue(other.wait_until_idle(5))
        try:
            data = self._get("/api/sessions")
            self.assertEqual(data["active"], self.chat.session_id)
            transcript = self._get(f"/api/sessions/{other.session_id}")
            self.assertFalse(transcript["active"])
            self.assertIn("you", [event["kind"] for event in transcript["events"]])
        finally:
            self.assertTrue(other.shutdown(3))

    def test_unknown_session_returns_404(self):
        from urllib.error import HTTPError
        with self.assertRaises(HTTPError) as caught:
            urllib.request.urlopen(self.base + "/api/sessions/" + "0" * 32)
        self.assertEqual(caught.exception.code, 404)

    def test_page_has_sidebar_and_trajectory_panel(self):
        page = urllib.request.urlopen(self.base + "/").read().decode("utf-8")
        for marker in ('id="sessions"', 'id="traceTimeline"', 'id="diagPanel"',
                       "/api/sessions", "loadTrajectory", "renderDiagnostics"):
            self.assertIn(marker, page)
