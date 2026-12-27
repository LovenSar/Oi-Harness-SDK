"""Streamable HTTP MCP client.

JSON-RPC is POSTed to one endpoint; the server may answer with plain JSON or
an SSE event stream.  Authentication is optional: a local gateway may need no
token, while a remote server can pass one.  The transport is injectable so
tests never open a socket.
"""
from __future__ import annotations

import codecs
from collections.abc import Callable, Mapping
import json
import threading
from typing import Any

import httpx

from ..transport import (
    MAX_ERROR_BODY_BYTES,
    dumps_bytes,
    iter_sse_events,
    loads,
    read_bounded_bytes,
    stream_request,
)
from .mcp_errors import MCPError, MCPSessionError
from .mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionUnavailable,
    MCPProtocolMethodsMixin,
)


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


def _id_matches(message: Any, expected_id: Any) -> bool:
    if not isinstance(message, dict):
        return False
    msg_id = message.get("id")
    if type(expected_id) is int and type(msg_id) is not int:
        return False
    return msg_id == expected_id


def _decode_messages(raw: str) -> list[dict]:
    text = raw or ""
    if not text.strip():
        return []
    lines = text.splitlines()
    if any(line.startswith(("event:", "data:", "id:", "retry:"))
           for line in lines):
        messages: list[dict] = []
        for _event_type, data in iter_sse_events(lines):
            stripped = data.strip()
            if not stripped or stripped == "[DONE]":
                continue
            try:
                value = loads(data)
            except ValueError as exc:
                raise MCPHttpError("MCP SSE response contained invalid JSON") from exc
            if isinstance(value, dict):
                messages.append(value)
            elif isinstance(value, list):
                messages.extend(item for item in value if isinstance(item, dict))
        if not messages:
            raise MCPHttpError("MCP SSE response had no JSON data")
        return messages
    try:
        value = loads(text)
    except ValueError as exc:
        decoder = json.JSONDecoder()
        messages: list[dict] = []
        position = 0
        try:
            while position < len(text):
                while position < len(text) and text[position].isspace():
                    position += 1
                if position >= len(text):
                    break
                value, position = decoder.raw_decode(text, position)
                if isinstance(value, dict):
                    messages.append(value)
                elif isinstance(value, list):
                    messages.extend(item for item in value if isinstance(item, dict))
        except (json.JSONDecodeError, TypeError, ValueError) as parse_exc:
            raise MCPHttpError("MCP response was not JSON") from parse_exc
        if not messages:
            raise MCPHttpError("MCP response was not JSON") from exc
        return messages
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def _select_message(messages: list[dict], expected_id: Any = None) -> dict:
    if not messages:
        return {}
    if expected_id is not None:
        matches = [
            item for item in messages
            if "method" not in item and _id_matches(item, expected_id)
        ]
        if len(matches) > 1:
            raise MCPHttpError("MCP response must contain exactly one matching request id")
        if not matches:
            raise MCPHttpError(
                f"MCP SSE response had no matching message for matching request id {expected_id!r}"
            )
        return matches[0]
    return messages[-1]


def _decode_body(raw: str, *, expected_id: Any = None) -> dict:
    """Decode a plain JSON or SSE MCP response body."""
    text = (raw or "").strip()
    if not text:
        return {}
    messages = _decode_messages(raw)
    return _select_message(messages, expected_id)


class MCPHttpClient(MCPProtocolMethodsMixin):
    """Minimal Streamable HTTP MCP client: initialize, list, call, close."""

    def __init__(self, url: str, token: str = "", timeout: float = 60,
                 maximum: int = 8 * 1024 * 1024, *,
                 headers: Mapping[str, str] | None = None,
                 transport: Transport | None = None,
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
        self.session_id = ""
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
        if self.negotiated_protocol_version:
            headers["MCP-Protocol-Version"] = self.negotiated_protocol_version
        return headers

    def _read_sse_stream(
        self, response: httpx.Response, expected_id: Any, *, dispatch: bool = True
    ) -> dict:
        def _bounded_lines():
            total = 0
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            pending = ""
            raw_iter = (
                response.iter_bytes()
                if hasattr(response, "iter_bytes")
                else (line.encode("utf-8", "replace") + b"\n" for line in response.iter_lines())
            )
            for chunk in raw_iter:
                if not chunk:
                    continue
                total += len(chunk)
                if total > self.maximum:
                    raise MCPHttpError("MCP response exceeds size limit")
                pending += decoder.decode(chunk, False)
                while "\n" in pending:
                    line, pending = pending.split("\n", 1)
                    yield line.rstrip("\r")
            pending += decoder.decode(b"", True)
            if pending:
                yield pending.rstrip("\r")

        last_message: dict | None = None
        matches: list[dict] = []
        for _event_type, data in iter_sse_events(_bounded_lines()):
            stripped = data.strip()
            if not stripped or stripped == "[DONE]":
                continue
            try:
                message = loads(data)
            except ValueError as exc:
                raise MCPHttpError("MCP SSE response contained invalid JSON") from exc
            if dispatch:
                self._dispatch_protocol_message(message)
            if expected_id is not None:
                if (isinstance(message, dict) and "method" not in message
                        and _id_matches(message, expected_id)):
                    matches.append(message)
            elif isinstance(message, dict):
                last_message = message
        if expected_id is not None:
            return _select_message(matches, expected_id)
        if last_message is None:
            return {}
        return last_message

    def _raise_http_error(self, status: int, detail: str) -> None:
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

    def _read_error_detail(self, response: httpx.Response) -> str:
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
        return b"".join(chunks).decode("utf-8", "replace")

    def _post(
        self,
        payload: dict,
        *,
        expected_id: Any = None,
        dispatch: bool = True,
    ) -> dict:
        with self._lock:
            if self.session_invalid:
                raise MCPSessionError(
                    "MCP session is invalid; refusing to replay the call"
                )
            headers = self._request_headers()

        if self._transport is not None:
            try:
                status, response_headers, body = self._transport(
                    self.url, payload, headers, self.timeout, self.maximum
                )
            except (MCPHttpError, MCPSessionError):
                raise
            except (httpx.TransportError, TimeoutError, OSError) as exc:
                with self._lock:
                    self.session_invalid = True
                raise MCPSessionError(f"MCP session invalidated: {exc}") from exc
            session = _header(response_headers, "Mcp-Session-Id")
            if session:
                with self._lock:
                    self.session_id = session
            if len(body.encode("utf-8")) > self.maximum:
                raise MCPHttpError("MCP response exceeds size limit")
            if status >= 400:
                self._raise_http_error(status, body)
            if not dispatch:
                return _decode_body(body, expected_id=expected_id)
            if not body.strip():
                return {}
            messages = _decode_messages(body)
            self._dispatch_protocol_messages(messages)
            return _select_message(messages, expected_id)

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
                    self._raise_http_error(status, self._read_error_detail(response))
                content_type = (response.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in content_type and hasattr(response, "iter_lines"):
                    return self._read_sse_stream(
                        response, expected_id=expected_id, dispatch=dispatch
                    )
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
        decoded = raw.decode("utf-8", "replace")
        if not dispatch:
            return _decode_body(decoded, expected_id=expected_id)
        if not decoded.strip():
            return {}
        messages = _decode_messages(decoded)
        self._dispatch_protocol_messages(messages)
        return _select_message(messages, expected_id)

    def request(self, method: str, params: dict | None = None) -> dict:
        with self._lock:
            if self.session_invalid and method != "initialize":
                raise MCPSessionError(
                    "MCP session is invalid; refusing to replay the call"
                )
            self._next_id += 1
            request_id = self._next_id
        message = self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
            expected_id=request_id,
        )
        if not _id_matches(message, request_id):
            raise MCPHttpError(
                f"MCP response had no matching message for matching request id {request_id!r}"
            )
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
            raise MCPHttpError(str(exc)) from exc

    def _list_tools_raw(self) -> list[dict]:
        with self._lock:
            if self.session_invalid:
                self._initialize_raw()
        try:
            result = self.request("tools/list")
        except MCPSessionError:
            with self._lock:
                if not self.session_invalid:
                    raise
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
