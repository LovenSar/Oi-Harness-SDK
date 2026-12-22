"""压缩后的再注入预算与摘要结构检查。

职责：
- 对文件、技能、计划、笔记、世界状态五类再注入内容分别封顶，再按总预算兜底；
  截断处留下明确标记，禁止静默截断。
- 为压缩摘要提供结构清单检查（当前任务、已确认、已排除、下一步、关键证据），
  让 LLM 摘要与确定性兜底都有统一质量口径。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

CATEGORY_ORDER = ("files", "skills", "plan", "notes", "world")
TRUNCATION_MARKER = "\n- [... {category} truncated to fit budget]"
SUMMARY_SECTIONS = (
    "Current Task",
    "Confirmed",
    "Ruled Out",
    "Next Steps",
    "Key Evidence",
)


@dataclass(frozen=True)
class ReinjectionBudget:
    """Per-category and total character budgets for re-injected context."""

    caps: Mapping[str, int]
    total_chars: int = 8000

    def __post_init__(self) -> None:
        normalized = dict(self.caps)
        if not normalized:
            raise ValueError("caps must not be empty")
        for name, value in normalized.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("category names must be non-empty strings")
            if type(value) is not int or value < 1:
                raise ValueError(f"cap for {name} must be a positive integer")
        if type(self.total_chars) is not int or self.total_chars < 1:
            raise ValueError("total_chars must be a positive integer")
        object.__setattr__(self, "caps", normalized)

    @classmethod
    def default(cls) -> "ReinjectionBudget":
        return cls({"files": 1500, "skills": 1200, "plan": 800,
                    "notes": 3000, "world": 1500}, total_chars=8000)

    def cap_for(self, category: str) -> int:
        return int(self.caps.get(category, self.total_chars))


def _truncate(text: str, limit: int, category: str) -> str:
    if len(text) <= limit:
        return text
    marker = TRUNCATION_MARKER.format(category=category)
    if len(marker) >= limit:
        return text[:max(0, limit)]
    keep = limit - len(marker)
    return text[:keep] + marker


def apply_reinjection_budget(sections: Mapping[str, str],
                             budget: ReinjectionBudget | None = None) -> dict[str, str]:
    """Cap each category and then the combined total, preserving declared order."""
    active = budget or ReinjectionBudget.default()
    ordered_names = [name for name in CATEGORY_ORDER if name in sections]
    ordered_names += [name for name in sections if name not in CATEGORY_ORDER]
    capped: dict[str, str] = {}
    for name in ordered_names:
        raw = str(sections.get(name) or "")
        capped[name] = _truncate(raw, active.cap_for(name), name)
    remaining = active.total_chars
    total = sum(len(value) for value in capped.values())
    if total <= remaining:
        return capped
    for name in ordered_names:
        value = capped[name]
        if remaining <= 0:
            capped[name] = ""
            continue
        if len(value) <= remaining:
            remaining -= len(value)
            continue
        marker = TRUNCATION_MARKER.format(category="total")
        if remaining <= len(marker):
            capped[name] = value[:remaining]
            remaining = 0
        else:
            capped[name] = value[:remaining - len(marker)] + marker
            remaining = 0
    return capped


def render_reinjection_block(sections: Mapping[str, str],
                             budget: ReinjectionBudget | None = None) -> str:
    """Render named sections with headers after applying the shared budget."""
    capped = apply_reinjection_budget(sections, budget)
    parts = []
    for name in capped:
        value = capped[name]
        if value:
            parts.append(f"[{name.upper()}]\n{value}")
    return "\n\n".join(parts)


@dataclass(frozen=True)
class SummaryStructureReport:
    present: tuple[str, ...]
    missing: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.missing


def summary_structure_report(summary: str) -> SummaryStructureReport:
    """Check which required section headings appear in a compaction summary."""
    text = str(summary or "")
    present = tuple(section for section in SUMMARY_SECTIONS
                    if f"## {section}" in text or f"# {section}" in text
                    or f"{section}:" in text)
    missing = tuple(section for section in SUMMARY_SECTIONS if section not in present)
    return SummaryStructureReport(present, missing)


def normalize_summary_sections(summary: str, *, placeholder: str = "(none)") -> str:
    """Ensure every required section heading exists; existing text is preserved."""
    text = str(summary or "").strip()
    report = summary_structure_report(text)
    if report.complete:
        return text
    if not text:
        return "\n".join(f"## {section}\n{placeholder}" for section in SUMMARY_SECTIONS)
    missing = set(report.missing)
    lines = []
    if "Current Task" in missing:
        lines.extend(["## Current Task", text, ""])
        missing.remove("Current Task")
    else:
        lines.extend([text, ""])
    for section in SUMMARY_SECTIONS:
        if section in missing:
            lines.extend([f"## {section}", placeholder, ""])
    return "\n".join(lines).rstrip()


__all__ = [
    "CATEGORY_ORDER", "ReinjectionBudget", "SUMMARY_SECTIONS",
    "SummaryStructureReport", "TRUNCATION_MARKER",
    "apply_reinjection_budget", "normalize_summary_sections",
    "render_reinjection_block", "summary_structure_report",
]