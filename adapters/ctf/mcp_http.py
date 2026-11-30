"""Streamable HTTP MCP client for the CTFY platform.

The platform exposes JSON-RPC over POST and may answer either JSON or an SSE
event stream.  This client keeps the transport small and read-only by default;
tool invocation is still explicit through call_tool().
"""
from __future__ import annotations

import os
import threading
from typing import Any

import httpx

from oi_core.extensions.mcp_lifecycle import (
    ConnectionLifecycle, ConnectionUnavailable,
)
from oi_core.transport import (
    MAX_ERROR_BODY_BYTES,
    dumps_bytes,
    iter_sse_events,
    loads,
    read_bounded_bytes,
    stream_request,
)


class MCPHttpError(RuntimeError):
    pass


class MCPSessionError(MCPHttpError):
    """The HTTP MCP session can no longer accept a replay of the failed call."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.session_invalid = True


def _decode_body(raw: str, *, expected_id: Any = None):
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("event:") or text.startswith("data:"):
        messages = []
        for _event_type, data in iter_sse_events(text.splitlines()):
            stripped = data.strip()
            if not stripped or stripped == "[DONE]":
                continue
            try:
                messages.append(loads(data))
            except ValueError:
                continue
        if not messages:
            raise MCPHttpError("MCP SSE response had no JSON data")
        if expected_id is not None:
            for item in messages:
                if isinstance(item, dict) and item.get("id") == expected_id:
                    return item
            raise MCPHttpError(
                f"MCP SSE response had no matching message for id {expected_id!r}"
            )
        return messages[-1]
    try:
        return loads(text)
    except ValueError as exc:
        raise MCPHttpError("MCP response was not JSON") from exc


class MCPHttpClient:
    def __init__(self, url: str, token: str | None = None, timeout: float = 60,
                 maximum: int = 8 * 1024 * 1024,
                 *, lifecycle: ConnectionLifecycle | None = None):
        self.url = url
        self.token = token if token is not None else os.environ.get("CTFY_TOKEN", "")
        if not self.url or not self.token:
            raise ValueError("MCP URL and token are required")
        self.timeout = float(timeout)
        self.maximum = int(maximum)
        self.session_id = ""
        self._next_id = 0
        self.session_invalid = False
        self._lock = threading.RLock()
        self.lifecycle = lifecycle or ConnectionLifecycle()

    @property
    def connection_state(self):
        return self.lifecycle.state

    def close(self) -> None:
        with self._lock:
            self.session_id = ""
            self.session_invalid = True

    def disable(self) -> None:
        """Drop the HTTP session and refuse calls until ``enable``."""
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        """Allow calls again and re-run ``initialize``."""
        self.lifecycle.enable()
        with self._lock:
            self.session_invalid = False
            self.session_id = ""
        return self.initialize()

    def _read_sse_stream(self, response: httpx.Response, expected_id: Any) -> dict:
        def _bounded_lines():
            total = 0
            for line in response.iter_lines():
                total += len(line.encode("utf-8", "replace")) + 1
                if total > self.maximum:
                    raise MCPHttpError("MCP response exceeds size limit")
                yield line

        last_message: dict | None = None
        for _event_type, data in iter_sse_events(_bounded_lines()):
            stripped = data.strip()
            if not stripped or stripped == "[DONE]":
                continue
            try:
                message = loads(data)
            except ValueError:
                continue
            if expected_id is not None:
                if isinstance(message, dict) and message.get("id") == expected_id:
                    return message
            elif isinstance(message, dict):
                last_message = message
        if expected_id is not None:
            raise MCPHttpError(
                f"MCP SSE response had no matching message for id {expected_id!r}"
            )
        if last_message is None:
            return {}
        return last_message

    def _post(self, payload: dict, *, expected_id: Any = None) -> dict:
        with self._lock:
            if self.session_invalid:
                raise MCPSessionError("MCP session is invalid; refusing to replay the call")
            session_id = self.session_id
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Mozilla/5.0 (compatible; TPCTF-Agent/1.0)",
        }
        if session_id:
            headers["Mcp-Session-Id"] = session_id
        body_bytes = dumps_bytes(payload)
        try:
            with stream_request(
                "POST",
                self.url,
                headers=headers,
                content=body_bytes,
                timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    with self._lock:
                        self.session_id = session
                status = response.status_code
                if status >= 400:
                    chunks: list[bytes] = []
                    total = 0
                    limit = min(self.maximum, MAX_ERROR_BODY_BYTES, 2000)
                    for chunk in response.iter_bytes():
                        if not chunk:
                            continue
                        piece = chunk[: limit - total]
                        if piece:
                            chunks.append(piece)
                            total += len(piece)
                        if total >= limit:
                            break
                    detail = b"".join(chunks).decode("utf-8", "replace")
                    if status in {404, 410} or "session" in detail.lower():
                        with self._lock:
                            self.session_id = ""
                            self.session_invalid = True
                        err = MCPSessionError(
                            f"MCP session invalidated: HTTP {status}: {detail[:500]}"
                        )
                        err.http_status = status
                        raise err
                    err = MCPHttpError(f"MCP HTTP {status}: {detail[:500]}")
                    err.http_status = status
                    raise err
                content_type = (response.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in content_type and hasattr(response, "iter_lines"):
                    return self._read_sse_stream(response, expected_id=expected_id)
                try:
                    raw = read_bounded_bytes(response, max_bytes=self.maximum)
                except ValueError as exc:
                    raise MCPHttpError("MCP response exceeds size limit") from exc
        except (MCPHttpError, MCPSessionError):
            raise
        except (httpx.TransportError, TimeoutError, OSError) as exc:
            with self._lock:
                self.session_invalid = True
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
        return _decode_body(raw.decode("utf-8", "replace"), expected_id=expected_id)

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
        message = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
            expected_id=request_id,
        )
        if not isinstance(message, dict):
            raise MCPHttpError("MCP response must be an object")
        if message.get("id") not in (None, request_id):
            raise MCPHttpError("MCP response id does not match the request")
        if "error" in message:
            raise MCPHttpError(str(message.get("error")))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _initialize_raw(self) -> dict:
        with self._lock:
            self.session_invalid = False
            self.session_id = ""
            result = self.request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tpctf-agent", "version": "1.0"},
            })
            self.notify("notifications/initialized")
            return result

    def initialize(self) -> dict:
        try:
            return self.lifecycle.run_idempotent(self._initialize_raw)
        except ConnectionUnavailable as exc:
            raise MCPHttpError(str(exc)) from exc

    def _list_tools_raw(self) -> list[dict]:
        if self.session_invalid:
            self._initialize_raw()
        try:
            result = self.request("tools/list")
        except MCPSessionError:
            if not self.session_invalid:
                raise
            self._initialize_raw()
            result = self.request("tools/list")
        tools = result.get("tools")
        return [tool for tool in tools if isinstance(tool, dict)] if isinstance(tools, list) else []

    def list_tools(self) -> list[dict]:
        try:
            return self.lifecycle.run_idempotent(self._list_tools_raw)
        except ConnectionUnavailable as exc:
            raise MCPHttpError(str(exc)) from exc

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        try:
            return self.lifecycle.invoke_once(
                lambda: self.request(
                    "tools/call", {"name": name, "arguments": arguments or {}}))
        except ConnectionUnavailable as exc:
            raise MCPHttpError(str(exc)) from exc

    @staticmethod
    def tool_text(result: dict) -> str:
        content = result.get("content") if isinstance(result, dict) else None
        if isinstance(content, list):
            return "\n".join(str(item.get("text", "")) for item in content
                             if isinstance(item, dict) and item.get("text") is not None)
        return ""
