"""Streamable HTTP MCP client.

JSON-RPC is POSTed to one endpoint; the server may answer with plain JSON or
an SSE event stream.  Authentication is optional: a local gateway may need no
token, while a remote server can pass one.  The transport is injectable so
tests never open a socket.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping

from .mcp_errors import MCPError, MCPSessionError
from .mcp_lifecycle import ConnectionLifecycle, ConnectionUnavailable


class MCPHttpError(MCPError):
    """The HTTP MCP endpoint returned an unusable response."""


Transport = Callable[[str, dict, Mapping[str, str], float, int],
                     tuple[int, Mapping[str, str], str]]


def _header(headers: Mapping[str, str], name: str) -> str:
    lowered = name.casefold()
    for key, value in headers.items():
        if str(key).casefold() == lowered:
            return str(value)
    return ""


def _decode_messages(raw: str) -> list[dict]:
    text = raw or ""
    if not text.strip():
        return []
    lines = text.splitlines()
    if any(line.startswith(("event:", "data:", "id:", "retry:"))
           for line in lines):
        messages: list[dict] = []
        data_lines: list[str] = []

        def flush_event() -> None:
            if not data_lines:
                return
            data = "\n".join(data_lines)
            data_lines.clear()
            if data == "[DONE]":
                return
            try:
                value = json.loads(data)
            except ValueError as exc:
                raise MCPHttpError("MCP SSE event was not JSON") from exc
            if isinstance(value, dict):
                messages.append(value)

        for line in lines:
            if not line:
                flush_event()
            elif line.startswith(":"):
                continue
            elif line.startswith("data:"):
                value = line[5:]
                data_lines.append(value[1:] if value.startswith(" ") else value)
        flush_event()
        if not messages:
            raise MCPHttpError("MCP SSE response had no JSON data")
        return messages
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise MCPHttpError("MCP response was not JSON") from exc
    return [value] if isinstance(value, dict) else []


def _decode_body(raw: str) -> dict:
    """Return the last decoded message (compatibility helper)."""
    messages = _decode_messages(raw)
    return messages[-1] if messages else {}


def _urlopen_transport(url: str, payload: dict, headers: Mapping[str, str],
                       timeout: float, maximum: int
                       ) -> tuple[int, Mapping[str, str], str]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers=dict(headers))
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            response_headers = dict(response.headers.items())
            raw = response.read(maximum + 1)
    except urllib.error.HTTPError as exc:
        body = exc.read(maximum + 1).decode("utf-8", "replace")
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, body
    return status, response_headers, raw.decode("utf-8", "replace")


class MCPHttpClient:
    """Minimal Streamable HTTP MCP client: initialize, list, call, close."""

    def __init__(self, url: str, token: str = "", timeout: float = 60,
                 maximum: int = 8 * 1024 * 1024, *,
                 headers: Mapping[str, str] | None = None,
                 transport: Transport | None = None,
                 lifecycle: ConnectionLifecycle | None = None):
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
        self._transport = transport or _urlopen_transport
        self.session_id = ""
        self._next_id = 0
        self.session_invalid = False
        self.lifecycle = lifecycle or ConnectionLifecycle()

    @property
    def connection_state(self):
        return self.lifecycle.state

    def close(self) -> None:
        self.session_id = ""
        self.session_invalid = True

    def disable(self) -> None:
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        self.lifecycle.enable()
        self.session_invalid = False
        self.session_id = ""
        return self.initialize()

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Mozilla/5.0 (compatible; Oi-Agent/1.0)",
        }
        headers.update(self.headers)
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _post(self, payload: dict) -> list[dict]:
        if self.session_invalid:
            raise MCPSessionError(
                "MCP session is invalid; refusing to replay the call")
        try:
            status, response_headers, body = self._transport(
                self.url, payload, self._request_headers(), self.timeout,
                self.maximum)
        except OSError as exc:
            self.session_invalid = True
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
        session = _header(response_headers, "Mcp-Session-Id")
        if session:
            self.session_id = session
        if len(body.encode("utf-8")) > self.maximum:
            raise MCPHttpError("MCP response exceeds size limit")
        if status in {404, 410} or (status >= 400 and "session" in body.lower()):
            self.session_id = ""
            self.session_invalid = True
            raise MCPSessionError(
                f"MCP session invalidated: HTTP {status}: {body[:500]}")
        if status >= 400:
            raise MCPHttpError(f"MCP HTTP {status}: {body[:500]}")
        return _decode_messages(body)

    def request(self, method: str, params: dict | None = None) -> dict:
        if self.session_invalid and method != "initialize":
            raise MCPSessionError(
                "MCP session is invalid; refusing to replay the call")
        self._next_id += 1
        request_id = self._next_id
        messages = self._post({"jsonrpc": "2.0", "id": request_id,
                               "method": method, "params": params or {}})
        candidates = [message for message in messages
                      if isinstance(message, dict)
                      and type(message.get("id")) is int
                      and message.get("id") == request_id]
        if len(candidates) != 1:
            raise MCPHttpError(
                "MCP response must contain exactly one matching request id")
        message = candidates[0]
        if "error" in message:
            raise MCPHttpError(str(message.get("error")))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _initialize_raw(self) -> dict:
        self.session_invalid = False
        self.session_id = ""
        result = self.request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "oi-agent", "version": "1.0"},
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
        result = self.request("tools/list")
        tools = result.get("tools")
        return [tool for tool in tools
                if isinstance(tool, dict)] if isinstance(tools, list) else []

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
            return "\n".join(
                str(item.get("text", "")) for item in content
                if isinstance(item, dict) and item.get("text") is not None)
        return ""
