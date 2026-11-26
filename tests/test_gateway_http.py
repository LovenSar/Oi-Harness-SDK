"""Real local sockets verify bounded input and readiness without Docker or APIs."""
import http.client
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gateway as gw
from brain.aovs import sandbox
from cortex import Cortex


class GatewayHTTPBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cx = Cortex(str(self.root / "db"))
        self.settings = patch.multiple(gw.GatewayServer, max_connections=1,
                                       header_timeout=.3, body_timeout=.3)
        self.settings.start()
        self.state = patch.multiple(gw, cx=self.cx, TOKEN="t" * 40,
                                    RUNS_DIR=self.root, JOBS_FILE=self.root / "jobs.json",
                                    LLM_KEY_FILE=self.root / "key", jobs={}, queue=[],
                                    worker_heartbeat=time.monotonic(), breaker=gw.Breaker())
        self.state.start()
        self.meta = patch.object(gw, "challenge_meta", return_value={"questions": [{"id": "q1"}]})
        self.meta.start()
        self.server = gw.GatewayServer(("127.0.0.1", 0), gw.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.sockets = []
        self.drips = []

    def tearDown(self):
        for stopped, thread in self.drips:
            stopped.set()
            thread.join(1)
        for sock in self.sockets:
            sock.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.assertTrue(self.server.wait_for_requests(2))
        self.meta.stop()
        self.state.stop()
        self.settings.stop()
        self.cx.close()
        self.tmp.cleanup()

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=2)
        self.sockets.append(sock)
        return sock

    def headers(self, length, path="/solve", extra=""):
        return (f"POST {path} HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer {gw.TOKEN}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {length}\r\n{extra}\r\n").encode()

    def body(self):
        return json.dumps({"challenge_id": "C1", "timeout": 300}).encode()

    def drip(self, sock):
        stopped = threading.Event()
        def send():
            while not stopped.wait(.04):
                try:
                    sock.sendall(b" ")
                except OSError:
                    return
        thread = threading.Thread(target=send, daemon=True)
        self.drips.append((stopped, thread))
        thread.start()
        return stopped

    def response(self, sock):
        response = http.client.HTTPResponse(sock)
        response.begin()
        return response.status, json.loads(response.read())

    def assert_capacity_available(self):
        self.assertTrue(self.server.slots.acquire(timeout=2))
        self.server.slots.release()
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request("GET", "/jobs", headers={"Authorization": "Bearer " + gw.TOKEN})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
        finally:
            connection.close()

    def test_slow_headers_release_slot_at_total_deadline(self):
        sock = self.connect()
        sock.sendall(b"GET /jobs HTTP/1.1\r\nX-Slow: ")
        stopped = self.drip(sock)
        start = time.monotonic()
        try:
            self.assertEqual(sock.recv(1024), b"")
        except (ConnectionResetError, ConnectionAbortedError):
            pass
        self.assertLess(time.monotonic() - start, 1.5)
        stopped.set()
        self.assert_capacity_available()

    def test_slow_body_cannot_hold_slot_or_create_job(self):
        sock = self.connect()
        sock.sendall(self.headers(10000) + b"{")
        stopped = self.drip(sock)
        start = time.monotonic()
        try:
            status, body = self.response(sock)
            self.assertEqual(status, 408)
            self.assertEqual(body["error"], "request_body_timeout")
        except (ConnectionResetError, ConnectionAbortedError):
            # Windows can reset a closed connection while the sender continues
            # dripping. Releasing capacity without executing is the invariant.
            pass
        self.assertLess(time.monotonic() - start, 1.5)
        stopped.set()
        self.assertEqual(gw.jobs, {})
        self.assertEqual(self.cx.intents(), [])
        self.assert_capacity_available()

    def test_reconciliation_route_uses_authenticated_job_handler(self):
        with patch.object(gw, "_reconcile_interrupted_job",
                          return_value=(200, {"state": "done"})) as reconcile:
            connection = http.client.HTTPConnection(
                "127.0.0.1", self.server.server_port, timeout=2)
            try:
                connection.request(
                    "POST", "/jobs/job-test/reconcile", "{}",
                    headers={"Authorization": "Bearer " + gw.TOKEN,
                             "Content-Type": "application/json"},
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()), {"state": "done"})
            finally:
                connection.close()
        reconcile.assert_called_once_with("job-test")

    def test_agent_body_timeout_does_not_enter_broker_or_return_upstream_error(self):
        sock = self.connect()
        with patch.object(gw.agent_broker, "handle") as handle:
            sock.sendall(self.headers(10000, path="/agent/llm") + b"{")
            status, _ = self.response(sock)
        self.assertEqual(status, 408)
        handle.assert_not_called()
        self.assert_capacity_available()

    def test_short_body_never_executes_valid_json_prefix(self):
        body = self.body()
        sock = self.connect()
        sock.sendall(self.headers(len(body) + 50) + body)
        sock.shutdown(socket.SHUT_WR)
        self.assertEqual(self.response(sock)[0], 400)
        self.assertEqual(gw.jobs, {})
        self.assertEqual(self.cx.intents(), [])

    def test_short_cancellation_body_does_not_mutate_job(self):
        iid = self.cx.open_intent("C1", 0, 50, "test")
        gw.jobs["job-test"] = {"id": "job-test", "state": "queued", "intent_id": iid}
        gw.queue.append("job-test")
        sock = self.connect()
        sock.sendall(self.headers(100, path="/jobs/job-test/cancel") + b"{}")
        sock.shutdown(socket.SHUT_WR)
        self.assertEqual(self.response(sock)[0], 400)
        self.assertEqual(gw.jobs["job-test"]["state"], "queued")
        self.assertEqual(gw.queue, ["job-test"])
        self.assertEqual(self.cx.intent(iid)["state"], "open")

    def test_duplicate_length_is_rejected_even_when_values_match(self):
        body = self.body()
        sock = self.connect()
        sock.sendall(self.headers(len(body), extra=f"Content-Length: {len(body)}\r\n") + body)
        self.assertEqual(self.response(sock)[0], 400)
        self.assertEqual(gw.jobs, {})

    def test_noncanonical_length_is_rejected(self):
        body = self.body()
        sock = self.connect()
        sock.sendall(self.headers("+" + str(len(body))) + body)
        self.assertEqual(self.response(sock)[0], 400)
        self.assertEqual(gw.jobs, {})

    def test_even_empty_transfer_encoding_is_rejected(self):
        body = self.body()
        sock = self.connect()
        sock.sendall(self.headers(len(body), extra="Transfer-Encoding:\r\n") + body)
        self.assertEqual(self.response(sock)[0], 400)
        self.assertEqual(gw.jobs, {})

    def test_body_split_across_packets_executes_exactly_once(self):
        body = self.body()
        sock = self.connect()
        sock.sendall(self.headers(len(body)) + body[:8])
        time.sleep(.04)
        sock.sendall(body[8:])
        status, data = self.response(sock)
        self.assertEqual(status, 200)
        self.assertEqual(gw.queue, [data["job_id"]])
        self.assertEqual(len(self.cx.intents()), 1)

    def health(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            connection.request("GET", "/health", headers={"Authorization": "Bearer " + gw.TOKEN})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            return json.loads(response.read())
        finally:
            connection.close()

    def test_health_requires_actual_sandbox_image_in_addition_to_champion(self):
        sandbox_id = "sha256:" + "a" * 64
        def inspect(args, **kwargs):
            return subprocess.CompletedProcess(args, 0 if args[-1] == gw.CHAMPION_IMAGE else 1)
        with patch.object(sandbox, "IMAGE", sandbox_id), patch.object(gw.subprocess, "run", side_effect=inspect) as run:
            data = self.health()
        self.assertTrue(data["image"])
        self.assertFalse(data["sandbox_image"])
        self.assertFalse(data["ok"])
        self.assertEqual([call.args[0][-1] for call in run.call_args_list], [gw.CHAMPION_IMAGE, sandbox_id])
        self.assertLess(sum(call.kwargs["timeout"] for call in run.call_args_list), 5)

    def test_health_is_ready_when_both_images_exist(self):
        with patch.object(gw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            data = self.health()
        self.assertTrue(data["image"])
        self.assertTrue(data["sandbox_image"])
        self.assertTrue(data["ok"])

    def test_health_is_not_ready_during_shutdown(self):
        self.server.closing = True
        # A handler already accepted before shutdown still reports not ready.
        handler = object.__new__(gw.Handler)
        handler.server = self.server
        handler.path = "/health"
        handler.headers = {"Authorization": "Bearer " + gw.TOKEN}
        handler._reply = Mock()
        with patch.object(gw.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            handler.do_GET()
        self.assertFalse(handler._reply.call_args.args[1]["ok"])

    def test_health_without_docker_is_structured_and_not_ready(self):
        with patch.object(gw.subprocess, "run", side_effect=FileNotFoundError):
            data = self.health()
        self.assertFalse(data["image"])
        self.assertFalse(data["sandbox_image"])
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main()
