"""Compatibility import. The implementation moved to ``oi_core.directives``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.directives`` directly.
"""
from __future__ import annotations

from oi_core.directives import (
    DirectiveSource,
    LocalFileDirectiveSource,
    MailboxDirectiveSource,
    NullDirectiveSource,
    select_directive_source,
)

__all__ = [
    "DirectiveSource",
    "LocalFileDirectiveSource",
    "MailboxDirectiveSource",
    "NullDirectiveSource",
    "select_directive_source",
]
