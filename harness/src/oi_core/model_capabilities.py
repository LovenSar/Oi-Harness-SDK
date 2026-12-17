"""Structured model capabilities for the provider-neutral kernel.

This contract answers "what can this model do" before a request is built:
context/output limits, tool and reasoning support, parallel tool calls,
streaming, and accepted input modalities. It is domain-independent and must
not know which adapter or platform runs on top.

Source priority is fixed: explicit configuration > model catalog (/v1/models)
> runtime probe > assumed default. A value that falls back to a default must
be traceable: it lands in ``assumed_fields`` and the optional ``on_assumed``
callback is invoked. The kernel must never silently guess a capability.

Note: this module deliberately does not import :mod:`oi_core.contracts`, and its
``ModelCapabilities`` must not be merged with ``DomainCapabilities`` in
``oi_core.capabilities``: the former describes the upstream model, the latter
describes what a domain contributes to context preparation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import sys
from typing import Any, Callable, Mapping, Sequence


class CapabilitySource(str, Enum):
    """Where a capability snapshot came from, most authoritative first."""

    DECLARED = "declared"
    CATALOG = "catalog"
    PROBED = "probed"
    ASSUMED = "assumed"


# Field names carried on the snapshot. Kept as a tuple so the resolver and the
# assumed-trace path share one authoritative list.
_CAPABILITY_FIELDS = (
    "context_window_tokens",
    "max_output_tokens",
    "supports_tools",
    "parallel_tool_calls",
    "supports_reasoning",
    "reasoning_levels",
    "supports_streaming",
    "input_modalities",
)

# Catalog keys probed for a context window, mirroring the OpenAI-compatible
# field names seen across real providers.
_CONTEXT_KEYS = (
    "limit.context", "context_window_tokens", "context_window", "context_length",
    "top_provider.context_length", "max_context_length",
    "max_model_len", "max_input_tokens", "input_token_limit", "context",
)
# Catalog keys probed for a max output completion token count.
_OUTPUT_KEYS = (
    "limit.max_output_tokens", "max_output_tokens", "max_completion_tokens",
    "limit.max_completion_tokens", "limit.output", "output_token_limit",
)


def positive_int(value: Any) -> int | None:
    """Return a positive int, or None when the value is missing/invalid.

    Booleans are rejected on purpose: ``True`` must not be read as ``1`` for a
    token limit. A non-int, zero, or negative value degrades to None so the
    resolver can fall through to a lower-priority source instead of guessing.
    """
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed > 0 else None


_positive_int = positive_int


def _strict_bool(value: Any) -> bool | None:
    """Return a strict bool, or None when the value is not a real boolean."""
    return value if isinstance(value, bool) else None


def _modalities(value: Any) -> frozenset[str] | None:
    """Normalize a modality list to a frozenset of non-empty strings."""
    if (isinstance(value, (str, bytes, Mapping))
            or not isinstance(value, (Sequence, set, frozenset))):
        return None
    items = {str(item).strip() for item in value if str(item).strip()}
    return frozenset(items) if items else None


def _levels(value: Any) -> tuple[str, ...] | None:
    """Normalize reasoning levels to an ordered tuple; order is meaningful."""
    if (isinstance(value, (str, bytes, Mapping))
            or not isinstance(value, (Sequence, set, frozenset))):
        return None
    items = tuple(str(item).strip() for item in value if str(item).strip())
    return items if items else None


def _dig(mapping: Mapping[str, Any], dotted_key: str) -> Any:
    """Read a dotted path like ``limit.context`` from a nested mapping."""
    value: Any = mapping
    for part in dotted_key.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


@dataclass(frozen=True)
class ModelCapabilities:
    """One immutable snapshot of what the upstream model supports.

    ``source`` names the most authoritative source that contributed any field.
    ``assumed_fields`` lists fields whose value came from an assumed default
    rather than evidence; these are the fields that must stay traceable.
    """

    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    supports_tools: bool = False
    parallel_tool_calls: bool = False
    supports_reasoning: bool = False
    # Ordered levels the upstream accepts (for example low/medium/high).
    # The kernel only carries the list; adapters decide what each level means.
    reasoning_levels: tuple[str, ...] = ()
    supports_streaming: bool = False
    input_modalities: frozenset[str] = field(default_factory=frozenset)
    source: CapabilitySource = CapabilitySource.ASSUMED
    assumed_fields: tuple[str, ...] = ()


def _window_size(value: Any) -> int | None:
    """Only whole, representable token counts can become runtime limits."""
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdecimal():
        value = positive_int(value)
    return value if type(value) is int and 0 < value <= sys.maxsize else None


def advertised_window(capabilities: ModelCapabilities | None) -> int | None:
    if not isinstance(capabilities, ModelCapabilities):
        return None
    if ("context_window_tokens" in capabilities.assumed_fields
            or "static_fallback" in capabilities.assumed_fields):
        return None
    return _window_size(capabilities.context_window_tokens)


def adapter_capabilities(model: Any, *, refresh: bool = False) -> ModelCapabilities | None:
    """Read a matching snapshot or let the adapter perform protocol-specific discovery."""
    try:
        current = getattr(model, "capabilities", None)
        if not refresh and isinstance(current, ModelCapabilities):
            return current
        discover = getattr(model, "discover", None)
        value = discover() if callable(discover) else current
    except Exception:
        return None
    return value if isinstance(value, ModelCapabilities) else None


def runtime_model_window(model: Any, explicit: int | None,
                         snapshot: ModelCapabilities | None) -> tuple[ModelCapabilities | None, int | None]:
    """Do not introduce context controls on legacy, non-estimating adapters."""
    if explicit is not None:
        return snapshot, explicit
    if (not callable(getattr(model, "complete_with_context", None))
            or not callable(getattr(model, "estimate_request_tokens", None))):
        return snapshot, None
    limit = getattr(model, "output_token_limit", None)
    if type(limit) is not int or limit < 1:
        return snapshot, None
    if snapshot is None:
        snapshot = adapter_capabilities(model)
    return snapshot, advertised_window(snapshot)


def _catalog_int(item: Mapping[str, Any], keys: Sequence[str]) -> int | None:
    for key in keys:
        parsed = _positive_int(_dig(item, key))
        if parsed is not None:
            return parsed
    return None


def _catalog_modalities(item: Mapping[str, Any]) -> frozenset[str] | None:
    """Accept both a flat list and the ``{"input": [...], "output": [...]}`` shape."""
    raw = item.get("modalities")
    if isinstance(raw, Mapping):
        raw = raw.get("input")
    if raw is None:
        raw = item.get("input_modalities")
    return _modalities(raw)


def _catalog_levels(item: Mapping[str, Any]) -> tuple[str, ...] | None:
    """Read reasoning levels from either a string list or ``{effort: ...}`` items."""
    for raw in (
        item.get("reasoning_levels"),
        _dig(item, "capabilities.reasoning.effort"),
        item.get("supported_reasoning_levels"),
    ):
        if (isinstance(raw, (Sequence, set, frozenset))
                and not isinstance(raw, (str, bytes, Mapping))):
            if any(isinstance(entry, Mapping) for entry in raw):
                efforts = tuple(str(entry.get("effort")).strip() for entry in raw
                                if isinstance(entry, Mapping)
                                and str(entry.get("effort") or "").strip())
                if efforts:
                    return efforts
            else:
                direct = _levels(raw)
                if direct:
                    return direct
    return None


def _catalog_bool(item: Mapping[str, Any], *keys: str) -> bool | None:
    for key in keys:
        value = _strict_bool(_dig(item, key))
        if value is not None:
            return value
    return None


def capabilities_from_catalog(item: Mapping[str, Any]) -> dict[str, Any]:
    """Extract known capability fields from one /v1/models catalog entry.

    Input: one item of a catalog ``data`` array. Output: a plain dict with only
    the fields that parsed cleanly; an item missing keys, with bad JSON shape,
    or holding invalid numbers yields an empty dict, which lets the resolver
    degrade to the next source instead of raising.
    """
    if not isinstance(item, Mapping):
        return {}
    extracted: dict[str, Any] = {}
    window = next((n for key in _CONTEXT_KEYS
                   if (n := _window_size(_dig(item, key))) is not None), None)
    if window is not None:
        extracted["context_window_tokens"] = window
    output = _catalog_int(item, _OUTPUT_KEYS)
    if output is not None:
        extracted["max_output_tokens"] = output
    modalities = _catalog_modalities(item)
    if modalities is not None:
        extracted["input_modalities"] = modalities
    tools = _catalog_bool(
        item, "tool_call", "supports_tools", "capabilities.tools.supported",
    )
    parameters = item.get("supported_parameters")
    if (tools is None and isinstance(parameters, Sequence)
            and not isinstance(parameters, (str, bytes))):
        tools = "tools" in {str(parameter) for parameter in parameters}
    if tools is not None:
        extracted["supports_tools"] = tools
    reasoning = _catalog_bool(
        item, "reasoning", "supports_reasoning",
        "capabilities.reasoning.supported",
    )
    if reasoning is not None:
        extracted["supports_reasoning"] = reasoning
    levels = _catalog_levels(item)
    if levels is not None:
        extracted["reasoning_levels"] = levels
    return extracted


def catalog_entry(payload: Any, model_id: str) -> Mapping[str, Any] | None:
    """Find the catalog entry for ``model_id`` from a decoded /v1/models body.

    Input: the already-decoded JSON body (a dict with ``data`` or a bare list).
    Output: the matching dict entry, or None when the body is malformed or the
    model is absent. Network and JSON decoding stay outside this pure helper.
    """
    items = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return None
    target = str(model_id or "")
    for item in items:
        if isinstance(item, Mapping) and str(item.get("id") or "") == target:
            return item
    return None


# Per-field extractor used by the resolver. Returns the validated value or
# None when the source did not provide a usable one.
_EXTRACTORS = {
    "context_window_tokens": _window_size,
    "max_output_tokens": lambda v: _positive_int(v),
    "supports_tools": lambda v: _strict_bool(v),
    "parallel_tool_calls": lambda v: _strict_bool(v),
    "supports_reasoning": lambda v: _strict_bool(v),
    "reasoning_levels": lambda v: _levels(v),
    "supports_streaming": lambda v: _strict_bool(v),
    "input_modalities": lambda v: _modalities(v),
}

# Typed defaults applied only when no evidence source supplied the field.
_FIELD_DEFAULTS: dict[str, Any] = {
    "context_window_tokens": None,
    "max_output_tokens": None,
    "supports_tools": False,
    "parallel_tool_calls": False,
    "supports_reasoning": False,
    "reasoning_levels": (),
    "supports_streaming": False,
    "input_modalities": frozenset(),
}


def resolve_model_capabilities(
    *,
    explicit: Mapping[str, Any] | None = None,
    catalog: Mapping[str, Any] | None = None,
    probe: Mapping[str, Any] | None = None,
    assumed: Mapping[str, Any] | None = None,
    on_assumed: Callable[[CapabilitySource, tuple[str, ...]], None] | None = None,
) -> ModelCapabilities:
    """Merge capability sources by fixed priority and tag assumed fallbacks.

    Inputs are plain mappings keyed by the capability field names; ``catalog``
    should be the output of :func:`capabilities_from_catalog`. Priority:
    declared > catalog > probed > assumed. The returned ``source`` is the most
    authoritative source that contributed at least one field.

    A field absent from every evidence source keeps its typed default and is
    recorded in ``assumed_fields``; when any such field exists, ``on_assumed``
    is called with the assumed source and those field names so the caller can
    emit an event or record the trace on the request context. Invalid values
    are discarded silently (degrade downward), never raised into the request.
    """
    sources: list[tuple[CapabilitySource, Mapping[str, Any] | None]] = [
        (CapabilitySource.DECLARED, explicit),
        (CapabilitySource.CATALOG, catalog),
        (CapabilitySource.PROBED, probe),
        (CapabilitySource.ASSUMED, assumed),
    ]
    merged: dict[str, Any] = {}
    present_sources: list[CapabilitySource] = []
    assumed_fields: list[str] = []

    for field_name in _CAPABILITY_FIELDS:
        extractor = _EXTRACTORS[field_name]
        value: Any = None
        source_used: CapabilitySource | None = None
        for source_name, mapping in sources:
            if mapping is None:
                continue
            candidate = extractor(mapping.get(field_name))
            if candidate is not None:
                value = candidate
                source_used = source_name
                break
        if source_used is None:
            value = _FIELD_DEFAULTS[field_name]
        if source_used in (None, CapabilitySource.ASSUMED):
            assumed_fields.append(field_name)
        elif source_used not in present_sources:
            present_sources.append(source_used)
        merged[field_name] = value

    if present_sources:
        # sources is ordered most-authoritative first; keep that rank.
        source = next(name for name, _ in sources if name in present_sources)
    else:
        source = CapabilitySource.ASSUMED

    snapshot = ModelCapabilities(
        **merged,
        source=source,
        assumed_fields=tuple(assumed_fields),
    )
    if assumed_fields and on_assumed is not None:
        on_assumed(source, tuple(assumed_fields))
    return snapshot


__all__ = [
    "CapabilitySource",
    "ModelCapabilities",
    "capabilities_from_catalog",
    "catalog_entry",
    "positive_int",
    "resolve_model_capabilities",
]
