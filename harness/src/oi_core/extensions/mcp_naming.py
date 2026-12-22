"""Qualified MCP names: ``mcp__{server}__{tool}``.

Naming grammar (validated, not merely sanitized):

- Server: non-empty; ASCII letters/digits and ``.`` ``_`` ``-`` only; no
  ``__`` substring (the qualified-name separator); no control characters;
  at most ``MAX_SERVER_NAME_LENGTH`` characters.
- Tool: after :func:`sanitize_tool_name` non-empty; at most
  ``MAX_TOOL_NAME_LENGTH`` characters.

:func:`parse_qualified` splits on the first ``__`` after the ``mcp__``
prefix. A remainder carrying an extra ``__`` separator is ambiguous (we
cannot tell where the server name ends) and returns None so the caller
stays on the raw-name path. Over-long names are rejected outright; they
are never truncated, because truncation can silently rename one server
into another.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping

MAX_SERVER_NAME_LENGTH = 64
MAX_TOOL_NAME_LENGTH = 64
MAX_QUALIFIED_NAME_LENGTH = 128

# Dispatch error strings are bounded so a hostile or oversized name cannot
# blow up downstream payloads. 300 characters leaves headroom for the
# fixed prefix plus a sliced name.
_MAX_DISPATCH_ERROR_LENGTH = 300

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SERVER_CHARS_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def sanitize_tool_name(name: str) -> str:
    """Drop control characters and characters outside the tool-name set.

    NFKC folds full-width characters to half-width equivalents; the kept
    set is letters/digits plus ``.`` ``_`` ``-``; leading and trailing
    ``.`` ``_`` ``-`` are stripped.
    """
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = _CONTROL_RE.sub("", text)
    kept = [char for char in text if char.isalnum() or char in "._-"]
    return "".join(kept).strip("._-")


def qualify_tool(server: str, tool: str) -> str:
    return f"mcp__{server}__{tool}"


def validate_server_name(name: str) -> str | None:
    """Return a reason string when `name` violates the server grammar; None otherwise."""
    text = unicodedata.normalize("NFKC", str(name or ""))
    if not text:
        return "server name is empty"
    if _CONTROL_RE.search(text):
        return "server name contains control characters"
    if "__" in text:
        return "server name must not contain '__'"
    if not _SERVER_CHARS_RE.match(text):
        return "server name contains invalid characters"
    if len(text) > MAX_SERVER_NAME_LENGTH:
        return "server name exceeds the maximum length"
    return None


def validate_tool_name(name: str) -> str | None:
    """Return a reason string when the tool name fails the grammar; None otherwise."""
    text = unicodedata.normalize("NFKC", str(name or ""))
    if _CONTROL_RE.search(text):
        return "tool name contains control characters"
    clean = sanitize_tool_name(text)
    if not clean:
        return "tool name is empty after sanitization"
    if len(clean) > MAX_TOOL_NAME_LENGTH:
        return "tool name exceeds the maximum length"
    return None


def parse_qualified(name: str) -> tuple[str, str] | None:
    text = str(name or "")
    prefix = "mcp__"
    if not text.startswith(prefix):
        return None
    remainder = text[len(prefix):]
    server, separator, tool = remainder.partition("__")
    if not separator or not server or not tool:
        return None
    if "__" in tool:
        # Extra separator: the split point is ambiguous between server
        # and tool, so refuse rather than guess.
        return None
    if not sanitize_tool_name(server) or not sanitize_tool_name(tool):
        return None
    return server, tool


def is_valid_qualified_name(name: str) -> bool:
    """True when `name` parses, both sides pass the grammar, and the
    canonical qualified name stays within the length cap."""
    parsed = parse_qualified(name)
    if parsed is None:
        return False
    server, tool = parsed
    if validate_server_name(server) is not None or validate_tool_name(tool) is not None:
        return False
    return len(qualify_tool(server, tool)) <= MAX_QUALIFIED_NAME_LENGTH


def normalize_qualified_name(name: str) -> str | None:
    """Canonicalize a qualified (or bare) name; None when invalid.

    NFKC fold, remove control characters and surrounding noise, re-check
    both grammars, then rebuild ``mcp__{server}__{tool}``. The canonical
    qualified name must stay within ``MAX_QUALIFIED_NAME_LENGTH``; over-long
    names are rejected rather than truncated.
    """
    text = unicodedata.normalize("NFKC", str(name or ""))
    if _CONTROL_RE.search(text):
        return None
    text = text.strip().strip("._-")
    if not text:
        return None
    prefix = "mcp__"
    if not text.startswith(prefix):
        clean = sanitize_tool_name(text)
        if validate_tool_name(clean) is not None:
            return None
        return clean
    parsed = parse_qualified(text)
    if parsed is None:
        return None
    server, tool = parsed
    if validate_server_name(server) is not None or validate_tool_name(tool) is not None:
        return None
    qualified = qualify_tool(sanitize_tool_name(server), sanitize_tool_name(tool))
    if len(qualified) > MAX_QUALIFIED_NAME_LENGTH:
        return None
    return qualified


def _state_name(state: Any) -> str:
    if state is None:
        return "CONNECTED"
    return str(getattr(state, "value", state) or "").upper()


class QualifiedToolIndex:
    """Maps qualified names to ``(server, tool)`` for Connected servers only.

    ``routes`` keeps the legacy ``{qualified: (server, tool)}`` shape for
    :func:`routes_for_server` and the adapter route table. When two raw
    tool names from the same server sanitize/NFKC to the same qualified
    name, the first write wins; the collision is recorded in
    ``collisions`` as ``(server, first_raw_name, conflicting_raw_name)``
    instead of being silently overwritten.
    """

    def __init__(self) -> None:
        self.routes: dict[str, tuple[str, str]] = {}
        self.collisions: list[tuple[str, str, str]] = []

    def replace_server(self, server: str, state: Any, tool_names: Iterable[str]) -> None:
        label = str(server or "")
        self.routes = {
            key: value for key, value in self.routes.items() if value[0] != label}
        if not label or _state_name(state) != "CONNECTED":
            return
        first_raw: dict[str, str] = {}
        for tool_name in tool_names:
            raw = str(tool_name or "")
            clean = sanitize_tool_name(raw)
            if not clean:
                continue
            qualified = qualify_tool(label, clean)
            if qualified in self.routes:
                existing = first_raw.get(qualified, clean)
                if existing != raw:
                    self.collisions.append((label, existing, raw))
                continue
            self.routes[qualified] = (label, clean)
            first_raw[qualified] = raw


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


def _bounded_error(message: str) -> str:
    return message[:_MAX_DISPATCH_ERROR_LENGTH]


def dispatch_tool(name: str, arguments: Any, client: Any = None, *,
                  servers: Mapping[str, Any] | None = None) -> Any:
    """Route one call. Unknown servers/tools return a bounded error string."""
    table: dict[str, Any] = {}
    if servers:
        table.update({str(key): value for key, value in servers.items() if value is not None})
    if client is not None:
        label = str(getattr(client, "server_name", "") or "")
        table.setdefault(label, client)
    raw_name = str(name or "")
    parsed = parse_qualified(name)
    if parsed is None:
        if raw_name.startswith("mcp__"):
            return _bounded_error("Error: invalid MCP tool name " + raw_name[:120])
        concrete = [item for item in table.values()]
        if len(concrete) == 1:
            return concrete[0].call_tool(name, arguments)
        return _bounded_error("Error: unknown MCP tool " + raw_name[:200])
    server, tool = parsed
    if validate_server_name(server) is not None or validate_tool_name(tool) is not None:
        return _bounded_error("Error: invalid MCP tool name " + raw_name[:120])
    if len(qualify_tool(server, tool)) > MAX_QUALIFIED_NAME_LENGTH:
        return _bounded_error("Error: MCP tool name exceeds the length limit")
    target = table.get(server)
    if target is None:
        return _bounded_error("Error: unknown MCP server " + server[:200])
    state = getattr(target, "connection_state", None)
    if state is not None and _state_name(state) != "CONNECTED":
        return _bounded_error("Error: MCP server " + server[:80] + " is not connected")
    clean = sanitize_tool_name(tool)
    known = getattr(target, "qualified_tools", None)
    if isinstance(known, Mapping) and qualify_tool(server, clean) not in known:
        return _bounded_error("Error: unknown MCP tool " + raw_name[:200])
    return target.call_tool(clean, arguments)
