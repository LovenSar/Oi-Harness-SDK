"""把各类知识源收集为 :class:`Node` / :class:`Edge`。

数据源：

* ``knowledge/records/**/*.json``：单节点、节点数组或 ``{"nodes": [], "edges": []}``
* ``knowledge/mappings/**/*.jsonl``：每行一条边
* ``knowledge/skills/**/SKILL.md``：技能正文与 ``recipes/*.md`` 子配方
* ``knowledge/method_cards/*.md``：方法卡
* ``PLAYBOOK.md``：实战 playbook

所有文本在入库前经过 :mod:`knowledge_engine.security` 脱敏；含私钥的文件整体拒绝。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .adapters.oss import collect_oss_corpus
from .adapters.parsing import (
    extract_taxonomy_refs,
    first_heading,
    slugify,
    split_frontmatter,
)
from .paths import knowledge_dir
from .model import Edge, Node, node_id, validate_edge_dict, validate_node_dict
from .taxonomy_nodes import collect_taxonomy, propagate_mapped_taxonomy
from .security import (
    BLOCKED_DIR_NAMES,
    BLOCKED_EXTENSIONS,
    contains_private_key,
    redact,
    scan,
)

LESSON_SKILL_NAMES = frozenset(
    {"battle-tested-patterns", "breakthrough-hints", "vuln-knowledge-base"}
)

SKILL_CONFIDENCE = 0.6
VULN_SKILL_CONFIDENCE = 0.7
ADAPTER_CONFIDENCE = 0.6

_RECORD_SUFFIX = ".json"
_MAPPING_SUFFIX = ".jsonl"
_MARKDOWN_SUFFIX = ".md"


@dataclass
class IngestReport:
    """一次收集过程的统计。"""

    nodes: int = 0
    edges: int = 0
    skipped: int = 0
    redactions: int = 0
    blocked: int = 0
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _is_blocked_in_tree(path: Path, root: Path) -> bool:
    """只检查 root 以下的路径段。

    仓库本身可能位于名为 ``data`` 的目录下（Windows 应用数据目录），直接用
    :func:`is_blocked_path` 会把整个仓库判为禁区，因此这里先取相对路径。
    """
    candidate = Path(path)
    if candidate.suffix.lower() in BLOCKED_EXTENSIONS:
        return True
    try:
        parts = candidate.relative_to(root).parts
    except ValueError:
        parts = candidate.parts
    return any(part.lower() in BLOCKED_DIR_NAMES for part in parts)


def _iter_files(base: Path, suffix: str) -> Iterator[Path]:
    """遍历 base 下指定后缀的文件，跳过禁止目录，顺序稳定。"""
    base = Path(base)
    if not base.is_dir() or base.name.lower() in BLOCKED_DIR_NAMES:
        return
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            name for name in dirnames if name.lower() not in BLOCKED_DIR_NAMES
        )
        for name in sorted(filenames):
            if name.lower().endswith(suffix):
                yield Path(dirpath) / name


def _read_text(path: Path, report: IngestReport, root: Path) -> str | None:
    """读取 UTF-8 文本；禁止路径或读取失败时返回 None。"""
    if _is_blocked_in_tree(path, root):
        report.blocked += 1
        return None
    try:
        # utf-8-sig 兼容 Windows 编辑器写入的 BOM，普通 UTF-8 不受影响。
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        report.skipped += 1
        report.errors.append(f"读取失败 {_relative(path, root)}: {exc}")
        return None


def _read_source(path: Path, report: IngestReport, root: Path) -> str | None:
    """读取可索引文本；含私钥的文件整体拒绝。"""
    text = _read_text(path, report, root)
    if text is None:
        return None
    if contains_private_key(text):
        report.blocked += 1
        return None
    return text


def _redact_field(value: str, report: IngestReport) -> str:
    cleaned, findings = redact(value)
    report.redactions += len(findings)
    return cleaned


def _sanitize_node(node: Node, report: IngestReport) -> Node:
    """对 title/summary/body/tags 脱敏，返回新节点。"""
    return replace(
        node,
        title=_redact_field(node.title, report),
        summary=_redact_field(node.summary, report),
        body=_redact_field(node.body, report),
        tags=tuple(_redact_field(tag, report) for tag in node.tags),
    )


def _unique(values: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def _taxonomy_from_refs(refs: list[str]) -> dict[str, list[str]]:
    """把正文提取的编号放进 taxonomy，供 CLI 的 --attack/--cwe 过滤使用。"""
    attack = [ref for ref in refs if ref.startswith("T")]
    cwe = [ref for ref in refs if ref.startswith("CWE-")]
    taxonomy: dict[str, list[str]] = {}
    if attack:
        taxonomy["attack"] = attack
    if cwe:
        taxonomy["cwe"] = cwe
    return taxonomy


def _accept_node(
    node: Node,
    origin: str,
    nodes: list[Node],
    seen: dict[str, Node],
    report: IngestReport,
) -> None:
    errors = validate_node_dict(node.to_dict())
    if errors:
        report.skipped += 1
        report.errors.append(
            f"{origin}: 无效节点 {node.id or '<无 id>'}: " + "; ".join(errors)
        )
        return
    existing = seen.get(node.id)
    if existing is not None:
        report.skipped += 1
        if existing != node:
            report.errors.append(
                f"{origin}: 重复 id 且内容不同，保留第一条: {node.id}"
            )
        return
    seen[node.id] = node
    nodes.append(node)
    report.nodes += 1


def _accept_edge(
    edge: Edge,
    origin: str,
    edges: list[Edge],
    seen: dict[tuple[str, str, str], Edge],
    report: IngestReport,
) -> None:
    errors = validate_edge_dict(edge.to_dict())
    if errors:
        report.skipped += 1
        report.errors.append(f"{origin}: 无效边: " + "; ".join(errors))
        return
    key = (edge.src, edge.dst, edge.relation)
    existing = seen.get(key)
    if existing is not None:
        report.skipped += 1
        if existing != edge:
            report.errors.append(
                f"{origin}: 重复边且内容不同，保留第一条: {key[0]} -{key[2]}-> {key[1]}"
            )
        return
    seen[key] = edge
    edges.append(edge)
    report.edges += 1


# ---------------------------------------------------------------------------
# records / mappings
# ---------------------------------------------------------------------------


def _decode_json(text: str, path: Path, root: Path, report: IngestReport) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        report.skipped += 1
        report.errors.append(f"JSON 解析失败 {_relative(path, root)}: {exc}")
        return None


def _split_payload(data: Any, path: Path, root: Path, report: IngestReport) -> tuple[list[Any], list[Any]]:
    """把 records JSON 拆成节点与边两个列表。"""
    if isinstance(data, list):
        return data, []
    if isinstance(data, Mapping):
        if "nodes" in data or "edges" in data:
            raw_nodes = data.get("nodes") or []
            raw_edges = data.get("edges") or []
            if not isinstance(raw_nodes, list):
                report.errors.append(
                    f"{_relative(path, root)}: nodes 必须是数组"
                )
                raw_nodes = []
            if not isinstance(raw_edges, list):
                report.errors.append(
                    f"{_relative(path, root)}: edges 必须是数组"
                )
                raw_edges = []
            return list(raw_nodes), list(raw_edges)
        return [data], []
    report.skipped += 1
    report.errors.append(
        f"{_relative(path, root)}: 顶层必须是对象或数组"
    )
    return [], []


def _collect_records(
    root: Path, knowledge_root: Path, report: IngestReport
) -> tuple[list[Node], list[Edge]]:
    nodes: list[Node] = []
    edges: list[Edge] = []
    for path in _iter_files(knowledge_root / "records", _RECORD_SUFFIX):
        text = _read_source(path, report, root)
        if text is None:
            continue
        data = _decode_json(text, path, root, report)
        if data is None:
            continue
        raw_nodes, raw_edges = _split_payload(data, path, root, report)
        origin = _relative(path, root)

        for item in raw_nodes:
            if not isinstance(item, Mapping):
                report.skipped += 1
                report.errors.append(f"{origin}: 节点必须是对象")
                continue
            payload = dict(item)
            problems = validate_node_dict(payload)
            if problems:
                report.skipped += 1
                report.errors.append(f"{origin}: 无效记录: " + "; ".join(problems))
                continue
            nodes.append(_sanitize_node(Node.from_dict(payload), report))

        for item in raw_edges:
            if not isinstance(item, Mapping):
                report.skipped += 1
                report.errors.append(f"{origin}: 边必须是对象")
                continue
            payload = dict(item)
            problems = validate_edge_dict(payload)
            if problems:
                report.skipped += 1
                report.errors.append(f"{origin}: 无效边记录: " + "; ".join(problems))
                continue
            edges.append(Edge.from_dict(payload))

    return nodes, edges


def _collect_mappings(
    root: Path, knowledge_root: Path, report: IngestReport
) -> list[Edge]:
    edges: list[Edge] = []
    for path in _iter_files(knowledge_root / "mappings", _MAPPING_SUFFIX):
        text = _read_source(path, report, root)
        if text is None:
            continue
        origin = _relative(path, root)
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                report.skipped += 1
                report.errors.append(f"{origin}:{line_number}: JSON 解析失败: {exc}")
                continue
            if not isinstance(payload, Mapping):
                report.skipped += 1
                report.errors.append(f"{origin}:{line_number}: 边必须是对象")
                continue
            payload = dict(payload)
            problems = validate_edge_dict(payload)
            if problems:
                report.skipped += 1
                report.errors.append(
                    f"{origin}:{line_number}: 无效边记录: " + "; ".join(problems)
                )
                continue
            edges.append(Edge.from_dict(payload))
    return edges


# ---------------------------------------------------------------------------
# knowledge skills
# ---------------------------------------------------------------------------


def _skill_source(path: Path, root: Path) -> dict[str, str]:
    return {"adapter": "knowledge-skill", "path": _relative(path, root)}


def _skill_node(
    *,
    skill_slug: str,
    skill_name: str,
    display_name: str,
    skill_description: str,
    body: str,
    tags: tuple[str, ...],
    taxonomy: dict[str, list[str]],
    path: Path,
    root: Path,
) -> Node:
    node_type = "lesson" if skill_name in LESSON_SKILL_NAMES else "recipe"
    confidence = (
        VULN_SKILL_CONFIDENCE
        if skill_name == "vuln-knowledge-base"
        else SKILL_CONFIDENCE
    )
    return Node(
        id=node_id(node_type, f"skill-{skill_slug}"),
        type=node_type,
        domain="engineering",
        title=display_name,
        summary=skill_description,
        body=body,
        tags=tags,
        taxonomy=taxonomy,
        status="inferred",
        confidence=confidence,
        source=_skill_source(path, root),
    )


def _recipe_node(
    *,
    parent_slug: str,
    skill_name: str,
    recipe_slug: str,
    title: str,
    body: str,
    tags: tuple[str, ...],
    taxonomy: dict[str, list[str]],
    path: Path,
    root: Path,
) -> Node:
    return Node(
        id=node_id("recipe", f"skill-{parent_slug}-{recipe_slug}"),
        type="recipe",
        domain="engineering",
        title=title,
        summary=f"技能 {skill_name} 的配方",
        body=body,
        tags=tags,
        taxonomy=taxonomy,
        status="inferred",
        confidence=SKILL_CONFIDENCE,
        source=_skill_source(path, root),
    )


def _collect_skills(
    root: Path, knowledge_root: Path, report: IngestReport
) -> tuple[list[Node], list[Edge]]:
    nodes: list[Node] = []
    edges: list[Edge] = []
    skills_root = knowledge_root / "skills"

    for skill_md in _iter_files(skills_root, _MARKDOWN_SUFFIX):
        if skill_md.name != "SKILL.md":
            continue
        skill_dir = skill_md.parent
        skill_slug = slugify(skill_dir.name)
        body_text = _read_source(skill_md, report, root)
        if body_text is None:
            # 含私钥的技能整体拒绝，子配方也不索引。
            continue

        meta, body = split_frontmatter(body_text)
        # 目录名即技能名；frontmatter 的 name 只作为展示标题的兜底。
        skill_name = skill_dir.name
        display_name = meta.get("name", "").strip() or skill_name
        description = meta.get("description", "").strip()
        refs = extract_taxonomy_refs(body)
        tags = _unique([skill_name, "source:knowledge-skill", *refs])

        parent = _skill_node(
            skill_slug=skill_slug,
            skill_name=skill_name,
            display_name=display_name,
            skill_description=description,
            body=body,
            tags=tags,
            taxonomy=_taxonomy_from_refs(refs),
            path=skill_md,
            root=root,
        )
        parent = _sanitize_node(parent, report)
        nodes.append(parent)

        recipes_dir = skill_dir / "recipes"
        if not recipes_dir.is_dir():
            continue
        for recipe_path in _iter_files(recipes_dir, _MARKDOWN_SUFFIX):
            recipe_text = _read_source(recipe_path, report, root)
            if recipe_text is None:
                continue
            recipe_meta, recipe_body = split_frontmatter(recipe_text)
            recipe_title = (
                recipe_meta.get("name", "").strip()
                or first_heading(recipe_body)
                or recipe_path.stem
            )
            recipe_slug = slugify(recipe_path.stem)
            recipe_refs = extract_taxonomy_refs(recipe_body)
            recipe_tags = _unique(
                [skill_name, recipe_path.name, "source:knowledge-skill", *recipe_refs]
            )
            child = _recipe_node(
                parent_slug=skill_slug,
                skill_name=skill_name,
                recipe_slug=recipe_slug,
                title=recipe_title,
                body=recipe_body,
                tags=recipe_tags,
                taxonomy=_taxonomy_from_refs(recipe_refs),
                path=recipe_path,
                root=root,
            )
            child = _sanitize_node(child, report)
            nodes.append(child)
            edges.append(
                Edge(
                    src=child.id,
                    dst=parent.id,
                    relation="derived_from",
                    status="inferred",
                    confidence=SKILL_CONFIDENCE,
                )
            )

    return nodes, edges


# ---------------------------------------------------------------------------
# method cards / playbook
# ---------------------------------------------------------------------------


def _collect_method_cards(root: Path, knowledge_root: Path, report: IngestReport) -> list[Node]:
    nodes: list[Node] = []
    cards_dir = knowledge_root / "method_cards"
    for path in _iter_files(cards_dir, _MARKDOWN_SUFFIX):
        text = _read_source(path, report, root)
        if text is None:
            continue
        _, body = split_frontmatter(text)
        slug = slugify(path.stem)
        refs = extract_taxonomy_refs(body)
        node = Node(
            id=node_id("recipe", f"method-card-{slug}"),
            type="recipe",
            domain="engineering",
            title=first_heading(body) or path.stem,
            summary=f"方法卡 {path.name}",
            body=body,
            tags=_unique([path.stem, path.name, "source:method-card", *refs]),
            taxonomy=_taxonomy_from_refs(refs),
            status="inferred",
            confidence=ADAPTER_CONFIDENCE,
            source={"adapter": "method-card", "path": _relative(path, root)},
        )
        nodes.append(_sanitize_node(node, report))
    return nodes


def _collect_playbook(root: Path, report: IngestReport) -> list[Node]:
    path = root / "PLAYBOOK.md"
    if not path.is_file():
        return []
    text = _read_source(path, report, root)
    if text is None:
        return []
    _, body = split_frontmatter(text)
    refs = extract_taxonomy_refs(body)
    node = Node(
        id=node_id("lesson", "playbook"),
        type="lesson",
        domain="engineering",
        title=first_heading(body) or "Playbook",
        summary="",
        body=body,
        tags=_unique(["playbook", "source:playbook", *refs]),
        taxonomy=_taxonomy_from_refs(refs),
        status="inferred",
        confidence=ADAPTER_CONFIDENCE,
        source={"adapter": "playbook", "path": "PLAYBOOK.md"},
    )
    return [_sanitize_node(node, report)]


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------


def collect_nodes(
    root: Path,
    knowledge_root: Path | None = None,
    include_adapters: bool = True,
) -> tuple[list[Node], list[Edge], IngestReport]:
    """收集知识源，返回去重后的节点、边与统计。

    ``include_adapters=False`` 时只读 ``knowledge/records`` 与 ``mappings``，
    不碰 knowledge/skills/method_cards/PLAYBOOK（对应 CLI 的 ``--no-adapters``）。
    """
    root = Path(root).resolve()
    knowledge_root = (
        Path(knowledge_root).resolve()
        if knowledge_root is not None
        else knowledge_dir(root)
    )

    report = IngestReport()
    nodes: list[Node] = []
    edges: list[Edge] = []
    seen_nodes: dict[str, Node] = {}
    seen_edges: dict[tuple[str, str, str], Edge] = {}

    record_nodes, record_edges = _collect_records(root, knowledge_root, report)
    mapping_edges = _collect_mappings(root, knowledge_root, report)
    if include_adapters:
        tax_nodes, tax_edges = collect_taxonomy(knowledge_root, report)
        oss_nodes, oss_edges = collect_oss_corpus(knowledge_root, report)
        skill_nodes, skill_edges = _collect_skills(root, knowledge_root, report)
        card_nodes = _collect_method_cards(root, knowledge_root, report)
        playbook_nodes = _collect_playbook(root, report)
    else:
        tax_nodes, tax_edges = [], []
        oss_nodes, oss_edges = [], []
        skill_nodes, skill_edges, card_nodes, playbook_nodes = [], [], [], []

    for node in record_nodes:
        _accept_node(node, "records", nodes, seen_nodes, report)
    for edge in record_edges:
        _accept_edge(edge, "records", edges, seen_edges, report)
    for edge in mapping_edges:
        _accept_edge(edge, "mappings", edges, seen_edges, report)
    for node in tax_nodes:
        _accept_node(node, "taxonomy", nodes, seen_nodes, report)
    for edge in tax_edges:
        _accept_edge(edge, "taxonomy", edges, seen_edges, report)
    for node in oss_nodes:
        _accept_node(node, "oss-fuzz", nodes, seen_nodes, report)
    for edge in oss_edges:
        _accept_edge(edge, "oss-fuzz", edges, seen_edges, report)
    for node in skill_nodes:
        _accept_node(node, "knowledge-skill", nodes, seen_nodes, report)
    for edge in skill_edges:
        _accept_edge(edge, "knowledge-skill", edges, seen_edges, report)
    for node in card_nodes:
        _accept_node(node, "method-card", nodes, seen_nodes, report)
    for node in playbook_nodes:
        _accept_node(node, "playbook", nodes, seen_nodes, report)

    propagate_mapped_taxonomy(nodes, edges)
    return nodes, edges, report


def iter_source_files(
    root: Path, knowledge_root: Path | None = None
) -> Iterator[Path]:
    """按固定顺序列出所有会被索引的源文件（只读，供 audit 使用）。"""
    root = Path(root).resolve()
    knowledge_root = (
        Path(knowledge_root).resolve()
        if knowledge_root is not None
        else knowledge_dir(root)
    )

    yield from _iter_files(knowledge_root / "records", _RECORD_SUFFIX)
    yield from _iter_files(knowledge_root / "mappings", _MAPPING_SUFFIX)

    skills_root = knowledge_root / "skills"
    for path in _iter_files(skills_root, _MARKDOWN_SUFFIX):
        if path.name == "SKILL.md" or path.parent.name == "recipes":
            yield path

    yield from _iter_files(
        knowledge_root / "method_cards", _MARKDOWN_SUFFIX
    )

    playbook = root / "PLAYBOOK.md"
    if playbook.is_file():
        yield playbook


def _count_ids(text: str) -> list[str]:
    """从 records JSON 文本中提取节点 id（宽松解析）。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    raw_nodes: list[Any] = []
    if isinstance(data, list):
        raw_nodes = data
    elif isinstance(data, Mapping):
        if "nodes" in data and isinstance(data.get("nodes"), list):
            raw_nodes = data["nodes"]
        elif "id" in data:
            raw_nodes = [data]
    return [
        str(item["id"])
        for item in raw_nodes
        if isinstance(item, Mapping) and isinstance(item.get("id"), str)
    ]


def _sensitive_hits(text: str, relative: str) -> list[dict[str, Any]]:
    """扫描单个源文件的敏感命中，并换算出行号。"""
    hits: list[dict[str, Any]] = []
    for finding in scan(text):
        line = text.count("\n", 0, finding.start) + 1
        hits.append(
            {
                "path": relative,
                "line": line,
                "kind": finding.kind,
                "preview": finding.preview,
            }
        )
    return hits


def _audit_record_text(
    path: Path, text: str, root: Path
) -> tuple[list[str], list[str]]:
    """审计一个 records 文件，返回 (问题列表, 节点 id 列表)。"""
    relative = _relative(path, root)
    ids = _count_ids(text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return [f"{relative}: JSON 解析失败: {exc}"], ids

    invalid: list[str] = []
    message_report = IngestReport()
    raw_nodes, raw_edges = _split_payload(data, path, root, message_report)
    invalid.extend(f"{relative}: {message}" for message in message_report.errors)

    for item in raw_nodes:
        if not isinstance(item, Mapping):
            invalid.append(f"{relative}: 节点必须是对象")
            continue
        invalid.extend(
            f"{relative}: {message}" for message in validate_node_dict(dict(item))
        )
    for item in raw_edges:
        if not isinstance(item, Mapping):
            invalid.append(f"{relative}: 边必须是对象")
            continue
        invalid.extend(
            f"{relative}: {message}" for message in validate_edge_dict(dict(item))
        )
    return invalid, ids


def _audit_mapping_text(path: Path, text: str, root: Path) -> list[str]:
    """审计一个 mappings JSONL 文件。"""
    relative = _relative(path, root)
    invalid: list[str] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            invalid.append(f"{relative}:{line_number}: JSON 解析失败: {exc}")
            continue
        if not isinstance(payload, Mapping):
            invalid.append(f"{relative}:{line_number}: 边必须是对象")
            continue
        invalid.extend(
            f"{relative}:{line_number}: {message}"
            for message in validate_edge_dict(dict(payload))
        )
    return invalid


def audit_sources(
    root: Path, knowledge_root: Path | None = None
) -> dict[str, Any]:
    """只读审计：敏感命中、无效记录、重复 id、禁止路径。"""
    root = Path(root).resolve()
    knowledge_root = (
        Path(knowledge_root).resolve()
        if knowledge_root is not None
        else knowledge_dir(root)
    )

    invalid: list[str] = []
    sensitive: list[dict[str, Any]] = []
    blocked: list[str] = []
    duplicate_ids: list[str] = []
    files = 0
    id_counts: dict[str, int] = {}

    for path in iter_source_files(root, knowledge_root):
        files += 1
        relative = _relative(path, root)
        if _is_blocked_in_tree(path, root):
            blocked.append(relative)
            continue
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            invalid.append(f"{relative}: 读取失败: {exc}")
            continue

        if contains_private_key(text):
            blocked.append(relative)

        sensitive.extend(_sensitive_hits(text, relative))

        suffix = path.suffix.lower()
        if suffix == _RECORD_SUFFIX:
            problems, ids = _audit_record_text(path, text, root)
            invalid.extend(problems)
            for node_id_value in ids:
                id_counts[node_id_value] = id_counts.get(node_id_value, 0) + 1
        elif suffix == _MAPPING_SUFFIX:
            invalid.extend(_audit_mapping_text(path, text, root))

    duplicate_ids = sorted(
        node_id_value for node_id_value, count in id_counts.items() if count > 1
    )
    return {
        "files": files,
        "invalid": invalid,
        "duplicate_ids": duplicate_ids,
        "sensitive": sensitive,
        "blocked": blocked,
    }


__all__ = [
    "IngestReport",
    "audit_sources",
    "collect_nodes",
    "iter_source_files",
]
