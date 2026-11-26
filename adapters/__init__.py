"""Domain adapters: everything that knows what a task means.

Each adapter package supplies the behaviours the kernel asks for — how to
score the domain's own values, what to keep alive across compaction, how to
read the domain's notes — and implements ``DomainAdapter`` to build a runtime
and interpret its result.
"""
from __future__ import annotations

__all__: list[str] = []
