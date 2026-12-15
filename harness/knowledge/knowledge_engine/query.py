"""查询对象、提示词友好的知识包与读取/覆盖度辅助。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Mapping

from .model import Node
from .taxonomy import normalize_ids

_HEADER_IDS = ("attack", "cwe", "cve", "osv")


def _one_line(value: Any) -> str:
    """压缩为单行。"""
    return " ".join(str(value or "").split())


def _confidence(value: Any) -> float:
    """展示用浮点转换。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.5


@dataclass(frozen=True)
class KnowledgeQuery:
    """一次知识检索的条件。所有列表字段为空表示不过滤。"""

    text: str = ""
    types: tuple[str, ...] = ()
    domains: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    attack_ids: tuple[str, ...] = ()
    cwe_ids: tuple[str, ...] = ()
    cve_ids: tuple[str, ...] = ()
    osv_ids: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    limit: int = 10


@dataclass(frozen=True)
class KnowledgePacket:
    """给模型看的紧凑知识条目。"""

    id: str
    type: str
    title: str
    summary: str
    tags: tuple[str, ...] = ()
    taxonomy: Mapping[str, Any] = field(default_factory=dict)
    status: str = "raw"
    confidence: float = 0.5
    evidence_count: int = 0
    source: Mapping[str, Any] = field(default_factory=dict)

    def _descriptors(self) -> list[str]:
        """从 taxonomy 提取 ATT&CK/CWE/CVE/OSV 标签。"""
        ids = normalize_ids({"taxonomy": dict(self.taxonomy)})
        grouped: dict[str, list[str]] = {name: [] for name in _HEADER_IDS}
        for item in ids:
            family, _, value = item.partition(":")
            if family in grouped:
                grouped[family].append(value)

        result: list[str] = []
        if grouped["attack"]:
            result.append("ATT&CK " + " ".join(grouped["attack"][:4]))
        for family in ("cwe", "cve", "osv"):
            if grouped[family]:
                result.append(" ".join(grouped[family][:4]))
        return result

    def render(self, max_chars: int = 400) -> str:
        """渲染成单行紧凑文本，长度不超过 max_chars。"""
        try:
            budget = int(max_chars)
        except (TypeError, ValueError):
            budget = 400
        if budget <= 0:
            return ""

        head = (
            f"- [{_one_line(self.id)}] ({_one_line(self.type)}, "
            f"{_one_line(self.status)}) {_one_line(self.title)}"
        ).rstrip()
        parts = [head]
        parts.extend(self._descriptors())
        parts.append(f"evidence {int(self.evidence_count)}")
        line = " | ".join(part for part in parts if part)
        line = _one_line(line)
        if len(line) > budget:
            line = line[: max(0, budget - 1)].rstrip() + "…"
        return line


def to_packet(node: Any) -> KnowledgePacket:
    """Node（或节点字典）转 KnowledgePacket。"""
    if isinstance(node, Mapping):
        node = Node.from_dict(node)
    taxonomy = getattr(node, "taxonomy", {}) or {}
    source = getattr(node, "source", {}) or {}
    refs = getattr(node, "evidence_refs", ()) or ()
    return KnowledgePacket(
        id=str(getattr(node, "id", "")),
        type=str(getattr(node, "type", "")),
        title=str(getattr(node, "title", "")),
        summary=str(getattr(node, "summary", "")),
        tags=tuple(getattr(node, "tags", ()) or ()),
        taxonomy=dict(taxonomy) if isinstance(taxonomy, Mapping) else {},
        status=str(getattr(node, "status", "raw")),
        confidence=_confidence(getattr(node, "confidence", 0.5)),
        evidence_count=len(refs),
        source=dict(source) if isinstance(source, Mapping) else {},
    )


def search(store: Any, query: KnowledgeQuery) -> list[KnowledgePacket]:
    """执行检索并转成 KnowledgePacket。"""
    if store is None:
        return []
    return [to_packet(node) for node in store.search(query)]


def read(store: Any, node_id: str, max_chars: int = 8000) -> str:
    """读取节点全文；节点不存在返回空字符串。"""
    if store is None:
        return ""
    try:
        node = store.get(node_id)
    except Exception:
        return ""
    if node is None:
        return ""

    lines = [
        f"# [{node.id}] {node.title}",
        f"type={node.type} domain={node.domain} status={node.status} "
        f"confidence={_confidence(node.confidence):.2f}",
    ]
    if node.tags:
        lines.append("tags: " + ", ".join(node.tags))
    ids = normalize_ids(node)
    if ids:
        lines.append("ids: " + " ".join(ids))
    if node.summary:
        lines.extend(["", node.summary])
    if node.body:
        lines.extend(["", node.body])
    if node.taxonomy:
        lines.extend(
            ["", "taxonomy: " + json.dumps(dict(node.taxonomy), ensure_ascii=False, sort_keys=True)]
        )
    if node.source:
        lines.extend(
            ["", "source: " + json.dumps(dict(node.source), ensure_ascii=False, sort_keys=True)]
        )

    try:
        edges = store.edges_from(node.id)
    except Exception:
        edges = []
    if edges:
        lines.extend(["", "edges:"])
        for edge in edges[:20]:
            lines.append(
                f"- {edge.relation} -> {edge.dst} "
                f"({edge.status}, {_confidence(edge.confidence):.2f})"
            )
        if len(edges) > 20:
            lines.append(f"- ... 其余 {len(edges) - 20} 条")

    text = "\n".join(lines)
    if max_chars is not None:
        try:
            limit = int(max_chars)
        except (TypeError, ValueError):
            limit = 8000
        if limit <= 0:
            return ""
        if len(text) > limit:
            text = text[:limit]
    return text


def coverage(store: Any, axis: str = "attack") -> dict[str, int]:
    """统计指定维度的覆盖度。axis 支持 attack/cwe/type/domain/status。"""
    if store is None:
        return {}
    name = str(axis or "").strip().lower()
    if name in ("type", "domain", "status"):
        stats = store.stats()
        value = stats.get(f"by_{name}", {})
        return dict(value) if isinstance(value, Mapping) else {}
    if name not in ("attack", "cwe"):
        return {}

    counts: dict[str, int] = {}
    for node in store.iter_nodes():
        # 分类节点本身不算覆盖；覆盖度衡量的是自有内容映射到了哪些编号。
        if node.domain == "academic":
            continue
        for item in normalize_ids(node):
            family, _, value = item.partition(":")
            if family == name:
                counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


__all__ = [
    "KnowledgeQuery",
    "KnowledgePacket",
    "to_packet",
    "search",
    "read",
    "coverage",
]
