"""Compatibility import. The implementation moved to ``oi_core.skills``.

This module stays so existing imports keep working while the kernel
owns the code.  New code should import ``oi_core.skills`` directly.
"""
from __future__ import annotations

from oi_core.skills import (
    FALLBACK,
    SKILL_KEYWORDS,
    _ARG_LIMIT,
    _INDEX_RE,
    _ORDINAL_RE,
    _SKILL_FILE,
    _skill_files,
    _task_text,
    _unique_roots,
    format_skills,
    parse_frontmatter,
    select_skills,
    substitute_arguments,
)

__all__ = [
    "FALLBACK",
    "SKILL_KEYWORDS",
    "_ARG_LIMIT",
    "_INDEX_RE",
    "_ORDINAL_RE",
    "_SKILL_FILE",
    "_skill_files",
    "_task_text",
    "_unique_roots",
    "format_skills",
    "parse_frontmatter",
    "select_skills",
    "substitute_arguments",
]
