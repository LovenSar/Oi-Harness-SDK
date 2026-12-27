"""WebSocket MCP client.

JSON-RPC messages ride a single WebSocket connection.  The transport is
injectable: tests pass an in-memory fake session and never open a real socket.
When no transport is supplied, the optional ``websockets`` package is imported
lazily; a missing package raises a clear :class:`MCPError` instead of a bare
``ImportError``.

The lifecycle mirrors the stdio and HTTP clients: ``initialize`` /
``tools/list`` go through :meth:`ConnectionLifecycle.run_idempotent`, while
``tools/call`` goes through :meth:`ConnectionLifecycle.invoke_once` and is
never replayed after a failure.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from ..transport import dumps, loads
from .mcp_errors import MCPError, MCPSessionError
from .mcp_http import _id_matches
from .mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionUnavailable,
    MCPProtocolMethodsMixin,
)

_DEFAULT_MAXIMUM = 8 * 1024 * 1024


class MCPWebSocketError(MCPError):
    """The WebSocket MCP endpoint returned an unusable response."""


class MCPWebSocketClient(MCPProtocolMethodsMixin):
    """Minimal WebSocket MCP client: initialize, list, call, close."""

    def __init__(self, url: str, token: str = "", timeout: float = 60,
                 maximum: int = _DEFAULT_MAXIMUM, *,
                 headers: Mapping[str, str] | None = None,
                 transport: Any = None,
                 lifecycle: ConnectionLifecycle | None = None,
                 client_capabilities: Mapping | None = None,
                 client_info: Mapping | None = None,
                 protocol_version: str | None = None,
                 notification_handler=None,
                 request_handler=None):
        if not isinstance(url, str) or not url.startswith(("ws://", "wss://")):
            raise ValueError("MCP url must be a ws(s) URL")
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or timeout <= 0):
            raise ValueError("timeout must be a positive number")
        if type(maximum) is not int or maximum < 1024:
            raise ValueError("maximum must be an integer >= 1024")
        self.url = url
        self.token = str(token or "")
        self.timeout = float(timeout)
        self.maximum = int(maximum)
        self.headers = dict(headers or {})
        self._transport = transport
        self._session: Any = None
        self._next_id = 0
        self.session_invalid = False
        self._lock = threading.RLock()
        self.lifecycle = lifecycle or ConnectionLifecycle()
        self._configure_protocol(
            client_capabilities=client_capabilities,
            client_info=client_info,
            protocol_version=protocol_version,
            notification_handler=notification_handler,
            request_handler=request_handler,
        )

    @property
    def connection_state(self):
        return self.lifecycle.state

    # ------------------------------------------------------------------
    # Transport plumbing
    # ------------------------------------------------------------------

    def _request_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Mozilla/5.0 (compatible; Oi-Agent/1.0)",
        }
        headers.update(self.headers)
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.negotiated_protocol_version:
            headers["MCP-Protocol-Version"] = self.negotiated_protocol_version
        return headers

    def _connect_websocket(self) -> Any:
        try:
            import websockets
        except ImportError as exc:
            raise MCPError(
                "websockets package is required for the WebSocket MCP transport; "
                "install 'websockets' to enable this transport"
            ) from exc
        try:
            return websockets.connect(
                self.url,
                additional_headers=self._request_headers(),
                open_timeout=self.timeout,
                max_size=self.maximum,
            )
        except (OSError, TimeoutError, ConnectionError) as exc:
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc

    def _ensure_session(self) -> Any:
        with self._lock:
            if self._session is not None:
                return self._session
            if self._transport is None:
                session = self._connect_websocket()
            elif callable(self._transport):
                session = self._transport(
                    self.url, self._request_headers(), self.timeout, self.maximum
                )
            else:
                session = self._transport
            self._session = session
            return session

    def _drop_session(self) -> None:
        with self._lock:
            session, self._session = self._session, None
            self.session_invalid = True
        if session is not None:
            try:
                close = getattr(session, "close", None)
                if callable(close):
                    close()
            except OSError:
                pass

    def _send_raw(self, message: dict) -> None:
        session = self._ensure_session()
        payload = dumps(message)
        if len(payload.encode("utf-8")) > self.maximum:
            raise MCPWebSocketError("MCP message exceeds size limit")
        try:
            send_text = getattr(session, "send_text", None)
            if callable(send_text):
                send_text(payload)
            else:
                session.send(payload)
        except (OSError, TimeoutError, ConnectionError) as exc:
            self._drop_session()
            raise MCPSessionError(
                f"MCP session invalidated: write failed: {exc}"
            ) from exc

    def _read_one(self) -> dict:
        session = self._ensure_session()
        try:
            raw = session.recv()
        except (OSError, TimeoutError, ConnectionError) as exc:
            self._drop_session()
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
        text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", "replace")
        if len(text.encode("utf-8")) > self.maximum:
            self._drop_session()
            raise MCPWebSocketError("MCP message exceeds size limit")
        try:
            message = loads(text)
        except ValueError as exc:
            raise MCPWebSocketError("MCP WebSocket response was not JSON") from exc
        if not isinstance(message, dict):
            raise MCPWebSocketError("MCP WebSocket response was not a JSON object")
        return message

    def _read_response(self, expected_id: int) -> dict:
        while True:
            message = self._read_one()
            if "method" in message:
                self._dispatch_protocol_message(message)
                continue
            if "id" not in message:
                continue
            if _id_matches(message, expected_id):
                return message

    # ------------------------------------------------------------------
    # JSON-RPC surface
    # ------------------------------------------------------------------

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            if self.session_invalid and method != "initialize":
                raise MCPSessionError(
                    "MCP session is invalid; refusing to replay the call"
                )
            self._next_id += 1
            request_id = self._next_id
        self._send_raw({
            "jsonrpc": "2.0", "id": request_id,
            "method": method, "params": params or {},
        })
        message = self._read_response(request_id)
        if not _id_matches(message, request_id):
            raise MCPWebSocketError(
                f"MCP WebSocket response had no matching message for request id {request_id!r}"
            )
        if "error" in message:
            raise MCPWebSocketError(str(message.get("error")))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send_raw({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _initialize_raw(self) -> dict:
        with self._lock:
            self.session_invalid = False
            self.negotiated_protocol_version = None
        result = self._record_initialize_result(
            self.request("initialize", self._initialize_params())
        )
        self.notify("notifications/initialized")
        return result

    def initialize(self) -> dict:
        try:
            return self.lifecycle.run_idempotent(self._initialize_raw)
        except ConnectionUnavailable as exc:
            raise MCPWebSocketError(str(exc)) from exc

    def _list_tools_raw(self) -> list[dict]:
        with self._lock:
            if self.session_invalid:
                self._initialize_raw()
        result = self.request("tools/list")
        tools = result.get("tools")
        return [tool for tool in tools
                if isinstance(tool, dict)] if isinstance(tools, list) else []

    def list_tools(self) -> list[dict]:
        try:
            return self.lifecycle.run_idempotent(self._list_tools_raw)
        except ConnectionUnavailable as exc:
            raise MCPWebSocketError(str(exc)) from exc

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        try:
            return self.lifecycle.invoke_once(
                lambda: self.request(
                    "tools/call", {"name": name, "arguments": arguments or {}}))
        except ConnectionUnavailable as exc:
            raise MCPWebSocketError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Lifecycle plumbing
    # ------------------------------------------------------------------

    def close(self) -> None:
        self._drop_session()

    def disable(self) -> None:
        """Drop the WebSocket and refuse calls until ``enable``."""
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        """Allow calls again and re-run ``initialize``."""
        self.lifecycle.enable()
        with self._lock:
            self.session_invalid = False
            self._session = None
        return self.initialize()

    def __enter__(self) -> "MCPWebSocketClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
