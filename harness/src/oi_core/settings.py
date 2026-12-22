"""Layered settings for the kernel.

Six layers contribute, lowest precedence first::

    plugin < user < project < local < flag < policy

A higher layer overrides a lower one with one of three merge rules:

* mappings merge recursively, key by key;
* sequences concatenate and de-duplicate in first-seen order, so an empty
  list in a higher layer can never revoke values declared below it;
* every other value (including ``None``) is a scalar and replaces the lower
  value outright.

``resolve_settings`` returns an immutable snapshot.  Alongside the merged
values it records where each leaf came from: for scalars that is the last
layer that wrote the value, for sequences the ordered set of layers that
contributed an item.  Callers that need to explain an effective setting can
therefore point at the layer that produced it without replaying the merge.

Only generic layering lives here; which files feed which layer is an
assembly concern (like every other file-system entry point of the kernel).
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any


class SettingsLayer(str, Enum):
    """The six configuration layers, declared from lowest to highest."""

    PLUGIN = "plugin"
    USER = "user"
    PROJECT = "project"
    LOCAL = "local"
    FLAG = "flag"
    POLICY = "policy"


SETTINGS_LAYER_ORDER: tuple[SettingsLayer, ...] = tuple(SettingsLayer)


class SettingsError(ValueError):
    """Raised when a layer is unknown or its payload is not a mapping."""


@dataclass(frozen=True)
class SettingsSnapshot:
    """Immutable result of resolving layers.

    ``values`` and ``provenance`` are deep-frozen: nested mappings are read
    only views and nested sequences are tuples.
    """

    values: Mapping[str, Any]
    provenance: Mapping[str, tuple[str, ...]]

    def get(self, key: str, default: Any = None) -> Any:
        return self.values.get(key, default)


def _dedupe(items: Iterable[Any]) -> list[Any]:
    """Keep first occurrences in order; equal values of different types stay distinct."""
    seen: list[Any] = []
    out: list[Any] = []
    for item in items:
        if not any(item == other and type(item) is type(other) for other in seen):
            seen.append(item)
            out.append(item)
    return out


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _coerce_layer(layer: Any) -> SettingsLayer:
    if isinstance(layer, SettingsLayer):
        return layer
    try:
        return SettingsLayer(str(layer).strip().lower())
    except ValueError as exc:
        raise SettingsError(f"unknown settings layer: {layer!r}") from exc


def _merge_mapping(
    base: Mapping[str, Any],
    override: Mapping[str, Any],
    *,
    path: str,
    provenance: dict[str, tuple[str, ...]],
    layer: str,
) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key, value in override.items():
        if not isinstance(key, str) or not key:
            raise SettingsError(f"settings keys must be non-empty strings: {key!r}")
        dotted = f"{path}.{key}" if path else key
        previous = merged.get(key)
        if isinstance(previous, Mapping) and isinstance(value, Mapping):
            merged[key] = _merge_mapping(
                previous, value, path=dotted, provenance=provenance, layer=layer)
        elif isinstance(value, Mapping):
            merged[key] = _merge_mapping(
                {}, value, path=dotted, provenance=provenance, layer=layer)
        elif isinstance(value, (list, tuple)):
            # Arrays are add-only across layers: concatenate, never subtract.
            prior_items = list(previous) if isinstance(previous, (list, tuple)) else []
            merged[key] = _dedupe([*prior_items, *value])
            layers = provenance.get(dotted, ())
            provenance[dotted] = tuple(dict.fromkeys((*layers, layer)))
        else:
            # Scalars (including None) replace the lower value outright.
            merged[key] = value
            provenance[dotted] = (layer,)
    return merged


def resolve_settings(
    sources: Mapping[Any, Mapping[str, Any]] | Iterable[tuple[Any, Mapping[str, Any]]],
) -> SettingsSnapshot:
    """Merge the given layers from lowest to highest precedence.

    ``sources`` maps a layer (``SettingsLayer`` or its string name) to a
    mapping.  Layers may be given in any order; the canonical order is
    applied here.  Passing a layer twice is rejected instead of guessing
    which payload wins.
    """
    items = list(sources.items() if isinstance(sources, Mapping) else sources)
    seen: set[SettingsLayer] = set()
    ordered: list[tuple[SettingsLayer, Mapping[str, Any]]] = []
    for raw_layer, payload in items:
        layer = _coerce_layer(raw_layer)
        if layer in seen:
            raise SettingsError(f"settings layer declared twice: {layer.value}")
        seen.add(layer)
        if not isinstance(payload, Mapping):
            raise SettingsError(f"settings layer {layer.value} must be a mapping")
        ordered.append((layer, payload))
    ordered.sort(key=lambda pair: SETTINGS_LAYER_ORDER.index(pair[0]))

    values: dict[str, Any] = {}
    provenance: dict[str, tuple[str, ...]] = {}
    for layer, payload in ordered:
        values = _merge_mapping(
            values, payload, path="", provenance=provenance, layer=layer.value)
    return SettingsSnapshot(
        values=_freeze(values),
        provenance=MappingProxyType({k: tuple(v) for k, v in provenance.items()}),
    )


def load_settings_file(path: str | Path) -> dict[str, Any]:
    """Read one JSON settings layer; a missing file is an error, not silence."""
    file_path = Path(path)
    try:
        raw = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SettingsError(f"cannot read settings file {file_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SettingsError(f"invalid JSON in settings file {file_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SettingsError(f"settings file {file_path} must contain an object")
    return {str(k): v for k, v in data.items()}


__all__ = [
    "SETTINGS_LAYER_ORDER",
    "SettingsError",
    "SettingsLayer",
    "SettingsSnapshot",
    "load_settings_file",
    "resolve_settings",
]