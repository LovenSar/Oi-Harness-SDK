"""知识库节点、边的数据模型与校验。

只依赖标准库。所有 dataclass 都是 frozen 的，更新用 to_dict() 生成新字典再重建，
避免共享状态被下游模块意外修改。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping

# 节点类型。新增类型必须同时更新 knowledge/schemas/node.schema.json。
NODE_TYPES = {
    "case",
    "technique",
    "weakness",
    "vulnerability",
    "artifact",
    "recipe",
    "lesson",
    "template",
    "awd_scenario",
    "paper",
    "claim",
    "service",
    "detection",
    "mitigation",
    "patch",
}

# 知识域。
DOMAINS = {"engineering", "academic", "case", "oss", "awd"}

# 生命周期状态。
STATUSES = {"raw", "inferred", "verified", "refuted", "deprecated"}

# 边关系。
EDGE_RELATIONS = {
    "observed_in",
    "exploits",
    "classified_as",
    "implements",
    "requires",
    "derived_from",
    "detects",
    "mitigates",
    "covers",
    "cites",
    "supports",
    "contradicts",
    "variant_of",
    "used_in",
}

# 节点编号：K- 前缀，后接至少一个字母或数字，其余允许 . _ : -
NODE_ID_RE = re.compile(r"^K-[A-Za-z0-9][A-Za-z0-9._:-]*$")
_ID_ALLOWED = frozenset("._:-")
_ID_MAX_SLUG = 120


def _as_mapping(value: Any) -> dict[str, Any]:
    """把任意对象尽量转成普通 dict，非 Mapping 返回空字典。"""
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _as_tags(value: Any) -> tuple[str, ...]:
    """标签统一转成字符串元组；单个字符串按空白/逗号拆分。"""
    if isinstance(value, str):
        return tuple(part for part in re.split(r"[\s,]+", value) if part)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value if item is not None and str(item))
    return ()


def _as_refs(value: Any) -> tuple[Mapping[str, Any], ...]:
    """证据引用统一转成字典元组。"""
    if isinstance(value, Mapping):
        value = (value,)
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict(item) for item in value if isinstance(item, Mapping))


def _as_float(value: Any, default: float = 0.5) -> float:
    """宽松浮点转换，失败时使用默认值。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int = 1) -> int:
    """宽松整数转换，失败时使用默认值。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_number(value: Any) -> bool:
    """JSON 数值判断，排除 bool。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class Node:
    """一条知识节点。字段顺序与 JSON Schema 保持一致。"""

    id: str
    type: str
    domain: str
    title: str
    summary: str
    body: str = ""
    tags: tuple[str, ...] = ()
    taxonomy: Mapping[str, Any] = field(default_factory=dict)
    status: str = "raw"
    confidence: float = 0.5
    source: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[Mapping[str, Any], ...] = ()
    created_at: str = ""
    updated_at: str = ""
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """转成可直接 json.dumps 的字典。"""
        return {
            "id": self.id,
            "type": self.type,
            "domain": self.domain,
            "title": self.title,
            "summary": self.summary,
            "body": self.body,
            "tags": list(self.tags),
            "taxonomy": dict(self.taxonomy),
            "status": self.status,
            "confidence": self.confidence,
            "source": dict(self.source),
            "evidence_refs": [dict(item) for item in self.evidence_refs],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Node":
        """从字典构造；缺字段用默认值，非法值由 validate_node_dict 报告。"""
        data = data if isinstance(data, Mapping) else {}
        return cls(
            id=str(data.get("id") or ""),
            type=str(data.get("type") or ""),
            domain=str(data.get("domain") or ""),
            title=str(data.get("title") or ""),
            summary=str(data.get("summary") or ""),
            body=str(data.get("body") or ""),
            tags=_as_tags(data.get("tags")),
            taxonomy=_as_mapping(data.get("taxonomy")),
            status=str(data.get("status") or "raw"),
            confidence=_as_float(data.get("confidence")),
            source=_as_mapping(data.get("source")),
            evidence_refs=_as_refs(data.get("evidence_refs")),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            schema_version=_as_int(data.get("schema_version")),
        )


@dataclass(frozen=True)
class Edge:
    """一条有向知识边。"""

    src: str
    dst: str
    relation: str
    status: str = "raw"
    confidence: float = 0.5
    evidence_refs: tuple[Mapping[str, Any], ...] = ()
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        """转成可直接 json.dumps 的字典。"""
        return {
            "src": self.src,
            "dst": self.dst,
            "relation": self.relation,
            "status": self.status,
            "confidence": self.confidence,
            "evidence_refs": [dict(item) for item in self.evidence_refs],
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Edge":
        """从字典构造；缺字段用默认值，非法值由 validate_edge_dict 报告。"""
        data = data if isinstance(data, Mapping) else {}
        return cls(
            src=str(data.get("src") or ""),
            dst=str(data.get("dst") or ""),
            relation=str(data.get("relation") or ""),
            status=str(data.get("status") or "raw"),
            confidence=_as_float(data.get("confidence")),
            evidence_refs=_as_refs(data.get("evidence_refs")),
            schema_version=_as_int(data.get("schema_version")),
        )


def validate_node_dict(data: Mapping[str, Any]) -> list[str]:
    """校验节点字典，返回错误信息列表；空列表表示通过。"""
    if not isinstance(data, Mapping):
        return ["节点必须是 JSON 对象"]

    errors: list[str] = []
    required = ("id", "type", "domain", "title", "summary")
    for name in required:
        if name not in data:
            errors.append(f"缺少必填字段: {name}")

    if "id" in data:
        node_id_value = data["id"]
        if not isinstance(node_id_value, str):
            errors.append("id 必须是字符串")
        elif not node_id_value:
            errors.append("id 不能为空")
        elif not NODE_ID_RE.match(node_id_value):
            errors.append(f"id 格式非法: {node_id_value}")

    if "type" in data:
        node_type = data["type"]
        if not isinstance(node_type, str):
            errors.append("type 必须是字符串")
        elif node_type not in NODE_TYPES:
            errors.append(f"type 不在允许集合内: {node_type}")

    if "domain" in data:
        domain = data["domain"]
        if not isinstance(domain, str):
            errors.append("domain 必须是字符串")
        elif domain not in DOMAINS:
            errors.append(f"domain 不在允许集合内: {domain}")

    if "title" in data:
        title = data["title"]
        if not isinstance(title, str):
            errors.append("title 必须是字符串")
        elif not title.strip():
            errors.append("title 不能为空")

    if "summary" in data and not isinstance(data["summary"], str):
        errors.append("summary 必须是字符串")

    if "body" in data and not isinstance(data["body"], str):
        errors.append("body 必须是字符串")

    if "tags" in data:
        tags = data["tags"]
        if not isinstance(tags, (list, tuple)):
            errors.append("tags 必须是字符串数组")
        elif any(not isinstance(item, str) for item in tags):
            errors.append("tags 必须全部是字符串")

    if "taxonomy" in data and not isinstance(data["taxonomy"], Mapping):
        errors.append("taxonomy 必须是对象")

    if "status" in data:
        status = data["status"]
        if not isinstance(status, str):
            errors.append("status 必须是字符串")
        elif status not in STATUSES:
            errors.append(f"status 不在允许集合内: {status}")

    if "confidence" in data:
        confidence = data["confidence"]
        if not _is_number(confidence):
            errors.append("confidence 必须是数值")
        elif not 0.0 <= float(confidence) <= 1.0:
            errors.append("confidence 必须在 0..1 之间")

    if "source" in data and not isinstance(data["source"], Mapping):
        errors.append("source 必须是对象")

    if "evidence_refs" in data:
        refs = data["evidence_refs"]
        if not isinstance(refs, (list, tuple)):
            errors.append("evidence_refs 必须是数组")
        elif any(not isinstance(item, Mapping) for item in refs):
            errors.append("evidence_refs 的元素必须是对象")

    if "created_at" in data and not isinstance(data["created_at"], str):
        errors.append("created_at 必须是字符串")

    if "updated_at" in data and not isinstance(data["updated_at"], str):
        errors.append("updated_at 必须是字符串")

    if "schema_version" in data:
        version = data["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int):
            errors.append("schema_version 必须是整数")
        elif version < 1:
            errors.append("schema_version 必须大于等于 1")

    return errors


def validate_edge_dict(data: Mapping[str, Any]) -> list[str]:
    """校验边字典，返回错误信息列表；空列表表示通过。"""
    if not isinstance(data, Mapping):
        return ["边必须是 JSON 对象"]

    errors: list[str] = []
    for name in ("src", "dst", "relation"):
        if name not in data:
            errors.append(f"缺少必填字段: {name}")

    for name in ("src", "dst"):
        if name not in data:
            continue
        value = data[name]
        if not isinstance(value, str):
            errors.append(f"{name} 必须是字符串")
        elif not value.strip():
            errors.append(f"{name} 不能为空")

    if "relation" in data:
        relation = data["relation"]
        if not isinstance(relation, str):
            errors.append("relation 必须是字符串")
        elif relation not in EDGE_RELATIONS:
            errors.append(f"relation 不在允许集合内: {relation}")

    if "status" in data:
        status = data["status"]
        if not isinstance(status, str):
            errors.append("status 必须是字符串")
        elif status not in STATUSES:
            errors.append(f"status 不在允许集合内: {status}")

    if "confidence" in data:
        confidence = data["confidence"]
        if not _is_number(confidence):
            errors.append("confidence 必须是数值")
        elif not 0.0 <= float(confidence) <= 1.0:
            errors.append("confidence 必须在 0..1 之间")

    if "evidence_refs" in data:
        refs = data["evidence_refs"]
        if not isinstance(refs, (list, tuple)):
            errors.append("evidence_refs 必须是数组")
        elif any(not isinstance(item, Mapping) for item in refs):
            errors.append("evidence_refs 的元素必须是对象")

    if "schema_version" in data:
        version = data["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int):
            errors.append("schema_version 必须是整数")
        elif version < 1:
            errors.append("schema_version 必须大于等于 1")

    return errors


def _sanitize_identifier(text: str) -> str:
    """保留 ASCII 字母数字和 . _ : -，其余字符替换为连字符。"""
    chars: list[str] = []
    for char in text:
        if char.isascii() and char.isalnum():
            chars.append(char)
        elif char in _ID_ALLOWED:
            chars.append(char)
        else:
            chars.append("-")
    return "".join(chars)


def node_id(kind: str, key: str) -> str:
    """生成稳定节点编号，形如 K-TECHNIQUE-T1190。

    kind 大写后清洗，key 清洗为 slug；空 key 或无可用字符时抛 ValueError。
    """
    if kind is None or key is None:
        raise ValueError("kind 和 key 不能为空")

    kind_text = str(kind).strip()
    if not kind_text:
        raise ValueError("kind 不能为空")

    key_text = str(key).strip()
    if not key_text:
        raise ValueError("key 不能为空")

    kind_part = _sanitize_identifier(kind_text.upper()).strip("-")
    slug = _sanitize_identifier(key_text).strip("-")[:_ID_MAX_SLUG].strip("-")
    if not kind_part:
        raise ValueError(f"kind 清洗后为空: {kind!r}")
    if not slug:
        raise ValueError(f"key 清洗后为空: {key!r}")

    return f"K-{kind_part}-{slug}"


__all__ = [
    "NODE_TYPES",
    "DOMAINS",
    "STATUSES",
    "EDGE_RELATIONS",
    "Node",
    "Edge",
    "validate_node_dict",
    "validate_edge_dict",
    "node_id",
]
