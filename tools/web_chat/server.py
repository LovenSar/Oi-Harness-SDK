"""Minimal HTTP/SSE console for one AgentRuntime conversation.

Routes:
  GET  /              single-page UI
  GET  /api/state     current messages and run status
  GET  /api/events    SSE stream of kernel events, tool calls, thinking, logs
  POST /api/chat      {"message": "..."} starts one run in a worker thread
  POST /api/reset     clears the conversation
"""
from __future__ import annotations

import json
import logging
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from oi_core.engine import AgentRuntime, RuntimeHooks
from oi_core.policy import AllowAllPolicy
from oi_core.tools import TOOL_SPECS, ToolSpec

from .model import OpenAIChatAdapter
from .page import PAGE
from .tools import WebToolExecutor

WEB_TOOL_SPECS = {
    "bash": TOOL_SPECS["bash"],
    "read_file": TOOL_SPECS["read_file"],
    "write_file": TOOL_SPECS["write_file"],
    "list_dir": ToolSpec("list_dir", ("path",), read_only=True, parallel_safe=True,
                         capabilities=("filesystem.read",), micro_compactable=True),
}

SYSTEM_PROMPT = (
    "You are a debugging assistant running on the oi_core execution kernel. "
    "Use tools when they help. Keep answers short. "
    "The workspace is the current directory; paths outside it are rejected."
)


class EventHub:
    """A bounded in-memory event log with a cursor-based blocking read."""

    def __init__(self, limit: int = 4000) -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=limit)
        self._sequence = 0
        self._condition = threading.Condition()

    def publish(self, kind: str, **payload: Any) -> dict[str, Any]:
        with self._condition:
            self._sequence += 1
            item = {"seq": self._sequence, "ts": round(time.time(), 3),
                    "kind": kind, **payload}
            self._items.append(item)
            self._condition.notify_all()
            return item

    def wait(self, cursor: int, timeout: float = 15.0) -> list[dict[str, Any]]:
        with self._condition:
            if self._sequence <= cursor:
                self._condition.wait(timeout)
            return [item for item in self._items if item["seq"] > cursor]

    def snapshot(self, limit: int = 300) -> list[dict[str, Any]]:
        with self._condition:
            return list(self._items)[-limit:]


class HubLogHandler(logging.Handler):
    """Forward Python log records to the SSE hub as ``log`` events."""

    def __init__(self, hub: EventHub, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.hub = hub
        self.marker = "web_chat_hub"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.hub.publish("log", level=record.levelname.lower(),
                             message=self.format(record),
                             logger_name=record.name)
        except Exception:
            pass


class ChatSession:
    """One conversation, serialized through a single worker thread per run."""

    def __init__(self, workspace: Path, *, model: str | None = None,
                 base_url: str | None = None, context_window: int = 32000,
                 compact_budget: int = 16000, adapter: Any | None = None,
                 executor: Any | None = None) -> None:
        self.workspace = Path(workspace).resolve()
        self.hub = EventHub()
        self.adapter = adapter if adapter is not None else OpenAIChatAdapter(
            base_url=base_url, model=model, tool_specs=WEB_TOOL_SPECS)
        self.executor = executor if executor is not None else WebToolExecutor(self.workspace)
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT}]
        self.lock = threading.Lock()
        self.busy = False
        self.status = "idle"
        self.thread: threading.Thread | None = None
        self.context_window = context_window
        self.compact_budget = compact_budget
        self._run_count = 0
        self._attach_log_handler()

    def _attach_log_handler(self) -> None:
        handler = HubLogHandler(self.hub)
        handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
        for name in ("oi_core", "tools.web_chat"):
            logger = logging.getLogger(name)
            if not any(getattr(item, "marker", "") == handler.marker
                       for item in logger.handlers):
                logger.addHandler(handler)
        if logging.getLogger("oi_core").level > logging.INFO:
            logging.getLogger("oi_core").setLevel(logging.INFO)

    # -- hooks --------------------------------------------------------
    def _on_event(self, event) -> None:
        payload = dict(getattr(event, "payload", {}) or {})
        self.hub.publish(
            "kernel_event",
            event_kind=str(getattr(event, "kind", "")),
            sequence=int(getattr(event, "sequence", 0) or 0),
            run_id=str(getattr(event, "run_id", "") or ""),
            turn_id=str(getattr(event, "turn_id", "") or ""),
            payload=payload)

    def _on_response(self, response) -> None:
        reasoning = str(getattr(response, "reasoning", "") or "")
        if reasoning:
            self.hub.publish("thinking", text=reasoning,
                             model=getattr(self.adapter, "model", ""))
        request_messages = getattr(self.adapter, "last_request_messages", []) or []
        if request_messages:
            self.hub.publish(
                "model_request",
                count=len(request_messages),
                messages=[{"role": str(item.get("role") or ""),
                           "content": str(item.get("content") or "")[:600]}
                          for item in request_messages[-12:]])
        for call in getattr(response, "tool_calls", ()) or ():
            self.hub.publish("tool_call", call_id=call.id, name=call.name,
                             arguments=dict(call.arguments))
        metrics = dict(getattr(response, "metrics", {}) or {})
        self.hub.publish(
            "model_response",
            text=str(getattr(response, "text", "") or ""),
            finish_reason=str(getattr(response, "finish_reason", "") or ""),
            input_tokens=getattr(response, "input_tokens", None),
            output_tokens=getattr(response, "output_tokens", None),
            reasoning_chars=len(reasoning),
            metrics=metrics)
        self.hub.publish(
            "log", level="info",
            message=(f"model response: finish={getattr(response, 'finish_reason', '')} "
                     f"in={getattr(response, 'input_tokens', None)} "
                     f"out={getattr(response, 'output_tokens', None)} "
                     f"reasoning={len(reasoning)} chars"))

    def _on_stop(self, context) -> None:
        self.hub.publish("log", level="info",
                         message=f"run stopped: status={getattr(context, 'status', '')} "
                                 f"reason={getattr(context, 'reason', '')}")

    def _on_compact(self, phase: str, context) -> None:
        summary = str(getattr(context, "summary", "") or "")
        if phase == "before" and not summary:
            # before_compact fires on every turn; only surface it when it
            # actually carries a summary, otherwise the feed is pure noise.
            return
        self.hub.publish(
            "compaction",
            phase=phase,
            trigger=str(getattr(context, "trigger", "") or ""),
            messages=int(getattr(context, "message_count", 0) or 0),
            estimated_tokens=int(getattr(context, "estimated_tokens", 0) or 0),
            summary=summary[:2000])

    # -- run ----------------------------------------------------------
    def start_run(self, user_text: str) -> bool:
        with self.lock:
            if self.busy:
                return False
            self.busy = True
            self.status = "running"
        self.messages.append({"role": "user", "content": user_text})
        self.hub.publish("user_message", text=user_text)
        self.thread = threading.Thread(target=self._run_once, daemon=True)
        self.thread.start()
        return True

    def _run_once(self) -> None:
        self._run_count += 1
        run_id = ""
        started = time.monotonic()
        try:
            runtime = AgentRuntime(
                self.adapter, self.executor, self.messages,
                tool_specs=WEB_TOOL_SPECS,
                hooks=RuntimeHooks(on_event=self._on_event,
                                   on_response=self._on_response,
                                   on_stop=self._on_stop,
                                   before_compact=lambda ctx: self._on_compact("before", ctx),
                                   after_compact=lambda ctx: self._on_compact("after", ctx)),
                session_id="web-chat",
                max_turns=0,
                context_window_tokens=self.context_window,
                compact_budget_tokens=self.compact_budget,
                policy=AllowAllPolicy(),
                workspace=str(self.workspace),
            )
            run_id = runtime.run_id
            self.hub.publish("run_started", run_id=run_id,
                             messages=len(self.messages),
                             workspace=str(self.workspace))
            result = runtime.run()
            self.messages = result.messages
            self.status = str(getattr(result.status, "value", result.status))
            self.hub.publish(
                "run_finished",
                run_id=run_id,
                status=self.status,
                turns=result.turns,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                error=result.error,
                error_kind=result.error_kind,
                seconds=round(time.monotonic() - started, 3),
                messages=len(self.messages))
        except Exception as exc:
            self.status = "exception"
            self.hub.publish("log", level="error",
                             message=f"{type(exc).__name__}: {exc}")
            self.hub.publish("run_finished", run_id=run_id, status="exception",
                             error=str(exc)[:500], seconds=round(time.monotonic() - started, 3),
                             traceback=traceback.format_exc()[:4000])
        finally:
            with self.lock:
                self.busy = False
            self.hub.publish("state", busy=False, status=self.status,
                             messages=len(self.messages))

    def reset(self) -> None:
        with self.lock:
            if self.busy:
                return
            self.messages = [{"role": "system", "content": SYSTEM_PROMPT}]
            self.status = "idle"
        self.hub.publish("reset")
        self.hub.publish("state", busy=False, status=self.status, messages=1)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"busy": self.busy, "status": self.status,
                    "messages": [dict(item) for item in self.messages],
                    "events": self.hub.snapshot(),
                    "model": getattr(self.adapter, "model", type(self.adapter).__name__),
                    "base_url": getattr(self.adapter, "base_url", ""),
                    "workspace": str(self.workspace)}


class ChatHandler(BaseHTTPRequestHandler):
    session: ChatSession

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: bytes | str, content_type: str) -> None:
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, payload: Any, status: int = 200) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 1_000_000:
            return None
        try:
            value = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._json(self.session.snapshot())
            return
        if path == "/api/events":
            self._stream_events()
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/chat":
            body = self._read_json() or {}
            text = str(body.get("message") or "").strip()
            if not text:
                self._json({"error": "message is required"}, 400)
                return
            accepted = self.session.start_run(text)
            self._json({"accepted": accepted,
                        "busy": self.session.busy}, 202 if accepted else 409)
            return
        if path == "/api/reset":
            self.session.reset()
            self._json({"ok": True})
            return
        self._json({"error": "not found"}, 404)

    def _stream_events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        cursor = 0
        last_event_id = self.headers.get("Last-Event-ID", "")
        if last_event_id:
            try:
                cursor = max(0, int(last_event_id))
            except ValueError:
                cursor = 0
        try:
            while True:
                events = self.session.hub.wait(cursor, 15)
                if not events:
                    self.wfile.write(b": ping\n\n")
                for event in events:
                    cursor = max(cursor, int(event["seq"]))
                    body = json.dumps(event, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"id: " + str(cursor).encode() + b"\n")
                    self.wfile.write(b"data: " + body + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
            return


def serve(session: ChatSession, host: str = "127.0.0.1", port: int = 8767) -> ThreadingHTTPServer:
    ChatHandler.session = session
    server = ThreadingHTTPServer((host, port), ChatHandler)
    return server


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Minimal oi_core web console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--workspace", default="_temp/web_chat")
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--context-window", type=int, default=32000)
    parser.add_argument("--compact-budget", type=int, default=16000)
    args = parser.parse_args()

    workspace = Path(args.workspace)
    session = ChatSession(workspace, model=args.model, base_url=args.base_url,
                          context_window=args.context_window,
                          compact_budget=args.compact_budget)
    server = serve(session, args.host, args.port)
    print(f"oi web chat: http://{args.host}:{args.port}/")
    print(f"model={session.adapter.model} base_url={session.adapter.base_url}")
    print(f"workspace={session.workspace}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
