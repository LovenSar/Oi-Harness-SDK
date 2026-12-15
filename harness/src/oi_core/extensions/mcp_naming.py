"""Qualified MCP names: ``mcp__{server}__{tool}``.

Server names use a single underscore or a hyphen. The double underscore is
the separator. ``parse_qualified`` splits on the first ``__`` after the
``mcp__`` prefix. A server name that itself contains ``__`` is ambiguous and
returns None so the caller can stay on the raw-name path.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_tool_name(name: str) -> str:
    """Drop control characters and characters outside the tool-name set."""
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = _CONTROL_RE.sub("", text)
    kept = [char for char in text if char.isalnum() or char in "._-"]
    return "".join(kept).strip("._-")


def qualify_tool(server: str, tool: str) -> str:
    return f"mcp__{server}__{tool}"


def parse_qualified(name: str) -> tuple[str, str] | None:
    text = str(name or "")
    prefix = "mcp__"
    if not text.startswith(prefix):
        return None
    server, separator, tool = text[len(prefix):].partition("__")
    if not separator or not server or not tool:
        return None
    if not sanitize_tool_name(server) or not sanitize_tool_name(tool):
        return None
    return server, tool


def _state_name(state: Any) -> str:
    if state is None:
        return "CONNECTED"
    return str(getattr(state, "value", state) or "").upper()


class QualifiedToolIndex:
    """Maps qualified names to ``(server, tool)`` for Connected servers only."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[str, str]] = {}

    def replace_server(self, server: str, state: Any, tool_names: Iterable[str]) -> None:
        label = str(server or "")
        self.routes = {
            key: value for key, value in self.routes.items() if value[0] != label}
        if not label or _state_name(state) != "CONNECTED":
            return
        for tool_name in tool_names:
            clean = sanitize_tool_name(str(tool_name or ""))
            if not clean:
                continue
            self.routes[qualify_tool(label, clean)] = (label, clean)


def routes_for_server(server: str, state: Any,
                      tool_names: Iterable[str]) -> dict[str, tuple[str, str]]:
    index = QualifiedToolIndex()
    index.replace_server(server, state, tool_names)
    return dict(index.routes)


def project_tool_list(tools: Iterable[Any], *, server: str = "",
                      state: Any = None) -> list[dict]:
    """Return listed tools, qualified when ``server`` is set and Connected."""
    if _state_name(state) != "CONNECTED":
        return []
    visible: list[dict] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        clean = sanitize_tool_name(str(tool.get("name") or ""))
        if not clean:
            continue
        item = dict(tool)
        item["name"] = qualify_tool(server, clean) if server else clean
        visible.append(item)
    return visible


def dispatch_tool(name: str, arguments: Any, client: Any = None, *,
                  servers: Mapping[str, Any] | None = None) -> Any:
    """Route one call. Unknown servers and tools return a bounded error string."""
    table: dict[str, Any] = {}
    if servers:
        table.update({str(key): value for key, value in servers.items() if value is not None})
    if client is not None:
        label = str(getattr(client, "server_name", "") or "")
        table.setdefault(label, client)
    parsed = parse_qualified(name)
    if parsed is None:
        concrete = [item for item in table.values()]
        if len(concrete) == 1:
            return concrete[0].call_tool(name, arguments)
        return "Error: unknown MCP tool " + str(name)[:200]
    server, tool = parsed
    target = table.get(server)
    if target is None:
        return "Error: unknown MCP server " + server[:200]
    state = getattr(target, "connection_state", None)
    if state is not None and _state_name(state) != "CONNECTED":
        return "Error: MCP server " + server[:80] + " is not connected"
    clean = sanitize_tool_name(tool)
    known = getattr(target, "qualified_tools", None)
    if isinstance(known, Mapping) and qualify_tool(server, clean) not in known:
        return "Error: unknown MCP tool " + str(name)[:200]
    return target.call_tool(clean, arguments)
