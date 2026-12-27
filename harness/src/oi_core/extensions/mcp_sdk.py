"""In-process SDK MCP client.

Wraps caller-supplied handlers (a mapping or an object) for ``initialize``,
``tools/list`` and ``tools/call``.  There is no network and no subprocess, so
this transport is used for embedded calls and as a test double.  The handlers
are plain synchronous callables taking a params dict and returning a result
dict.

Errors raised by a handler go through :mod:`mcp_lifecycle` classification: a
custom exception exposing a ``status`` (or ``http_status`` / ``code``) of 401
or 403 is treated as ``auth``; other classification rules apply unchanged.
``tools/call`` is invoked once and is never replayed after a failure.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any, Callable

from .mcp_errors import MCPError
from .mcp_lifecycle import (
    ConnectionLifecycle,
    ConnectionUnavailable,
    MCPProtocolMethodsMixin,
)

_METHODS = ("initialize", "tools/list", "tools/call")


class MCPInProcessError(MCPError):
    """The in-process handler returned an unusable result."""


class MCPInProcessClient(MCPProtocolMethodsMixin):
    """Minimal in-process MCP client: initialize, list, call, close."""

    def __init__(self, handler: Any, *,
                 lifecycle: ConnectionLifecycle | None = None,
                 client_capabilities: dict | None = None,
                 client_info: dict | None = None,
                 protocol_version: str | None = None,
                 notification_handler=None,
                 request_handler=None):
        if handler is None:
            raise ValueError("MCP SDK handler is required")
        self._handler = handler
        for method in _METHODS:
            if not callable(self._resolve(method)):
                raise ValueError(f"MCP SDK handler must provide {method!r}")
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

    def _resolve(self, method: str) -> Callable[..., Any] | None:
        if isinstance(self._handler, Mapping):
            return self._handler.get(method)
        return getattr(self._handler, method, None)

    def _invoke(self, method: str, params: dict) -> dict:
        fn = self._resolve(method)
        assert fn is not None  # validated in __init__
        result = fn(params)
        return result if isinstance(result, dict) else {}

    def request(self, method: str, params: dict | None = None) -> dict:
        return self._invoke(method, params or {})

    def notify(self, method: str, params: dict | None = None) -> None:
        fn = self._resolve(method)
        if callable(fn):
            fn(params or {})

    def _initialize_raw(self) -> dict:
        with self._lock:
            self.session_invalid = False
        return self._record_initialize_result(
            self.request("initialize", self._initialize_params())
        )

    def initialize(self) -> dict:
        try:
            return self.lifecycle.run_idempotent(self._initialize_raw)
        except ConnectionUnavailable as exc:
            raise MCPInProcessError(str(exc)) from exc

    def _list_tools_raw(self) -> list[dict]:
        with self._lock:
            if self.session_invalid:
                self._initialize_raw()
        result = self._invoke("tools/list", {})
        tools = result.get("tools")
        return [tool for tool in tools
                if isinstance(tool, dict)] if isinstance(tools, list) else []

    def list_tools(self) -> list[dict]:
        try:
            return self.lifecycle.run_idempotent(self._list_tools_raw)
        except ConnectionUnavailable as exc:
            raise MCPInProcessError(str(exc)) from exc

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        try:
            return self.lifecycle.invoke_once(
                lambda: self._invoke(
                    "tools/call", {"name": name, "arguments": arguments or {}}))
        except ConnectionUnavailable as exc:
            raise MCPInProcessError(str(exc)) from exc

    # ------------------------------------------------------------------
    # Lifecycle plumbing
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self.session_invalid = True

    def disable(self) -> None:
        """Disable the client and refuse calls until ``enable``."""
        self.lifecycle.disable()
        self.close()

    def enable(self) -> dict:
        """Allow calls again and re-run ``initialize``."""
        self.lifecycle.enable()
        with self._lock:
            self.session_invalid = False
        return self.initialize()

    def __enter__(self) -> "MCPInProcessClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
