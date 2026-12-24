"""Resolve a bounded, run-local selection. Workspace cards require an explicit command."""
from __future__ import annotations

import os
from pathlib import Path
import re

from oi_core.skills import SkillCard, select_skill_cards


class SkillSelectionError(ValueError):
    """A user-facing selection failure. Never fall back to running a different task."""


def resolve_skills(workspace: Path, text: str) -> tuple[SkillCard, ...]:
    configured = os.environ.get("OI_SKILL_ROOT", "").strip()
    parts = text.split(maxsplit=2)
    explicit = parts[:1] == ["/skill"]
    if not explicit and not configured:
        return ()
    names = ()
    if explicit:
        names = tuple(parts[1].split(",")) if len(parts) > 1 else ()
        if (not 1 <= len(names) <= 2 or len(names) != len(set(names))
                or not all(re.fullmatch(r"[\w-][\w.-]{0,99}", key) for key in names)):
            raise SkillSelectionError("用法 /skill 目录名 任务。最多两个目录名，用英文逗号分隔。")
    if configured:
        roots = [Path(configured).expanduser().resolve()]
    else:
        base = Path(workspace).resolve()
        roots = []
        for rel in ("skills", ".agents/skills", ".claude/skills"):
            try:
                root = (base / rel).resolve()
            except (OSError, RuntimeError):
                continue
            if root.is_relative_to(base) and root.is_dir():
                roots.append(root)
    task = {"challenge": {"description": text}}
    cards = select_skill_cards(task, workspace, roots=roots, names=names,
                               fallback=False, confined=True)
    if explicit and (len(cards) != len(names) or any(not c.body.strip() for c in cards)):
        raise SkillSelectionError("指定的 SKILL.md 缺失、为空或不可读取，请检查技能目录。")
    return tuple(cards)
