"""Shared model-facing tool filtering for child sessions."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def child_tool_specs(specs: Mapping[str, Any]) -> dict[str, Any]:
    """Remove every subagent-management tool from a child tool surface."""
    return {
        name: spec for name, spec in specs.items()
        if name != "subagent" and not name.startswith("subagent_")
    }
