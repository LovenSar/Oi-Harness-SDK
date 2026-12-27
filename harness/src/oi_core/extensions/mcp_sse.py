"""Legacy HTTP+SSE MCP client.

The old MCP HTTP transport opens an SSE stream with ``GET``; the first
``event: endpoint`` frame announces the session-specific ``POST`` endpoint.
JSON-RPC requests are then POSTed there and answered with plain JSON or an SSE
event stream.  The transport is injectable so tests use an in-memory fake and
never open a socket.  The default network implementation uses ``httpx``, which
is a regular kernel dependency.

Lifecycle and replay rules match the other clients: ``initialize`` /
``tools/list`` are idempotent, ``tools/call`` is invoked once and is never
replayed after a failure.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import urljoin

from ..transport import MAX_ERROR_BODY_BYTES, dumps_bytes, iter_sse_events
from .mcp_errors import MCPError, MCPSessionError
from .mcp_http import _decode_body, _decode_messages, _id_matches, _select_message
from .mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionUnavailable,
    MCPProtocolMethodsMixin,
)

_DEFAULT_MAXIMUM = 8 * 1024 * 1024


class MCPSseError(MCPError):
    """The legacy SSE MCP endpoint returned an unusable response."""


def _extract_endpoint(events) -> str:
    """Pull the POST endpoint out of the first ``event: endpoint`` SSE frame."""
    for event_type, data in events:
        if event_type == "endpoint":
            endpoint = data.strip()
            if endpoint:
                return endpoint
    raise MCPSseError("MCP SSE stream did not announce an endpoint")


class _HttpxSseSession:
    """Default network session: one GET stream for discovery, one POST per call."""

    def __init__(self, timeout: float, maximum: int) -> None:
        import httpx

        self._client = httpx.Client(timeout=timeout, follow_redirects=False)
        self._timeout = timeout
        self._maximum = maximum

    def open_endpoint(self, url: str, headers: Mapping[str, str],
                      timeout: float) -> str:
        with self._client.stream("GET", url, headers=headers) as response:
            if response.status_code >= 400:
                raise MCPSseError(
                    f"MCP SSE stream HTTP {response.status_code}: "
                    f"{self._read_error(response)}"
                )
            return _extract_endpoint(iter_sse_events(response.iter_lines()))

    def post(self, endpoint: str, payload: dict, headers: Mapping[str, str],
             timeout: float, maximum: int) -> tuple[int, Mapping[str, str], str]:
        response = self._client.post(
            endpoint, content=dumps_bytes(payload), headers=headers,
            timeout=timeout, follow_redirects=False,
        )
        return response.status_code, dict(response.headers), response.text

    def _read_error(self, response: Any) -> str:
        chunks: list[bytes] = []
        total = 0
        limit = min(self._maximum, MAX_ERROR_BODY_BYTES, 2000)
        for chunk in response.iter_bytes():
            if not chunk:
                continue
            piece = chunk[: limit - total]
            if piece:
                chunks.append(piece)
                total += len(piece)
            if total >= limit:
                break
        return b"".join(chunks).decode("utf-8", "replace")

    def close(self) -> None:
        self._client.close()


class MCPSseClient(MCPProtocolMethodsMixin):
    """Minimal legacy HTTP+SSE MCP client: initialize, list, call, close."""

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
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise ValueError("MCP url must be an http(s) URL")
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
        self.endpoint = ""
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
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Mozilla/5.0 (compatible; Oi-Agent/1.0)",
        }
        headers.update(self.headers)
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.negotiated_protocol_version:
            headers["MCP-Protocol-Version"] = self.negotiated_protocol_version
        return headers

    def _ensure_session(self) -> Any:
        with self._lock:
            if self._session is not None:
                return self._session
            if self._transport is None:
                session = _HttpxSseSession(self.timeout, self.maximum)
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
            self.endpoint = ""
            self.session_invalid = True
        if session is not None:
            try:
                close = getattr(session, "close", None)
                if callable(close):
                    close()
            except OSError:
                pass

    def _ensure_endpoint(self) -> str:
        with self._lock:
            if self.endpoint:
                return self.endpoint
        session = self._ensure_session()
        try:
            endpoint = session.open_endpoint(
                self.url, self._request_headers(), self.timeout)
        except (OSError, TimeoutError, ConnectionError) as exc:
            self._drop_session()
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
        endpoint = str(endpoint or "").strip()
        if not endpoint:
            raise MCPSseError("MCP SSE stream did not announce an endpoint")
        if not endpoint.startswith(("http://", "https://")):
            endpoint = urljoin(self.url, endpoint)
        with self._lock:
            self.endpoint = endpoint
        return endpoint

    def _raise_http_error(self, status: int, detail: str) -> None:
        if status in {404, 410} or "session" in detail.lower():
            self._drop_session()
            err = MCPSessionError(
                f"MCP session invalidated: HTTP {status}: {detail[:500]}"
            )
            err.http_status = status
            raise err
        err = MCPSseError(f"MCP HTTP {status}: {detail[:500]}")
        err.http_status = status
        raise err

    def _post(
        self,
        payload: dict,
        *,
        expected_id: Any = None,
        dispatch: bool = True,
    ) -> dict:
        endpoint = self._ensure_endpoint()
        session = self._ensure_session()
        headers = self._request_headers()
        try:
            status, _resp_headers, body = session.post(
                endpoint, payload, headers, self.timeout, self.maximum
            )
        except (OSError, TimeoutError, ConnectionError) as exc:
            self._drop_session()
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
        if len(body.encode("utf-8")) > self.maximum:
            raise MCPSseError("MCP response exceeds size limit")
        if status >= 400:
            self._raise_http_error(status, body)
        if not dispatch:
            return _decode_body(body, expected_id=expected_id)
        if not body.strip():
            return {}
        messages = _decode_messages(body)
        self._dispatch_protocol_messages(messages)
        return _select_message(messages, expected_id)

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
        message = self._post(
            {"jsonrpc": "2.0", "id": request_id,
             "method": method, "params": params or {}},
            expected_id=request_id,
        )
        if not _id_matches(message, request_id):
            raise MCPSseError(
                f"MCP SSE response had no matching message for request id {request_id!r}"
            )
        if "error" in message:
            raise MCPSseError(str(message.get("error")))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _initialize_raw(self) -> dict:
        with self._lock:
            self.session_invalid = False
            self.endpoint = ""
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
            raise MCPSseError(str(exc)) from exc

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
            raise MCPSseError(str(exc)) from exc

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        try:
            return self.lifecycle.invoke_once(
                lambda: self.request(
                    "tools/call", {"name": name, "arguments": arguments or {}}))
        except ConnectionUnavailable as exc:
            raise MCPSseError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Lifecycle plumbing
    # ------------------------------------------------------------------

    def close(self) -> None:
        self._drop_session()

    def disable(self) -> None:
        """Drop the SSE session and refuse calls until ``enable``."""
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        """Allow calls again and re-run ``initialize``."""
        self.lifecycle.enable()
        with self._lock:
            self.session_invalid = False
            self._session = None
            self.endpoint = ""
        return self.initialize()

    def __enter__(self) -> "MCPSseClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
