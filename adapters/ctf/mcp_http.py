"""Streamable HTTP MCP client for the CTFY platform.

The platform exposes JSON-RPC over POST and may answer either JSON or an SSE
event stream.  This client keeps the transport small and read-only by default;
tool invocation is still explicit through call_tool().
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from oi_core.extensions.mcp_lifecycle import (
    ConnectionLifecycle, ConnectionUnavailable,
)


class MCPHttpError(RuntimeError):
    pass


class MCPSessionError(MCPHttpError):
    """The HTTP MCP session can no longer accept a replay of the failed call."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.session_invalid = True


def _decode_body(raw: str):
    text = (raw or "").strip()
    if not text:
        return {}
    if text.startswith("event:") or text.startswith("data:"):
        messages = []
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data:
                continue
            try:
                messages.append(json.loads(data))
            except ValueError:
                continue
        if not messages:
            raise MCPHttpError("MCP SSE response had no JSON data")
        return messages[-1]
    try:
        return json.loads(text)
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
        self.lifecycle = lifecycle or ConnectionLifecycle()

    @property
    def connection_state(self):
        return self.lifecycle.state

    def close(self) -> None:
        self.session_id = ""
        self.session_invalid = True

    def disable(self) -> None:
        """Drop the HTTP session and refuse calls until ``enable``."""
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        """Allow calls again and re-run ``initialize``."""
        self.lifecycle.enable()
        self.session_invalid = False
        self.session_id = ""
        return self.initialize()

    def _post(self, payload: dict) -> dict:
        if self.session_invalid:
            raise MCPSessionError("MCP session is invalid; refusing to replay the call")
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "Mozilla/5.0 (compatible; TPCTF-Agent/1.0)",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    self.session_id = session
                raw = response.read(self.maximum + 1)
                if len(raw) > self.maximum:
                    raise MCPHttpError("MCP response exceeds size limit")
        except urllib.error.HTTPError as exc:
            detail = exc.read(2000).decode("utf-8", "replace")
            if exc.code in {404, 410} or "session" in detail.lower():
                self.session_id = ""
                self.session_invalid = True
                raise MCPSessionError(
                    f"MCP session invalidated: HTTP {exc.code}: {detail[:500]}") from exc
            raise MCPHttpError(f"MCP HTTP {exc.code}: {detail[:500]}") from exc
        except OSError as exc:
            self.session_invalid = True
            raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
        return _decode_body(raw.decode("utf-8", "replace"))

    def request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        request_id = self._next_id
        message = self._post({"jsonrpc": "2.0", "id": request_id,
                              "method": method, "params": params or {}})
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
