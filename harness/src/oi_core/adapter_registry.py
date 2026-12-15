"""Entry-point discovery for domain adapter packages.

A domain package distributes its adapter factory, class, or instance under the
``oi_core.adapters`` entry-point group::

    # pyproject.toml of the domain package
    [project.entry-points."oi_core.adapters"]
    my_domain = "my_domain.adapter:make_adapter"

The kernel does not import the domain package directly. :func:`discover_adapters`
loads every registration, :func:`load_adapter` resolves one by name, and
:func:`validate_discovered` runs
:func:`~oi_core.adapter_contract.validate_adapter` on each loaded object.
"""
from __future__ import annotations

from importlib import metadata
from typing import Any

from .adapter_contract import validate_adapter

ADAPTER_ENTRY_POINT_GROUP = "oi_core.adapters"


class AdapterDiscoveryError(RuntimeError):
    """Raised when a registration is missing or registered more than once."""


class AdapterLoadError(AdapterDiscoveryError):
    """Recorded for one entry point whose ``load()`` raised.

    Batch discovery stores this object in place of the adapter instead of
    aborting, so one broken plugin does not hide the healthy ones.
    """

    def __init__(self, name: str, cause: BaseException) -> None:
        super().__init__(
            f"failed to load adapter entry point {name!r}: "
            f"{type(cause).__name__}: {cause}"
        )
        self.name = name
        self.cause = cause


def _entries() -> tuple[Any, ...]:
    return tuple(metadata.entry_points(group=ADAPTER_ENTRY_POINT_GROUP))


def discover_adapters() -> dict[str, Any]:
    """Load every adapter registered under :data:`ADAPTER_ENTRY_POINT_GROUP`.

    Returns a mapping from entry-point name to the loaded object. A name
    registered more than once raises :class:`AdapterDiscoveryError` before any
    entry point is loaded. A name whose ``load()`` raises maps to an
    :class:`AdapterLoadError`, and the remaining entries are still loaded.
    """
    entries = _entries()
    names = [entry.name for entry in entries]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        listed = ", ".join(repr(name) for name in duplicates)
        raise AdapterDiscoveryError(f"duplicate adapter entry point(s): {listed}")

    discovered: dict[str, Any] = {}
    for entry in entries:
        try:
            discovered[entry.name] = entry.load()
        except Exception as exc:
            discovered[entry.name] = AdapterLoadError(entry.name, exc)
    return discovered


def load_adapter(name: str) -> Any:
    """Load the single adapter registered under ``name``.

    Raises:
        AdapterDiscoveryError: no entry point has this name, or several do.
        AdapterLoadError: the matching entry point's ``load()`` raised.
    """
    matches = [entry for entry in _entries() if entry.name == name]
    if not matches:
        raise AdapterDiscoveryError(f"no adapter entry point named {name!r}")
    if len(matches) > 1:
        raise AdapterDiscoveryError(f"duplicate adapter entry point: {name!r}")
    try:
        return matches[0].load()
    except Exception as exc:
        raise AdapterLoadError(name, exc) from exc


def validate_discovered() -> dict[str, list[str]]:
    """Validate every discovered adapter against the kernel contract.

    Returns a mapping from entry-point name to the violations reported by
    :func:`~oi_core.adapter_contract.validate_adapter`. An empty list means the
    adapter passes. Entries that failed to load are skipped here; their errors
    are reported by :func:`discover_adapters`.
    """
    problems: dict[str, list[str]] = {}
    for name, adapter in discover_adapters().items():
        if isinstance(adapter, AdapterLoadError):
            continue
        problems[name] = validate_adapter(adapter)
    return problems
