"""Compatibility import. The implementation moved to ``oi_core.request_status``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.request_status`` directly.
"""
from __future__ import annotations

from oi_core.request_status import (
    _outcome,
    from_gateway_job,
    from_research_run,
    from_session_input,
)

__all__ = [
    "_outcome",
    "from_gateway_job",
    "from_research_run",
    "from_session_input",
]
