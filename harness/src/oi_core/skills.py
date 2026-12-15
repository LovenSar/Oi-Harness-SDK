"""Select small, task-relevant skill cards for the local v2 prompt.

Skills stay on disk as Markdown.  Only the matching card is injected, so the
system prompt does not grow with the whole skill library.

边界：本模块只召回 ``<skill_root>/*/SKILL.md`` 方法/流程卡（"怎么做"），
按任务文本关键词打分；知识库召回（``ctf_tools/knowledge``）负责漏洞知识卡
与历史案卷（"是什么、既往经验"），扫描 KB 根的卡片子目录或 SQLite FTS5 索引。
两条路径目录、文件类型与召回依据互不重叠。
"""
from __future__ import annotations

import re
from pathlib import Path

SKILL_KEYWORDS = {
    "injection": ("injection", "sqli", "sql", "xss", "ssti", "template",
                  "command", "rce", "deserial"),
    "business-logic": ("business", "logic", "checkout", "payment", "refund",
                       "coupon", "price", "order"),
    "deserialization": ("deserial", "pickle", "struts", "xstream", "phar",
                        "java serial"),
    "info-exposure": ("exposure", "debug", "source map", "stack", "secret",
                      "backup", "git", "source"),
    "origin-gate": ("origin", "cors", "proxy", "gateway", "host header"),
    "osint-persona": ("osint", "social", "weak password", "founder"),
    "webapp-entry": ("web", "http", "entry", "webapp", "browser"),
}
FALLBACK = "webapp-entry"
_SKILL_FILE = "SKILL.md"
_ARG_LIMIT = 2000
_INDEX_RE = re.compile(r"\$ARGUMENTS\[(\d+)\]")
_ORDINAL_RE = re.compile(r"\$(\d+)\b")


def _task_text(task: dict) -> str:
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    return " ".join(str(item).lower() for item in (
        challenge.get("name", ""),
        challenge.get("description", ""),
        challenge.get("category", ""),
        " ".join(str(tag) for tag in (challenge.get("tags") or [])),
    ))


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse a leading ``---`` block. Failure returns an empty mapping and the raw text."""
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, str(text or "")
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
    if end is None:
        return {}, str(text or "")
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        name = key.strip()
        if name:
            meta[name] = value.strip()
    body = "\n".join(lines[end + 1:])
    if text.endswith("\n"):
        body += "\n"
    return meta, body


def substitute_arguments(body: str, arguments: str | None, *,
                         argument_names: str = "",
                         skill_dir: Path | None = None) -> str:
    """Replace named, indexed, and whole-string placeholders. No shell expansion."""
    text = str(body or "")
    if skill_dir is not None:
        text = text.replace("${CLAUDE_SKILL_DIR}", str(Path(skill_dir).resolve()))
    if arguments is None:
        return text
    raw = str(arguments)[:_ARG_LIMIT]
    values = raw.split()
    names = str(argument_names or "").split()
    named = {
        name: values[index][:_ARG_LIMIT]
        for index, name in enumerate(names) if index < len(values)
    }
    had_placeholder = (
        "${CLAUDE_SKILL_DIR}" in str(body or "")
        or "$ARGUMENTS" in text
        or _INDEX_RE.search(text) is not None
        or _ORDINAL_RE.search(text) is not None
        or any(f"${name}" in text for name in named)
    )

    def indexed(match: re.Match[str]) -> str:
        slot = int(match.group(1))
        if 0 <= slot < len(values):
            return values[slot][:_ARG_LIMIT]
        return ""

    def ordinal(match: re.Match[str]) -> str:
        slot = int(match.group(1)) - 1
        if 0 <= slot < len(values):
            return values[slot][:_ARG_LIMIT]
        return ""

    text = _INDEX_RE.sub(indexed, text)
    text = _ORDINAL_RE.sub(ordinal, text)
    for name, value in named.items():
        text = text.replace(f"${name}", value)
    if "$ARGUMENTS" in text:
        text = text.replace("$ARGUMENTS", raw)
    elif arguments and not had_placeholder:
        suffix = raw.strip()
        if suffix:
            text = text.rstrip() + "\n" + suffix
    return text


def _unique_roots(root: Path, roots: list[Path] | None) -> list[Path]:
    ordered = [Path(item) for item in roots] if roots is not None else [Path(root)]
    unique: list[Path] = []
    seen: set[str] = set()
    for item in ordered:
        try:
            resolved = item.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        unique.append(resolved)
    return unique


def _skill_files(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*/" + _SKILL_FILE)):
            try:
                key = str(path.resolve())
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            found.append(path)
    return found


def select_skills(task: dict, root: Path, limit: int = 2, *,
                  roots: list[Path] | None = None,
                  arguments: str | None = None) -> list[tuple[str, str]]:
    text = _task_text(task)
    scored = []
    for path in _skill_files(_unique_roots(root, roots)):
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        meta, body = parse_frontmatter(raw)
        name = meta.get("name") or path.parent.name
        keywords = SKILL_KEYWORDS.get(path.parent.name, (path.parent.name.replace("-", " "),))
        if meta.get("name") and meta["name"] != path.parent.name:
            keywords = keywords + SKILL_KEYWORDS.get(meta["name"], ())
        score = sum(1 for keyword in keywords if keyword in text)
        for field in ("description", "when_to_use"):
            phrase = str(meta.get(field) or "").strip().lower()
            if phrase and phrase in text:
                score += 1
        if score:
            rendered = substitute_arguments(
                body if meta else raw,
                arguments,
                argument_names=meta.get("arguments", ""),
                skill_dir=path.parent,
            )
            scored.append((score, name, rendered[:3000]))
    if not scored:
        fallback_root = _unique_roots(root, roots)[:1]
        fallback = (fallback_root[0] / FALLBACK / _SKILL_FILE) if fallback_root else Path(root) / FALLBACK / _SKILL_FILE
        if fallback.is_file():
            try:
                raw = fallback.read_text(encoding="utf-8")
            except OSError:
                raw = ""
            meta, body = parse_frontmatter(raw)
            rendered = substitute_arguments(
                body if meta else raw, arguments,
                argument_names=meta.get("arguments", ""),
                skill_dir=fallback.parent,
            )
            scored.append((0, meta.get("name") or FALLBACK, rendered[:3000]))
    selected = []
    for _, name, card in sorted(scored, key=lambda item: (-item[0], item[1]))[:max(0, limit)]:
        selected.append((name, card))
    return selected


def format_skills(skills: list[tuple[str, str]], limit: int = 6000) -> str:
    parts = []
    for name, text in skills:
        parts.append(f"### {name}\n{text.strip()}")
    return "\n\n".join(parts)[:limit]
