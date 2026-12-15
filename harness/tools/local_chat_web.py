#!/usr/bin/env python3
"""Local browser UI for harness/tools/local_chat.py.

Enter sends. Shift+Enter inserts a newline. Ctrl+Enter steers the draft into
the next model call, or promotes the newest queued message when the box is
empty. The page is served only on loopback.
"""
from __future__ import annotations

import json
import re
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent_runtime.storage import RuntimeStoreError
import local_chat_directive as directive_console
import local_chat_platform as platform_console
import local_chat_router as router_console
import local_chat_trace as trace
from local_chat_page import PAGE
from local_chat_runs import render_html as render_runs, snapshot as runs_snapshot

_SESSION_PATH = re.compile(r"/api/sessions/([A-Za-z0-9_-]{1,64})")
_TRAJECTORY_PATH = re.compile(
    r"/api/sessions/([A-Za-z0-9_-]{1,64})/trajectory")
_EVENTS_PATH = re.compile(
    r"/api/sessions/([A-Za-z0-9_-]{1,64})/events")
_CALL_PATH = re.compile(
    r"/api/runs/([A-Za-z0-9_-]{1,64})/calls/([A-Za-z0-9_-]{1,64})")


class ChatHandler(BaseHTTPRequestHandler):
    chat = None

    def log_message(self, fmt, *args):
        return

    def _send(self, status, body, content_type):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        # The console is a live debug view: a cached page or payload would
        # hide the state the operator just asked the server to reload.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, payload, status=200):
        self._send(status, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0 or length > 1_000_000:
            return None
        raw = self.rfile.read(length) if length else b""
        try:
            value = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if path == "/runs":
            self._send(200, render_runs(), "text/html; charset=utf-8")
            return
        if path == "/api/runs":
            self._json(runs_snapshot())
            return
        if path == "/api/status":
            self._json(self.chat.snapshot())
            return
        if path == "/api/router/status":
            payload = router_console.snapshot()
            platform = platform_console.platform_status()
            platform["health"] = platform_console.platform_health()
            payload["platform"] = platform
            self._json(payload)
            return
        if path == "/api/env":
            self._json({"entries": platform_console.read_env()})
            return
        if path == "/api/router/board":
            self._json(router_console.read_board())
            return
        if path == "/api/router/events":
            query = parse_qs(urlparse(self.path).query)
            try:
                limit = max(1, min(1000, int((query.get("limit") or ["200"])[0])))
            except ValueError:
                limit = 200
            self._json(router_console.read_board(limit_events=limit)["events"])
            return
        if path == "/api/router/external":
            self._json(router_console.external_context())
            return
        if path == "/api/router/worker":
            query = parse_qs(urlparse(self.path).query)
            worker_id = str((query.get("worker_id") or [""])[0])
            challenge = str((query.get("challenge") or [""])[0])
            try:
                limit = max(1, min(400, int((query.get("limit") or ["120"])[0])))
            except ValueError:
                limit = 120
            self._json(router_console.worker_detail(
                worker_id, challenge, limit=limit))
            return
        if path == "/api/router/trace":
            query = parse_qs(urlparse(self.path).query)
            self._json(router_console.trace_page(
                (query.get("after") or ["0"])[0],
                (query.get("limit") or ["300"])[0]))
            return
        if path == "/api/router/worker/trace":
            query = parse_qs(urlparse(self.path).query)
            self._json(router_console.worker_trace_page(
                str((query.get("worker_id") or [""])[0]),
                (query.get("after") or ["0"])[0],
                (query.get("limit") or ["300"])[0]))
            return
        if path == "/api/router/think":
            query = parse_qs(urlparse(self.path).query)
            self._json(router_console.think_page(
                (query.get("after") or ["0"])[0],
                (query.get("limit") or ["200"])[0]))
            return
        if path == "/api/router/worker/think":
            query = parse_qs(urlparse(self.path).query)
            self._json(router_console.worker_think_page(
                str((query.get("worker_id") or [""])[0]),
                (query.get("after") or ["0"])[0],
                (query.get("limit") or ["200"])[0]))
            return
        if path == "/api/approvals":
            self._json(self.chat.pending_approvals())
            return
        if path == "/api/reconciliation":
            self._json(self.chat.pending_reconciliations())
            return
        if path == "/api/events":
            self._stream_events()
            return
        if path == "/api/sessions":
            self._json_sessions()
            return
        match = _TRAJECTORY_PATH.fullmatch(path)
        if match:
            self._json_trajectory(match.group(1))
            return
        match = _EVENTS_PATH.fullmatch(path)
        if match:
            self._json_events(match.group(1))
            return
        match = _SESSION_PATH.fullmatch(path)
        if match:
            self._json_transcript(match.group(1))
            return
        match = _CALL_PATH.fullmatch(path)
        if match:
            self._json_call(match.group(1), match.group(2))
            return
        self.send_error(404)

    def _store_or_error(self):
        store = getattr(self.chat, "store", None)
        if store is None:
            self._json({"error": "runtime journal unavailable"}, 503)
        return store

    def _json_sessions(self):
        store = self._store_or_error()
        if store is None:
            return
        try:
            sessions = store.list_sessions(1000)
        except RuntimeStoreError as exc:
            self._json({"error": str(exc)}, 500)
            return
        self._json({"active": self.chat.session_id, "sessions": sessions})

    def _json_transcript(self, session_id):
        store = self._store_or_error()
        if store is None:
            return
        try:
            payload = trace.session_transcript(store, session_id)
        except KeyError:
            self._json({"error": "session not found"}, 404)
            return
        except RuntimeStoreError as exc:
            self._json({"error": str(exc)}, 500)
            return
        payload["active"] = session_id == self.chat.session_id
        payload["session"] = trace.session_summary(store, session_id)
        self._json(payload)

    def _json_trajectory(self, session_id):
        store = self._store_or_error()
        if store is None:
            return
        try:
            payload = trace.session_trajectory(store, session_id)
        except KeyError:
            self._json({"error": "session not found"}, 404)
            return
        except RuntimeStoreError as exc:
            self._json({"error": str(exc)}, 500)
            return
        payload["active"] = session_id == self.chat.session_id
        self._json(payload)

    def _json_events(self, session_id):
        store = self._store_or_error()
        if store is None:
            return
        try:
            if store.get_session(session_id) is None:
                self._json({"error": "session not found"}, 404)
                return
            events = store.list_events(session_id)
        except RuntimeStoreError as exc:
            self._json({"error": str(exc)}, 500)
            return
        query = parse_qs(urlparse(self.path).query)
        limit = 3000
        try:
            limit = max(1, min(5000, int((query.get("limit") or [""])[0])))
        except ValueError:
            pass
        before = None
        try:
            before = int((query.get("before") or [""])[0])
        except ValueError:
            before = None
        if before is not None:
            events = [event for event in events if event["sequence"] < before]
        truncated = len(events) > limit
        if truncated:
            events = events[-limit:]
        payload = {"session_id": session_id, "events": events,
                   "truncated": truncated}
        if truncated and events:
            payload["next_before"] = events[0]["sequence"]
        self._json(payload)

    def _json_call(self, run_id, call_id):
        store = self._store_or_error()
        if store is None:
            return
        try:
            payload = trace.tool_detail(store, run_id, call_id)
        except RuntimeStoreError as exc:
            self._json({"error": str(exc)}, 500)
            return
        if payload is None:
            self._json({"error": "tool call not found"}, 404)
            return
        self._json(payload)

    def _stream_events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        cursor = 0
        event_session = self.chat.session_id
        last_event_id = self.headers.get("Last-Event-ID", "")
        if ":" in last_event_id:
            saved_session, saved_cursor = last_event_id.rsplit(":", 1)
            if saved_session == event_session:
                try:
                    cursor = max(0, int(saved_cursor))
                except ValueError:
                    cursor = 0
        try:
            while True:
                if event_session != self.chat.session_id:
                    event_session = self.chat.session_id
                    cursor = 0
                events, cursor = self.chat.wait_events(cursor, 15)
                if not events:
                    self.wfile.write(b": ping\n\n")
                for event in events:
                    payload = json.dumps(event, ensure_ascii=False).encode("utf-8")
                    event_session = event.get("session_id", self.chat.session_id)
                    event_id = f"{event_session}:{event['sequence']}".encode("utf-8")
                    self.wfile.write(b"id: " + event_id + b"\n")
                    self.wfile.write(b"data: " + payload + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/router/platform":
            payload = self._read_json()
            if not payload:
                self._json({"error": "empty"}, 400)
                return
            try:
                saved = platform_console.save_settings(payload)
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            settings = saved["settings"]
            probe = platform_console.probe_token(
                settings["CTFY_PLATFORM_URL"], settings.get("CTFY_TOKEN", ""))
            running = bool(router_console.read_status().get("running"))
            # A running router keeps the competition it was launched with, so
            # a new one only takes effect after a restart.
            launched = (platform_console.restart_router() if running
                        else platform_console.start_router())
            if not launched.get("ok"):
                self._json({"error": launched.get("reason", "router_not_started"),
                            "detail": launched.get("error", ""),
                            "probe": probe}, 409)
                return
            self._json({"ok": True, "saved": saved["saved"], "probe": probe,
                        "pid": launched.get("pid"),
                        "watchdog_pid": launched.get("watchdog_pid"),
                        "status_path": launched.get("status_path")})
            return
        if path == "/api/env":
            payload = self._read_json()
            if not payload:
                self._json({"error": "empty"}, 400)
                return
            try:
                result = platform_console.write_env(
                    payload.get("values") or {}, payload.get("remove") or [])
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            self._json({"ok": True, "saved": result["saved"],
                        "removed": result["removed"],
                        "entries": platform_console.read_env()})
            return
        if path == "/api/router/directive":
            payload = self._read_json()
            if not payload:
                self._json({"error": "empty"}, 400)
                return
            try:
                result = directive_console.deliver(
                    str(payload.get("text") or ""),
                    str(payload.get("target") or "router"))
            except ValueError as exc:
                self._json({"error": str(exc)}, 400)
                return
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 409)
                return
            self._json({"ok": True, "seq": result["seq"]})
            return
        if path == "/api/router/start":
            status = platform_console.platform_status()
            if not status["configured"]:
                self._json({"error": "平台凭据尚未配置",
                            "missing": status["missing"]}, 409)
                return
            launched = platform_console.start_router()
            if not launched.get("ok"):
                self._json({"error": launched.get("reason", "router_not_started"),
                            "detail": launched.get("error", "")}, 409)
                return
            self._json({"ok": True, "pid": launched.get("pid"),
                        "watchdog_pid": launched.get("watchdog_pid"),
                        "status_path": launched.get("status_path")})
            return
        if path == "/api/task":
            payload = self._read_json()
            target = str((payload or {}).get("path") or "").strip()
            if not target:
                self._json({"error": "path is required"}, 400)
                return
            task_path = Path(target).expanduser()
            if not task_path.is_absolute():
                task_path = (Path.cwd() / task_path).resolve()
            if not task_path.is_file():
                self._json({"error": f"not a file: {task_path}"}, 400)
                return
            try:
                self.chat.load_task(task_path)
            except (RuntimeError, RuntimeStoreError, ValueError) as exc:
                self._json({"error": str(exc)}, 409)
                return
            self._json({"ok": True, "task": str(self.chat.task_path)})
            return
        if path == "/api/reset":
            try:
                self.chat.reset()
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 409)
                return
            self._json({"ok": True})
            return
        if path != "/api/input":
            self.send_error(404)
            return
        payload = self._read_json()
        if not payload:
            self._json({"error": "empty"}, 400)
            return
        action = payload.get("action")
        text = payload.get("text")
        if action == "request_status":
            request_id = payload.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                self._json({"error": "request_id is required"}, 400)
                return
            try:
                state = self.chat.request_status(request_id)
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 503)
                return
            if state is None:
                self._json({"error": "request not found"}, 404)
                return
            self._json({"request": state})
            return
        if action == "cancel":
            self._json({"status": self.chat.cancel()})
            return
        if action == "approve":
            run_id, call_id = payload.get("run_id"), payload.get("call_id")
            if not isinstance(run_id, str) or not isinstance(call_id, str):
                self._json({"error": "run_id and call_id are required"}, 400)
                return
            try:
                result = self.chat.approve_tool_call(run_id, call_id, "local-web-user")
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 409)
                return
            if result is None:
                self._json({"error": "approval could not be resumed"}, 409)
                return
            self._json({"status": result.status.value, "run_id": result.run_id})
            return
        if action == "reject":
            run_id, call_id = payload.get("run_id"), payload.get("call_id")
            if not isinstance(run_id, str) or not isinstance(call_id, str):
                self._json({"error": "run_id and call_id are required"}, 400)
                return
            try:
                result = self.chat.reject_tool_call(run_id, call_id, "local-web-user")
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 409)
                return
            if result is None:
                self._json({"error": "approval could not be rejected"}, 409)
                return
            self._json({"status": result["session_status"], "decision": "rejected"})
            return
        if action == "reconcile":
            run_id, call_id = payload.get("run_id"), payload.get("call_id")
            outcome, evidence = payload.get("outcome"), payload.get("evidence")
            confirmed = payload.get("confirmed")
            if (not isinstance(run_id, str) or not isinstance(call_id, str) or
                    not isinstance(outcome, str) or not isinstance(evidence, str) or
                    type(confirmed) is not bool):
                self._json({"error": "run_id, call_id, outcome, evidence, and confirmed are required"}, 400)
                return
            try:
                result = self.chat.reconcile_tool_call(
                    run_id, call_id, outcome, evidence, confirmed, "local-web-user")
            except RuntimeError as exc:
                self._json({"error": str(exc)}, 409)
                return
            self._json({"status": result["status"],
                        "session_status": result["session_status"],
                        "automatic_replay": False})
            return
        if not isinstance(text, str):
            self._json({"error": "empty"}, 400)
            return
        request_id = payload.get("request_id")
        if request_id is not None and (not isinstance(request_id, str) or
                                       not request_id or len(request_id) > 128 or
                                       any(char.isspace() for char in request_id)):
            self._json({"error": "request_id must be 1 to 128 characters without whitespace"}, 400)
            return
        if action == "send":
            status = (self.chat.submit(text) if request_id is None else
                      self.chat.submit(text, request_id=request_id))
        elif action == "steer":
            status = (self.chat.steer(text) if request_id is None else
                      self.chat.steer(text, request_id=request_id))
        else:
            self._json({"error": "unknown action"}, 400)
            return
        if status == "request_conflict":
            self._json({"error": "request_id is already bound to different input"}, 409)
            return
        if status == "invalid_request":
            self._json({"error": "invalid request"}, 400)
            return
        if status == "invalid_text":
            self._json({"error": "输入包含 U+FFFD 替换字符，通常是粘贴或附件编码损坏；"
                                  "请用 UTF-8 重新复制任务描述后再发送。"}, 400)
            return
        if action == "send" and status == "empty":
            self._json({"error": "empty"}, 400)
            return
        if status == "persistence_error":
            self._json({"error": "runtime journal unavailable"}, 503)
            return
        self._json({"status": status})


class _IPv6ChatServer(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def _bind(host: str, port: int) -> ThreadingHTTPServer:
    """Bind only the requested port; never start a second console nearby."""
    server_type = _IPv6ChatServer if host == "::1" else ThreadingHTTPServer
    return server_type((host, port), ChatHandler)


def serve(chat, host="127.0.0.1", port=8766, *, open_browser=False,
          on_started=None) -> int:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("web chat binds to loopback only")
    ChatHandler.chat = chat
    server = _bind(host, port)
    try:
        actual_port = server.server_address[1]
        if on_started:
            on_started(actual_port)
        url_host = f"[{host}]" if ":" in host else host
        url = f"http://{url_host}:{actual_port}/"
        print(f"web: {url}", flush=True)
        if open_browser:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    return 0


def serve_background(chat, host="127.0.0.1", port=0) -> ThreadingHTTPServer:
    ChatHandler.chat = chat
    server = ThreadingHTTPServer((host, port), ChatHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
