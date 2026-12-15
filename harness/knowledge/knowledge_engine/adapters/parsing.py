"""文本适配器：不依赖知识引擎模型的纯解析工具。"""

from __future__ import annotations

import re

_FRONTMATTER_FENCE = "---"
_CWE_RE = re.compile(r"\bCWE-\d+\b", re.IGNORECASE)
_ATTACK_RE = re.compile(r"\bT\d{4}(?:\.\d{3})?\b")

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(value: str) -> str:
    """把任意名称转成小写、连字符分隔的 slug。"""
    slug = _SLUG_RE.sub("-", value.strip().lower()).strip("-")
    return slug or "item"


def split_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """拆分简单的 YAML frontmatter。

    只支持 ``key: value`` 形式的标量字段，不引入 PyYAML。没有 frontmatter 时
    返回 ``({}, text)``。
    """
    if not text:
        return {}, text

    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != _FRONTMATTER_FENCE:
        return {}, text

    meta: dict[str, str] = {}
    for index in range(1, len(lines)):
        line = lines[index]
        if line.strip() == _FRONTMATTER_FENCE:
            body = "".join(lines[index + 1 :]).lstrip("\r\n")
            return meta, body
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        key, raw_value = stripped.split(":", 1)
        key = key.strip()
        if not key:
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        meta[key] = value

    # 没有闭合围栏：整段文本都按正文处理。
    return {}, text


def extract_taxonomy_refs(text: str) -> list[str]:
    """按首次出现顺序提取 CWE 与 ATT&CK 编号，去重。"""
    if not text:
        return []
    hits: list[tuple[int, str]] = []
    for match in _CWE_RE.finditer(text):
        hits.append((match.start(), match.group(0).upper()))
    for match in _ATTACK_RE.finditer(text):
        hits.append((match.start(), match.group(0).upper()))
    hits.sort(key=lambda item: item[0])

    seen: set[str] = set()
    refs: list[str] = []
    for _, value in hits:
        if value in seen:
            continue
        seen.add(value)
        refs.append(value)
    return refs


def first_heading(body: str) -> str:
    """取正文第一个 Markdown 标题文本，没有则返回空串。"""
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
        if stripped:
            return ""
    return ""
