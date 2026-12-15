"""把冻结 taxonomy 转成知识节点，并把映射编号回写到源节点。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from .model import Edge, Node, node_id
from .taxonomy import normalize_ids


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def collect_taxonomy(
    knowledge_root: Path, report
) -> tuple[list[Node], list[Edge]]:
    """把 ATT&CK/CWE/CAPEC 分类数据转成可检索节点。

    分类节点是外部权威数据，状态固定为 ``verified``；它们不是实测证据，
    只负责给 case/recipe 提供稳定的编号锚点。
    """
    tax_dir = knowledge_root / "taxonomy"
    nodes: list[Node] = []
    edges: list[Edge] = []

    attack_paths = sorted(tax_dir.glob("attack-*.json"))
    if attack_paths:
        path = attack_paths[-1]
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            report.errors.append(f"读取 taxonomy 失败 {path.name}: {exc}")
            data = {}
        version = str(data.get("version") or "")
        for tid, item in sorted((data.get("techniques") or {}).items()):
            if not isinstance(item, dict):
                continue
            tactics = tuple(str(x) for x in (item.get("tactics") or ()) if x)
            name = str(item.get("name") or tid)
            nodes.append(
                Node(
                    id=node_id("technique", tid),
                    type="technique",
                    domain="academic",
                    title=name,
                    summary=(
                        f"ATT&CK {tid}"
                        + (f" · tactics: {', '.join(tactics)}" if tactics else "")
                    ),
                    tags=(tid, *tactics, "source:attack"),
                    taxonomy={
                        "attack": {
                            "version": version,
                            "id": tid,
                            "tactics": list(tactics),
                            "subtechnique_of": item.get("subtechnique_of"),
                        }
                    },
                    status="verified",
                    confidence=1.0,
                    source={
                        "adapter": "attack-taxonomy",
                        "version": version,
                        "path": _relative(path, knowledge_root.parent),
                    },
                )
            )
            parent = item.get("subtechnique_of")
            if isinstance(parent, str) and parent:
                edges.append(
                    Edge(
                        src=node_id("technique", tid),
                        dst=node_id("technique", parent),
                        relation="variant_of",
                        status="verified",
                        confidence=1.0,
                    )
                )

    for filename, kind, node_type in (
        ("cwe.json", "cwe", "weakness"),
        ("capec.json", "capec", "weakness"),
    ):
        path = tax_dir / filename
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            report.errors.append(f"读取 taxonomy 失败 {filename}: {exc}")
            continue
        version = str(data.get("version") or "")
        entries = data.get("weaknesses") or data.get("patterns") or {}
        for identifier, item in sorted(entries.items()):
            if not isinstance(item, dict):
                item = {"name": str(item)}
            name = str(item.get("name") or identifier)
            nodes.append(
                Node(
                    id=node_id(node_type, identifier),
                    type=node_type,
                    domain="academic",
                    title=name,
                    summary=f"{kind.upper()} {identifier}",
                    tags=(identifier, f"source:{kind}"),
                    taxonomy={kind: {"version": version, "id": identifier}},
                    status="verified",
                    confidence=1.0,
                    source={
                        "adapter": f"{kind}-taxonomy",
                        "version": version,
                        "path": _relative(path, knowledge_root.parent),
                    },
                )
            )

    return nodes, edges


def propagate_mapped_taxonomy(nodes: list[Node], edges: list[Edge]) -> None:
    """把映射边另一端的编号写回源节点，供 --cwe/--attack 过滤命中。

    edges 仍然保留完整图结构；这里只是构建期的反向索引，避免查询时每次
    都做一次 self-join。
    """
    by_id = {node.id: node for node in nodes}
    academic = {
        node.id: normalize_ids(node)
        for node in nodes
        if node.domain == "academic"
    }
    updates: dict[str, Node] = {}
    for edge in edges:
        if edge.relation not in {"classified_as", "implements", "covers", "exploits"}:
            continue
        mapped = academic.get(edge.dst)
        if not mapped:
            continue
        source = updates.get(edge.src) or by_id.get(edge.src)
        if source is None or source.domain == "academic":
            continue
        taxonomy = dict(source.taxonomy)
        current = list(taxonomy.get("mapped") or [])
        taxonomy["mapped"] = sorted(set(current) | set(mapped))
        updates[source.id] = replace(source, taxonomy=taxonomy)

    for index, node in enumerate(nodes):
        if node.id in updates:
            nodes[index] = updates[node.id]
