"""OSS-Fuzz / OSV 归一化语料适配器。

读取 ``knowledge/corpora/oss-fuzz/normalized/*.jsonl.gz``，每行一条 JSON 记录。
``osv.jsonl.gz`` 与 ``oss-fuzz.jsonl.gz`` 中同一 ``id`` 的记录会合并：以字段更
完整的一条为主，``sources`` 取并集；同一文件内重复 ``id`` 只保留第一条并记入
``report.errors``。

语料缺失、读取失败都不影响知识库主流程：失败的文件写入错误列表后继续处理
其余文件，全部缺失时返回空列表。
"""

from __future__ import annotations

import gzip
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..model import Edge, Node, node_id
from ..security import contains_private_key, redact

ADAPTER_NAME = "oss-fuzz"
SOURCE_TAG = "source:oss-fuzz"
TITLE_MAX = 160
BODY_MAX = 12000
EDGE_CONFIDENCE = 0.6
_CWE_RE = re.compile(r"CWE-\d+", re.IGNORECASE)
_CVE_RE = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)


# ---------------------------------------------------------------------------
# 读取与合并
# ---------------------------------------------------------------------------


def _corpus_files(normalized: Path) -> list[Path]:
    """列出归一化语料文件；目录缺失时返回空列表。"""
    if not normalized.is_dir():
        return []
    return sorted(path for path in normalized.glob("*.jsonl.gz") if path.is_file())


def _load_file(path: Path, report: Any) -> list[dict[str, Any]]:
    """读取单个 gzip JSONL 文件；坏行与重复 id 记入报告，文件级失败也继续。"""
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as exc:
                    report.skipped += 1
                    report.errors.append(
                        f"{path.name}:{line_number}: JSON 解析失败: {exc}"
                    )
                    continue
                if not isinstance(payload, Mapping):
                    report.skipped += 1
                    report.errors.append(
                        f"{path.name}:{line_number}: 记录必须是 JSON 对象"
                    )
                    continue
                record_id = payload.get("id")
                if not isinstance(record_id, str) or not record_id.strip():
                    report.skipped += 1
                    report.errors.append(f"{path.name}:{line_number}: 缺少 id")
                    continue
                record_id = record_id.strip()
                if record_id in seen:
                    report.skipped += 1
                    report.errors.append(
                        f"{path.name}: 重复 id，保留第一条: {record_id}"
                    )
                    continue
                seen.add(record_id)
                item = dict(payload)
                item["id"] = record_id
                records.append(item)
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        report.errors.append(f"读取 OSS 语料失败 {path.name}: {exc}")
    return records


def _has_value(value: Any) -> bool:
    """判断字段是否算“有值”，用于挑选更完整的一条记录。"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping):
        return bool(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return bool(value)
    return True


def _completeness(record: Mapping[str, Any]) -> int:
    """非空字段数量越多，记录越完整。"""
    return sum(1 for value in record.values() if _has_value(value))


def _source_entries(value: Any) -> list[Any]:
    """把 sources 字段统一成列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _source_key(entry: Any) -> str:
    """sources 去重的稳定键。"""
    if isinstance(entry, Mapping):
        return json.dumps(
            dict(entry), ensure_ascii=False, sort_keys=True, default=str
        )
    return str(entry)


def _merge_sources(*values: Any) -> list[Any]:
    """按出现顺序合并 sources，保留首次出现的条目。"""
    merged: list[Any] = []
    seen: set[str] = set()
    for value in values:
        for entry in _source_entries(value):
            key = _source_key(entry)
            if key in seen:
                continue
            seen.add(key)
            merged.append(entry)
    return merged


def _merge_records(records: Iterable[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    """按 id 合并两条来源记录：主记录取字段更全的一条，sources 取并集。"""
    merged: dict[str, dict[str, Any]] = {}
    for _, record in records:
        record_id = record["id"]
        existing = merged.get(record_id)
        if existing is None:
            merged[record_id] = record
            continue
        if _completeness(record) > _completeness(existing):
            base, other = record, existing
        else:
            base, other = existing, record
        combined = dict(base)
        combined["sources"] = _merge_sources(base.get("sources"), other.get("sources"))
        merged[record_id] = combined
    return [merged[key] for key in sorted(merged)]


# ---------------------------------------------------------------------------
# 字段归一化与脱敏
# ---------------------------------------------------------------------------


def _strings(value: Any) -> list[str]:
    """把标量或列表字段统一成去重后的字符串列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = [item for item in value if isinstance(item, str)]
    else:
        return []
    result: list[str] = []
    for item in items:
        text = item.strip()
        if text and text not in result:
            result.append(text)
    return result


def _package_names(value: Any) -> list[str]:
    """提取包名，兼容 ``["name"]`` 与 ``[{"name": "..."}]``。"""
    if value is None:
        return []
    entries = list(value) if isinstance(value, (list, tuple)) else [value]
    names: list[str] = []
    for entry in entries:
        if isinstance(entry, Mapping):
            raw = entry.get("name") or entry.get("package") or ""
        else:
            raw = entry
        name = str(raw).strip()
        if name and name not in names:
            names.append(name)
    return names


def _matching_ids(value: Any, pattern: re.Pattern[str]) -> list[str]:
    """从字段中提取去重后的标准编号。"""
    found: list[str] = []
    for text in _strings(value):
        for match in pattern.finditer(text):
            identifier = match.group(0).upper()
            if identifier not in found:
                found.append(identifier)
    return found


def _severity_text(value: Any) -> str:
    """把字符串或 OSV 风格 severity 结构转成简短文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        for key in ("score", "type", "severity"):
            text = str(value.get(key) or "").strip()
            if text:
                return text
        return ""
    if isinstance(value, (list, tuple)):
        parts = [_severity_text(item) for item in value]
        return ", ".join(part for part in parts if part)
    return ""


def _scan_text(record: Mapping[str, Any]) -> str:
    """收集记录中的全部文本字段，用于私钥检测。"""
    parts: list[str] = []
    for key in ("summary", "details", "title"):
        value = record.get(key)
        if isinstance(value, str):
            parts.append(value)
    for key in ("aliases", "packages", "inferred_cwe", "severity"):
        value = record.get(key)
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value)
    return "\n".join(parts)


def _redact_value(value: str, report: Any) -> str:
    """脱敏单个文本字段并累计命中数。"""
    cleaned, findings = redact(value)
    report.redactions += len(findings)
    return cleaned


def _source_paths(record: Mapping[str, Any]) -> list[str]:
    """从 sources 条目提取 path。"""
    paths: list[str] = []
    for entry in _source_entries(record.get("sources")):
        if isinstance(entry, Mapping):
            raw = entry.get("path") or entry.get("url") or entry.get("id") or ""
        else:
            raw = entry
        path = str(raw).strip()
        if path and path not in paths:
            paths.append(path)
    return paths


def _node_from_record(record: Mapping[str, Any], report: Any) -> tuple[Node, list[Edge]] | None:
    """把一条记录转成 vulnerability 节点与 CWE 分类边；私钥记录返回 None。"""
    record_id = str(record["id"]).strip()
    if contains_private_key(_scan_text(record)):
        report.blocked += 1
        return None
    try:
        identifier = node_id("vulnerability", record_id)
    except ValueError as exc:
        report.errors.append(f"无效记录 id {record_id!r}: {exc}")
        return None

    summary = _redact_value(str(record.get("summary") or "").strip(), report)
    details = _redact_value(str(record.get("details") or ""), report)
    aliases = [_redact_value(item, report) for item in _strings(record.get("aliases"))]
    packages = [
        _redact_value(item, report) for item in _package_names(record.get("packages"))
    ]
    cwes = _matching_ids(record.get("inferred_cwe"), _CWE_RE)
    cves = _matching_ids(aliases, _CVE_RE)
    severity = _redact_value(_severity_text(record.get("severity")), report)

    summary_text = summary
    if severity:
        summary_text = f"{summary} | severity={severity}" if summary else f"severity={severity}"

    tags = tuple(
        dict.fromkeys([record_id, *aliases, *packages, *cwes, SOURCE_TAG])
    )
    node = Node(
        id=identifier,
        type="vulnerability",
        domain="oss",
        title=(summary or record_id)[:TITLE_MAX],
        summary=summary_text,
        body=details[:BODY_MAX],
        tags=tags,
        taxonomy={
            "osv": {"id": record_id, "aliases": aliases},
            "cve": cves,
            "cwe": cwes,
            "severity": severity,
        },
        status="verified",
        confidence=1.0,
        source={
            "adapter": ADAPTER_NAME,
            "paths": _source_paths(record),
            "published": str(record.get("published") or ""),
            "modified": str(record.get("modified") or ""),
        },
        evidence_refs=(),
    )
    edges = [
        Edge(
            src=identifier,
            dst=node_id("weakness", cwe),
            relation="classified_as",
            status="inferred",
            confidence=EDGE_CONFIDENCE,
        )
        for cwe in cwes
    ]
    return node, edges


def collect_oss_corpus(
    knowledge_root: Path, report
) -> tuple[list[Node], list[Edge]]:
    """收集 OSS-Fuzz / OSV 归一化语料。

    返回 ``(nodes, edges)``；语料不存在或读取失败时不抛异常。
    """
    normalized = Path(knowledge_root) / "corpora" / "oss-fuzz" / "normalized"
    collected: list[tuple[str, dict[str, Any]]] = []
    for path in _corpus_files(normalized):
        collected.extend((path.name, record) for record in _load_file(path, report))

    nodes: list[Node] = []
    edges: list[Edge] = []
    for record in _merge_records(collected):
        converted = _node_from_record(record, report)
        if converted is None:
            continue
        node, node_edges = converted
        nodes.append(node)
        edges.extend(node_edges)
    return nodes, edges


__all__ = ["collect_oss_corpus"]
