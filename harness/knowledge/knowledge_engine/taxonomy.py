"""taxonomy 文件读取、编号归一化与轻量校验。

taxonomy 是可选数据：文件缺失、损坏都只返回空结构，不影响知识库主流程。
文件形态可能因数据源而不同（MITRE 原始格式、扁平 id 映射、STIX 列表），
加载时按「容器字段 -> 扁平 id 映射 -> 记录列表」的顺序尽力提取。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterator, Mapping

_ATTACK_RE = re.compile(r"(?<![A-Za-z0-9])T\d{4}(?:\.\d{3})?(?!\d)", re.IGNORECASE)
_CWE_RE = re.compile(r"(?<![A-Za-z0-9])CWE-\d+(?!\d)", re.IGNORECASE)
_CVE_RE = re.compile(r"(?<![A-Za-z0-9])CVE-\d{4}-\d{4,}(?!\d)", re.IGNORECASE)
_OSV_RE = re.compile(r"(?<![A-Za-z0-9])OSV-\d{4}-\d+(?!\d)", re.IGNORECASE)

# 各家族的容器字段。不同来源把这些记录放在不同键下。
_CONTAINERS: dict[str, tuple[str, ...]] = {
    "attack": ("techniques", "tactics", "attack_patterns"),
    "cwe": ("weaknesses", "weakness", "cwe"),
    "capec": ("patterns", "pattern", "capec"),
}
_COMMON_CONTAINERS = ("objects", "items", "data", "records", "entries", "results")

# 文件匹配规则：顺序固定，avoid 交叉匹配。
_FAMILY_GLOBS: tuple[tuple[str, str], ...] = (
    ("attack", "attack-*.json"),
    ("cwe", "cwe*.json"),
    ("capec", "capec*.json"),
)

from .paths import DEFAULT_KNOWLEDGE_DIR

_DEFAULT_ROOT = DEFAULT_KNOWLEDGE_DIR / "taxonomy"


def _walk_strings(value: Any) -> Iterator[str]:
    """递归产出结构里的所有字符串（含字典键）。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key)
            yield from _walk_strings(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _walk_strings(item)


def _taxonomy_of(node: Any) -> Mapping[str, Any]:
    """兼容 Node 对象和普通字典。"""
    if isinstance(node, Mapping):
        value = node.get("taxonomy")
    else:
        value = getattr(node, "taxonomy", None)
    return value if isinstance(value, Mapping) else {}


def normalize_ids(node: Any) -> list[str]:
    """从节点 taxonomy 中提取标准编号，返回去重排序后的列表。

    输出形如 ``attack:T1190`` / ``cwe:CWE-22`` / ``cve:CVE-2017-9841`` /
    ``osv:OSV-2020-1``。同时扫描键和值，兼容嵌套结构。
    """
    taxonomy = _taxonomy_of(node)
    if not taxonomy:
        return []

    attack: set[str] = set()
    cwe: set[str] = set()
    cve: set[str] = set()
    osv: set[str] = set()

    for text in _walk_strings(taxonomy):
        for match in _ATTACK_RE.finditer(text):
            attack.add(match.group(0).upper())
        for match in _CWE_RE.finditer(text):
            cwe.add(match.group(0).upper())
        for match in _CVE_RE.finditer(text):
            cve.add(match.group(0).upper())
        for match in _OSV_RE.finditer(text):
            osv.add(match.group(0).upper())

    # 按 family 固定顺序输出，每个 family 内再排序；与 ids_text 的示例一致。
    result: list[str] = []
    for prefix, values in (
        ("attack", attack),
        ("cwe", cwe),
        ("cve", cve),
        ("osv", osv),
    ):
        result.extend(f"{prefix}:{item}" for item in sorted(values))
    return result


def _looks_like_id(text: str, family: str) -> bool:
    """判断一个键是否像该家族的编号。"""
    value = text.strip().upper()
    if family == "attack":
        return bool(re.fullmatch(r"(?:T\d{4}(?:\.\d{3})?|TA\d{4})", value))
    if family == "cwe":
        return bool(re.fullmatch(r"(?:CWE-\d+|\d+)", value))
    if family == "capec":
        return bool(re.fullmatch(r"(?:CAPEC-\d+|\d+)", value))
    return False


def _normalize_record_key(text: str, family: str) -> str:
    """把记录键统一成标准编号；不是编号时返回空串。"""
    value = text.strip().upper()
    if not _looks_like_id(value, family):
        return ""
    if family == "cwe":
        match = re.fullmatch(r"CWE-(\d+)", value)
        if match:
            return f"CWE-{int(match.group(1))}"
        return f"CWE-{int(value)}"
    if family == "capec":
        match = re.fullmatch(r"CAPEC-(\d+)", value)
        if match:
            return f"CAPEC-{int(match.group(1))}"
        return f"CAPEC-{int(value)}"
    return value


def _records_from_items(items: Any, family: str) -> dict[str, Any]:
    """从记录列表提取 id -> 记录。"""
    if not isinstance(items, (list, tuple)):
        return {}
    records: dict[str, Any] = {}
    id_keys = (
        "external_id",
        "attack_id",
        "cwe_id",
        "capec_id",
        "technique_id",
        "weakness_id",
        "pattern_id",
        "id",
    )
    for item in items:
        if not isinstance(item, Mapping):
            continue
        raw_id: str = ""
        for key in id_keys:
            value = item.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                raw_id = str(value)
                if _looks_like_id(raw_id, family):
                    break
                raw_id = ""
        if not raw_id:
            continue
        normalized = _normalize_record_key(raw_id, family)
        if normalized:
            records[normalized] = dict(item)
    return records


def _extract_records(data: Any, family: str) -> dict[str, Any]:
    """尽力从任意 JSON 结构中提取编号记录。"""
    if isinstance(data, list):
        return _records_from_items(data, family)
    if not isinstance(data, Mapping):
        return {}

    containers = _CONTAINERS.get(family, ()) + _COMMON_CONTAINERS
    records: dict[str, Any] = {}
    for key in containers:
        if key in data:
            records.update(_extract_records(data[key], family))
    if records:
        return records

    # 扁平映射：键本身就是编号，例如 {"T1190": {...}}。
    flat: dict[str, Any] = {}
    for key, value in data.items():
        normalized = _normalize_record_key(str(key), family)
        if normalized:
            flat[normalized] = value
    if flat:
        return flat

    # 单条记录：{"external_id": "T1190", ...}。
    return _records_from_items([data], family)


def _extract_version(data: Any) -> str:
    """提取版本号，仅接受标量值。"""
    if not isinstance(data, Mapping):
        return ""
    for key in ("version", "versions"):
        value = data.get(key)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            text = str(value).strip()
            if text:
                return text
    return ""


def load(root: Path = _DEFAULT_ROOT) -> dict[str, Any]:
    """加载 taxonomy 目录。

    返回 ``{"attack": {...}, "cwe": {...}, "capec": {...}, "versions": {...}}``。
    目录或文件缺失、JSON 损坏时返回对应空结构，不抛异常。
    """
    root = Path(root)
    result: dict[str, Any] = {"attack": {}, "cwe": {}, "capec": {}, "versions": {}}
    if not root.is_dir():
        return result

    for family, pattern in _FAMILY_GLOBS:
        for path in sorted(root.glob(pattern)):
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            records = _extract_records(data, family)
            for key, value in records.items():
                result[family][key] = value
            version = _extract_version(data)
            if version:
                result["versions"][family] = version
    return result


def _family_ids(family: str, value: Any) -> set[str]:
    """收集家族数据中的已知编号。

    优先看字典键（正常 taxonomy 的形态），键里没有编号时再扫描全部字符串。
    """
    if not isinstance(value, (Mapping, list, tuple)):
        return set()

    if isinstance(value, Mapping):
        direct = {
            normalized
            for key in value
            if (normalized := _normalize_record_key(str(key), family))
        }
        if direct:
            return direct

    pattern = _ATTACK_RE if family == "attack" else _CWE_RE
    found: set[str] = set()
    for text in _walk_strings(value):
        for match in pattern.finditer(text):
            found.add(match.group(0).upper())
    return found


def validate_node_taxonomy(node: Any, tax: Mapping[str, Any]) -> list[str]:
    """检查节点引用的 ATT&CK/CWE 编号是否存在于 taxonomy。

    只返回警告字符串，不阻断。tax 为空或某家族没有可识别编号时跳过该家族。
    """
    if not isinstance(tax, Mapping) or not tax:
        return []
    if not tax.get("attack") and not tax.get("cwe"):
        return []

    references = normalize_ids(node)
    warnings: list[str] = []
    for family, prefix in (("attack", "attack:"), ("cwe", "cwe:")):
        family_data = tax.get(family)
        if not family_data:
            continue
        known = _family_ids(family, family_data)
        if not known:
            continue
        label = "ATT&CK" if family == "attack" else "CWE"
        for reference in references:
            if not reference.startswith(prefix):
                continue
            value = reference.split(":", 1)[1]
            if value not in known:
                warnings.append(f"{label} 编号不存在: {value}")
    return warnings


__all__ = ["load", "normalize_ids", "validate_node_taxonomy"]
