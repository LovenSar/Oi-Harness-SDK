"""知识索引的构建辅助：建表、写入、输入校验与 build_id。

与 store.py 分开，避免单个文件同时承担查询与构建两套职责。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Iterable, Mapping

from .model import Edge, Node, validate_edge_dict, validate_node_dict
from .taxonomy import normalize_ids


def _create_schema(conn: sqlite3.Connection) -> str:
    """建表并返回实际可用的 FTS5 分词器；全部失败返回空串。"""
    conn.executescript(
        """
        CREATE TABLE nodes (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,
            domain TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '[]',
            tags_text TEXT NOT NULL DEFAULT '',
            taxonomy TEXT NOT NULL DEFAULT '{}',
            ids_text TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'raw',
            confidence REAL NOT NULL DEFAULT 0.5,
            source TEXT NOT NULL DEFAULT '{}',
            evidence_refs TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            schema_version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE edges (
            src TEXT NOT NULL,
            dst TEXT NOT NULL,
            relation TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'raw',
            confidence REAL NOT NULL DEFAULT 0.5,
            evidence_refs TEXT NOT NULL DEFAULT '[]',
            schema_version INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (src, dst, relation)
        );
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE INDEX idx_nodes_type ON nodes(type);
        CREATE INDEX idx_nodes_domain ON nodes(domain);
        CREATE INDEX idx_nodes_status ON nodes(status);
        CREATE INDEX idx_edges_dst ON edges(dst);
        """
    )

    for tokenizer in ("trigram", "unicode61"):
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE nodes_fts USING fts5("
                "id UNINDEXED, title, summary, body, tags_text, ids_text, "
                f"tokenize='{tokenizer}')"
            )
            return tokenizer
        except sqlite3.OperationalError:
            continue
    return ""


def _insert_all(
    conn: sqlite3.Connection,
    nodes: list[Node],
    edges: list[Edge],
    tokenizer: str,
) -> None:
    """按 id 顺序写入节点、FTS 与边。"""
    node_rows = []
    for node in nodes:
        ids_text = " ".join(normalize_ids(node))
        node_rows.append(
            (
                node.id,
                node.type,
                node.domain,
                node.title,
                node.summary,
                node.body,
                json.dumps(list(node.tags), ensure_ascii=False),
                " ".join(node.tags),
                json.dumps(dict(node.taxonomy), ensure_ascii=False, sort_keys=True),
                ids_text,
                node.status,
                float(node.confidence),
                json.dumps(dict(node.source), ensure_ascii=False, sort_keys=True),
                json.dumps([dict(item) for item in node.evidence_refs], ensure_ascii=False),
                node.created_at,
                node.updated_at,
                int(node.schema_version),
            )
        )

    conn.executemany(
        "INSERT INTO nodes (id, type, domain, title, summary, body, tags, tags_text, "
        "taxonomy, ids_text, status, confidence, source, evidence_refs, created_at, "
        "updated_at, schema_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        node_rows,
    )

    if tokenizer:
        conn.executemany(
            "INSERT INTO nodes_fts (id, title, summary, body, tags_text, ids_text) "
            "VALUES (?,?,?,?,?,?)",
            [
                (node.id, node.title, node.summary, node.body, " ".join(node.tags),
                 " ".join(normalize_ids(node)))
                for node in nodes
            ],
        )

    conn.executemany(
        "INSERT INTO edges (src, dst, relation, status, confidence, evidence_refs, "
        "schema_version) VALUES (?,?,?,?,?,?,?)",
        [
            (
                edge.src,
                edge.dst,
                edge.relation,
                edge.status,
                float(edge.confidence),
                json.dumps([dict(item) for item in edge.evidence_refs], ensure_ascii=False),
                int(edge.schema_version),
            )
            for edge in edges
        ],
    )


def _coerce_nodes(nodes: Iterable[Node | Mapping[str, Any]] | None) -> list[Node]:
    """转换并校验节点，返回按 id 排序的列表。"""
    result: list[Node] = []
    seen: set[str] = set()
    for index, raw in enumerate(nodes or ()):
        if isinstance(raw, Node):
            node = raw
            source_dict = node.to_dict()
        elif isinstance(raw, Mapping):
            source_dict = dict(raw)
            node = Node.from_dict(source_dict)
        elif callable(getattr(raw, "to_dict", None)):
            source_dict = raw.to_dict()
            node = Node.from_dict(source_dict)
        else:
            raise ValueError(f"nodes[{index}] 必须是 Node 或对象")

        # 直接校验原始输入，避免 from_dict 的宽松转换掩盖非法类型。
        errors = validate_node_dict(source_dict)
        if errors:
            raise ValueError(f"nodes[{index}] ({node.id or '?'}): " + "; ".join(errors))
        if node.id in seen:
            raise ValueError(f"重复节点 id: {node.id}")
        seen.add(node.id)
        result.append(node)
    return sorted(result, key=lambda item: item.id)


def _coerce_edges(edges: Iterable[Edge | Mapping[str, Any]] | None) -> list[Edge]:
    """转换并校验边，返回按 (src,dst,relation) 排序的列表。"""
    result: list[Edge] = []
    seen: set[tuple[str, str, str]] = set()
    for index, raw in enumerate(edges or ()):
        if isinstance(raw, Edge):
            edge = raw
            source_dict = edge.to_dict()
        elif isinstance(raw, Mapping):
            source_dict = dict(raw)
            edge = Edge.from_dict(source_dict)
        elif callable(getattr(raw, "to_dict", None)):
            source_dict = raw.to_dict()
            edge = Edge.from_dict(source_dict)
        else:
            raise ValueError(f"edges[{index}] 必须是 Edge 或对象")

        errors = validate_edge_dict(source_dict)
        if errors:
            raise ValueError(f"edges[{index}]: " + "; ".join(errors))
        key = (edge.src, edge.dst, edge.relation)
        if key in seen:
            raise ValueError(f"重复边: {edge.src} -[{edge.relation}]-> {edge.dst}")
        seen.add(key)
        result.append(edge)
    return sorted(result, key=lambda item: (item.src, item.dst, item.relation))


def _build_id(
    node_dicts: list[dict[str, Any]],
    edge_dicts: list[dict[str, Any]],
    meta: Mapping[str, str],
) -> str:
    """同输入得到同 build_id；不包含构建时间等易变信息。"""
    payload = {
        "nodes": sorted(node_dicts, key=lambda item: str(item.get("id", ""))),
        "edges": sorted(
            edge_dicts,
            key=lambda item: (
                str(item.get("src", "")),
                str(item.get("dst", "")),
                str(item.get("relation", "")),
            ),
        ),
        "meta": dict(meta),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


__all__ = [
    "_create_schema",
    "_insert_all",
    "_coerce_nodes",
    "_coerce_edges",
    "_build_id",
]
