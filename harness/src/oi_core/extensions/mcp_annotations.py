"""MCP tool annotations bridge: conservative safety profile and capability bits.

This module turns the optional ``annotations`` block carried by an MCP tool
listing into a :class:`ToolSafetyProfile`.  Annotations are hints only: the
caller's explicit policy always wins, and malformed input falls back to the
fail-closed defaults below.

MCP specification tool hints (schema ``annotations`` on ``Tool``):

* ``readOnlyHint``: the tool does not modify its environment.  Default ``False``.
* ``destructiveHint``: the tool may delete or alter the resource it operates
  on.  Default ``True``.
* ``idempotentHint``: repeating the tool has the same effect as a single
  call, so retries are safe.  Default ``False``.
* ``openWorldHint``: the tool interacts with systems outside the client
  (network, external services).  Default ``True``.

Fail-closed defaults used when a hint is missing, has the wrong type, or the
whole ``annotations`` block is not a mapping: ``read_only=False``,
``destructive=True``, ``open_world=True``.  A malformed hint must never be
treated as read-only.

The kernel here stays domain-neutral: no platform submission endpoint, no
CVE/flag shape, no platform-specific receipt semantics is baked in.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .mcp_naming import project_tool_list

# Known MCP annotation keys mapped to profile field names.
_HINTS: tuple[tuple[str, str], ...] = (
    ("readOnlyHint", "read_only"),
    ("destructiveHint", "destructive"),
    ("idempotentHint", "idempotent"),
    ("openWorldHint", "open_world"),
)
_HINT_KEYS = {key for key, _ in _HINTS}

# Conservative (fail-closed) defaults.
_DEFAULT_READ_ONLY = False
_DEFAULT_DESTRUCTIVE = True
_DEFAULT_IDEMPOTENT = False
_DEFAULT_OPEN_WORLD = True

# Capability bit names.  ``mcp.invoke`` is the base bit the kernel already
# registers for the ``mcp`` tool; everything else derives from the profile.
CAP_INVOKE = "mcp.invoke"
CAP_NETWORK = "network"
CAP_WRITE = "mcp.write"
CAP_DESTRUCTIVE = "mcp.destructive"
CAP_RETRYABLE = "mcp.retryable"

_APPROVAL_MODES = ("default", "strict", "trusted")


def _strict_bool(value: Any) -> bool | None:
    """Return the value only when it is an exact bool; otherwise None.

    Strings such as ``"true"``, numbers such as ``1``/``0``, and ``None`` are
    rejected: the schema says bool, and accepting loose truthiness would
    silently weaken a destructive or open-world classification.
    """
    if type(value) is bool:
        return value
    return None


@dataclass(frozen=True)
class ToolSafetyProfile:
    """Conservative safety profile derived from one MCP tool listing.

    Attributes:
        read_only: True only when ``readOnlyHint`` is an exact True.
        destructive: True when ``destructiveHint`` is True, or unknown/malformed.
        idempotent: True when ``idempotentHint`` is an exact True.
        open_world: True when ``openWorldHint`` is True, or unknown/malformed.
        always_load: Mirrors the ``_meta`` alwaysLoad flags (see
            :func:`parse_always_load`).
        hints_present: True when ``annotations`` existed and was a mapping.
        unknown_fields: Annotation keys the schema does not know about.  They
            are kept for audit but otherwise ignored; parsing never crashes on
            them.
        reasons: Why conservative defaults were applied (missing key, wrong
            type, non-mapping annotations) plus any detected contradictions.
        source: Optional free-form label (server name, listing origin).
    """

    read_only: bool = _DEFAULT_READ_ONLY
    destructive: bool = _DEFAULT_DESTRUCTIVE
    idempotent: bool = _DEFAULT_IDEMPOTENT
    open_world: bool = _DEFAULT_OPEN_WORLD
    always_load: bool = False
    hints_present: bool = False
    unknown_fields: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    source: str | None = None

    def contradictions(self) -> tuple[str, ...]:
        """Detect internally inconsistent hint combinations.

        Current rules:

        * ``read_only=True`` and ``destructive=True``: a read-only tool cannot
          destroy resources.  The conservative side wins: destructive stays
          True.
        """
        found: list[str] = []
        if self.read_only and self.destructive:
            found.append("readOnlyHint=True conflicts with destructiveHint=True")
        return tuple(found)

    def consistent(self) -> bool:
        """True when no contradiction was detected."""
        return not self.contradictions()


def parse_always_load(tool: Mapping[str, Any]) -> bool:
    """Read ``_meta`` always-load flags from the two accepted spellings.

    Accepts ``_meta: {"anthropic/alwaysLoad": true}`` and
    ``_meta: {"alwaysLoad": true}``.  Only an exact bool counts; a missing
    ``_meta``, a non-mapping ``_meta``, or a loose-truthy value all return
    ``False``.  When both spellings are present the ``anthropic/`` key wins.
    """
    meta = tool.get("_meta")
    if not isinstance(meta, Mapping):
        return False
    for key in ("anthropic/alwaysLoad", "alwaysLoad"):
        strict = _strict_bool(meta.get(key))
        if strict is not None:
            return strict
    return False


def parse_annotations(tool: Mapping[str, Any], *,
                      source: str | None = None) -> "ToolSafetyProfile":
    """Parse the ``annotations`` block of one MCP tool listing.

    The input mapping is never modified.  See the module docstring for the
    spec defaults and fail-closed fallback.
    """
    annotations = tool.get("annotations")

    if annotations is None:
        return _finalize(ToolSafetyProfile(
            hints_present=False,
            reasons=("annotations missing; fail-closed defaults applied",),
            source=source,
        ))

    if not isinstance(annotations, Mapping):
        return _finalize(ToolSafetyProfile(
            hints_present=False,
            reasons=("annotations is not a mapping; fail-closed defaults applied",),
            source=source,
        ))

    reasons: list[str] = []
    values: dict[str, bool] = {}
    unknown: list[str] = []

    for key, field_name in _HINTS:
        if key not in annotations:
            continue
        strict = _strict_bool(annotations[key])
        if strict is None:
            reasons.append(f"{key} is not a strict bool; conservative default kept")
            continue
        values[field_name] = strict

    for key in annotations:
        if key not in _HINT_KEYS:
            unknown.append(str(key))

    return _finalize(ToolSafetyProfile(
        read_only=values.get("read_only", _DEFAULT_READ_ONLY),
        destructive=values.get("destructive", _DEFAULT_DESTRUCTIVE),
        idempotent=values.get("idempotent", _DEFAULT_IDEMPOTENT),
        open_world=values.get("open_world", _DEFAULT_OPEN_WORLD),
        always_load=parse_always_load(tool),
        hints_present=True,
        unknown_fields=tuple(sorted(unknown)),
        reasons=tuple(reasons),
        source=source,
    ))


def _finalize(profile: "ToolSafetyProfile") -> "ToolSafetyProfile":
    """Attach contradiction reasons while keeping the conservative side.

    On a conflict the conservative value wins (for read-only vs destructive the
    destructive classification stands).  Reasons are appended; the profile
    fields themselves are not relaxed.
    """
    contradictions = profile.contradictions()
    if not contradictions:
        return profile
    return ToolSafetyProfile(
        read_only=profile.read_only,
        destructive=profile.destructive,
        idempotent=profile.idempotent,
        open_world=profile.open_world,
        always_load=profile.always_load,
        hints_present=profile.hints_present,
        unknown_fields=profile.unknown_fields,
        reasons=tuple([*profile.reasons, *contradictions]),
        source=profile.source,
    )


def capabilities_for(profile: "ToolSafetyProfile") -> tuple[str, ...]:
    """Derive capability bits from the profile, in a stable order.

    Bit assignment:

    * ``mcp.invoke``: always present; an MCP tool can always be invoked.
    * ``network``: present when ``open_world`` is True.
    * ``mcp.write``: present when the tool is not read-only (may mutate state).
    * ``mcp.destructive``: present when ``destructive`` is True.
    * ``mcp.retryable``: present when ``idempotent`` is True (safe to retry).

    A read-only tool never receives a write bit.  Derived bits only extend the
    base set; this function never removes ``mcp.invoke``.
    """
    bits: list[str] = [CAP_INVOKE]
    if profile.open_world:
        bits.append(CAP_NETWORK)
    if not profile.read_only:
        bits.append(CAP_WRITE)
    if profile.destructive:
        bits.append(CAP_DESTRUCTIVE)
    if profile.idempotent:
        bits.append(CAP_RETRYABLE)
    return tuple(bits)


def merge_capabilities(base: Iterable[Any], profile: "ToolSafetyProfile") -> tuple[str, ...]:
    """Merge base capabilities with derived bits, deduped and order-preserving.

    Base bits keep their position; derived bits append after.  ``mcp.invoke``
    is guaranteed present even if the caller omitted it.  Derived bits can only
    extend the base set: nothing here strips a base capability or escapes the
    permission pipeline.
    """
    merged: list[str] = []
    seen: set[str] = set()
    for bit in (*base, *capabilities_for(profile)):
        name = str(bit)
        if name not in seen:
            seen.add(name)
            merged.append(name)
    if CAP_INVOKE not in seen:
        merged.insert(0, CAP_INVOKE)
    return tuple(merged)


def approval_required(profile: "ToolSafetyProfile", *, mode: str = "default") -> bool:
    """Decide whether a call needs caller approval under the given mode.

    Mode semantics:

    * ``default``: approval required when the tool is destructive, mutable
      (not read-only), or open-world.  A pure read-only, closed-world tool
      does not require approval.
    * ``strict``: same triggers as ``default``, plus approval whenever the
      annotations block is missing or malformed (fail-closed).
    * ``trusted``: never requires approval; the caller explicitly trusts the
      tool.  The explicit policy in :func:`enforce_policy` still applies
      separately.

    Hints are advisory: this function does not relax an already-decided caller
    policy, and a ``readOnlyHint=True`` on a destructive tool still reports
    destructive.
    """
    if mode not in _APPROVAL_MODES:
        raise ValueError(f"unknown approval mode: {mode!r}")
    if mode == "trusted":
        return False
    if profile.destructive or not profile.read_only or profile.open_world:
        return True
    if mode == "strict" and not profile.hints_present:
        return True
    return False


def enforce_policy(profile: "ToolSafetyProfile", *, allow_destructive: bool,
                   allow_open_world: bool) -> tuple[bool, tuple[str, ...]]:
    """Apply an explicit caller policy on top of the profile.

    ``allow_destructive=False`` vetoes any destructive tool;
    ``allow_open_world=False`` vetoes any open-world tool.  These switches can
    override an optimistic hint: a tool marked ``readOnlyHint=True`` still
    has to pass the destructive/open-world switches.

    Returns ``(allowed, reasons)``.  ``reasons`` lists every veto that fired;
    it is empty when allowed.  The policy only permits or denies this call;
    it does not remove ``mcp.invoke`` or rewire the permission pipeline.
    """
    reasons: list[str] = []
    if profile.destructive and not allow_destructive:
        reasons.append("destructive tool denied by allow_destructive=False")
    if profile.open_world and not allow_open_world:
        reasons.append("open-world tool denied by allow_open_world=False")
    return (not reasons), tuple(reasons)


def annotate_tool_list(tools: Iterable[Any], *, server: str = "",
                       state: Any = None) -> list[dict]:
    """Attach a safety summary to copies of the listed tools.

    Each dict item is copied; the input list and its dicts are never modified.
    Non-dict items are skipped.  When ``server`` is set, names follow the same
    qualification rules as :mod:`mcp_naming` (Connected servers only);
    otherwise the existing name is kept as-is, and an already-qualified name
    is accepted.

    The summary is stored under the ``safety`` key: ``read_only``,
    ``destructive``, ``open_world``, ``approval_required``, ``capabilities``.
    """
    if server:
        base = project_tool_list(tools, server=server, state=state)
    else:
        base = [dict(tool) for tool in tools if isinstance(tool, dict)]

    annotated: list[dict] = []
    for item in base:
        profile = parse_annotations(item, source=server or None)
        copy = dict(item)
        copy["safety"] = {
            "read_only": profile.read_only,
            "destructive": profile.destructive,
            "open_world": profile.open_world,
            "approval_required": approval_required(profile),
            "capabilities": list(capabilities_for(profile)),
        }
        annotated.append(copy)
    return annotated
