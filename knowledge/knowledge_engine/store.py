"""SQLite 知识索引：原子构建、只读查询与统计。

设计要点：
- 构建先写 ``*.tmp``，成功后 os.replace，失败清理临时文件；
- 搜索先做硬过滤，再做 FTS5 全文匹配，FTS5 不可用时回退 LIKE；
- 所有用户输入都通过 SQL 参数传入，SQL 片段只由固定列名和占位符组成。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from .model import Edge, Node
from .store_build import (
    _build_id,
    _coerce_edges,
    _coerce_nodes,
    _create_schema,
    _insert_all,
)

DEFAULT_INDEX = Path("knowledge/index/knowledge.sqlite3")


def _default_index() -> Path:
    """索引默认位置；容器里用 ``KNOWLEDGE_INDEX`` 指向镜像内的绝对路径。"""
    return Path(os.environ.get("KNOWLEDGE_INDEX", str(DEFAULT_INDEX)))

# 状态权重：verified 最优先，deprecated 最后。
_STATUS_ORDER = (
    "CASE n.status "
    "WHEN 'verified' THEN 0 "
    "WHEN 'inferred' THEN 1 "
    "WHEN 'raw' THEN 2 "
    "WHEN 'refuted' THEN 3 "
    "WHEN 'deprecated' THEN 4 "
    "ELSE 5 END"
)
_ORDER_BY = f"ORDER BY {_STATUS_ORDER}, n.confidence DESC, n.updated_at DESC, n.id ASC"
_MAX_LIMIT = 1000
# 词边界匹配：给标签/编号文本两侧补空格，避免 "we" 命中 "web"。
_TAG_MATCH = "(' ' || n.tags_text || ' ') LIKE ? ESCAPE '\\'"
_ID_MATCH = "(' ' || n.ids_text || ' ') LIKE ? ESCAPE '\\'"


def _cleanup_sqlite(path: Path) -> None:
    """删除临时库及其 journal/wal 附属文件，忽略不存在的项。"""
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            Path(str(path) + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _meta_text(value: Any) -> str:
    """把 meta 值稳定序列化为字符串。"""
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _decode_json(text: Any, default: Any) -> Any:
    """解析数据库里的 JSON 文本，失败返回默认值。"""
    if not isinstance(text, str) or not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _row_to_node(row: sqlite3.Row) -> Node:
    """数据库行转 Node。"""
    data = dict(row)
    tags = _decode_json(data.get("tags"), [])
    taxonomy = _decode_json(data.get("taxonomy"), {})
    source = _decode_json(data.get("source"), {})
    refs = _decode_json(data.get("evidence_refs"), [])
    data["tags"] = tags if isinstance(tags, list) else []
    data["taxonomy"] = taxonomy if isinstance(taxonomy, dict) else {}
    data["source"] = source if isinstance(source, dict) else {}
    data["evidence_refs"] = refs if isinstance(refs, list) else []
    return Node.from_dict(data)


def _row_to_edge(row: sqlite3.Row) -> Edge:
    """数据库行转 Edge。"""
    data = dict(row)
    refs = _decode_json(data.get("evidence_refs"), [])
    data["evidence_refs"] = refs if isinstance(refs, list) else []
    return Edge.from_dict(data)


def _values(value: Any) -> tuple[Any, ...]:
    """过滤条件统一成元组，字符串不按字符拆开。"""
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(value)
    return ()


def _escape_like(text: str) -> str:
    """转义 LIKE 通配符。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_tokens(text: str) -> list[str]:
    """把查询文本拆成可安全放入 FTS5 引号的词。"""
    tokens: list[str] = []
    for raw in re.split(r"\s+", text.strip()):
        token = raw.replace('"', '""').strip()
        if token and any(char.isalnum() for char in token):
            tokens.append(token)
    return tokens


def _fts_expression(tokens: Iterable[str]) -> str:
    """用 OR 组合带引号的词，避免用户输入被当成 FTS 语法。"""
    return " OR ".join(f'"{token}"' for token in tokens)


def _query_id(kind: str, value: Any) -> str:
    """把过滤值统一成 ids_text 中的形式，例如 attack:T1190。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.lower().startswith(f"{kind}:"):
        text = text.split(":", 1)[1].strip()
    upper = text.upper()
    if not upper:
        return ""
    if kind == "attack":
        return f"attack:{upper}"
    prefix = f"{kind.upper()}-"
    if upper.startswith(prefix):
        return f"{kind}:{upper}"
    return f"{kind}:{prefix}{upper.lstrip('-')}"


class KnowledgeStore:
    """只读为主的知识索引访问层。"""

    def __init__(self, conn: sqlite3.Connection, path: Path, readonly: bool) -> None:
        self._conn = conn
        self._path = Path(path)
        self._readonly = readonly
        self._fts: str = ""
        self._detect_fts()

    # ---------- 打开与构建 ----------

    def _detect_fts(self) -> None:
        """探测索引里是否存在 FTS 表，并记录分词器类型。"""
        try:
            row = self._conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='nodes_fts'"
            ).fetchone()
        except sqlite3.DatabaseError:
            row = None
        sql = str(row[0]) if row and row[0] else ""
        if "trigram" in sql:
            self._fts = "trigram"
        elif sql:
            self._fts = "unicode61"

    @classmethod
    def _open_snapshot(cls, path: Path) -> "KnowledgeStore":
        """用内存快照打开刚构建的索引。

        不长期持有目标文件句柄，否则 Windows 上再次 build 时 os.replace 会失败；
        对调用方而言仍是一个只读 KnowledgeStore。
        """
        target = Path(path)
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(":memory:")
            conn.deserialize(target.read_bytes())
        except (AttributeError, OSError, sqlite3.Error):
            if conn is not None:
                conn.close()
            return cls.open(target, readonly=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return cls(conn, target, True)

    @classmethod
    def open(cls, path: Path | str | None = None, readonly: bool = True) -> "KnowledgeStore":
        """打开索引。readonly 使用 ``file:...?mode=ro``，不会创建或修改文件。"""
        target = Path(path) if path is not None else _default_index()
        if readonly:
            if not target.exists():
                raise FileNotFoundError(f"知识索引不存在: {target}")
            uri = target.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            conn.execute("PRAGMA query_only = ON")
        else:
            conn = sqlite3.connect(str(target))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return cls(conn, target, readonly)

    @classmethod
    def build(
        cls,
        nodes: Iterable[Node | Mapping[str, Any]],
        edges: Iterable[Edge | Mapping[str, Any]],
        meta: Mapping[str, Any] | None = None,
        path: Path = DEFAULT_INDEX,
    ) -> "KnowledgeStore":
        """原子构建索引并返回只读实例。输入非法时抛 ValueError，不留下文件。"""
        node_list = _coerce_nodes(nodes)
        edge_list = _coerce_edges(edges)
        node_dicts = [item.to_dict() for item in node_list]
        edge_dicts = [item.to_dict() for item in edge_list]
        user_meta = {str(key): _meta_text(value) for key, value in (meta or {}).items()}
        build_id = _build_id(node_dicts, edge_dicts, user_meta)

        target = Path(path)
        tmp_path = target.with_suffix(".tmp")
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        _cleanup_sqlite(tmp_path)

        try:
            conn = sqlite3.connect(str(tmp_path))
            try:
                conn.execute("PRAGMA journal_mode = DELETE")
                tokenizer = _create_schema(conn)
                _insert_all(conn, node_list, edge_list, tokenizer)
                rows = dict(user_meta)
                rows.update(
                    {
                        "schema_version": "1",
                        "build_id": build_id,
                        "node_count": str(len(node_list)),
                        "edge_count": str(len(edge_list)),
                        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "fts_tokenizer": tokenizer,
                    }
                )
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    sorted(rows.items()),
                )
                conn.commit()
            finally:
                conn.close()
            os.replace(tmp_path, target)
        except BaseException:
            _cleanup_sqlite(tmp_path)
            raise

        return cls._open_snapshot(target)

    # ---------- 查询 ----------

    def _filters(self, query: Any) -> tuple[list[str], list[Any]]:
        """构造硬过滤条件。"""
        clauses: list[str] = []
        params: list[Any] = []

        for column, attr in (
            ("type", "types"),
            ("domain", "domains"),
            ("status", "statuses"),
        ):
            values = [str(item) for item in _values(getattr(query, attr, ())) if str(item)]
            if values:
                placeholders = ",".join("?" for _ in values)
                clauses.append(f"n.{column} IN ({placeholders})")
                params.extend(values)

        tag_patterns: list[str] = []
        for tag in _values(getattr(query, "tags", ())):
            text = str(tag).strip()
            if text:
                tag_patterns.append(f"% {_escape_like(text)} %")
        if tag_patterns:
            # 同一字段内的多个标签取并集；不同字段之间取交集。
            clauses.append("(" + " OR ".join(_TAG_MATCH for _ in tag_patterns) + ")")
            params.extend(tag_patterns)

        for attr, kind in (
            ("attack_ids", "attack"),
            ("cwe_ids", "cwe"),
            ("cve_ids", "cve"),
            ("osv_ids", "osv"),
        ):
            id_patterns: list[str] = []
            for value in _values(getattr(query, attr, ())):
                normalized = _query_id(kind, value)
                if normalized:
                    id_patterns.append(f"% {_escape_like(normalized)} %")
            if id_patterns:
                clauses.append("(" + " OR ".join(_ID_MATCH for _ in id_patterns) + ")")
                params.extend(id_patterns)

        return clauses, params

    def _compose(
        self,
        filters: list[str],
        filter_params: list[Any],
        text_clause: str,
        text_params: list[Any],
        limit: int,
        use_fts: bool,
    ) -> tuple[str, list[Any]]:
        """拼装 SELECT。子句结构由代码控制，值全部参数化。"""
        if use_fts:
            # bm25() 越小越相关；先按相关性排，再用状态和置信度打破平局。
            select = (
                "SELECT n.*, bm25(nodes_fts) AS _rank FROM nodes n "
                "JOIN nodes_fts f ON f.id = n.id"
            )
            order = (
                f"ORDER BY _rank ASC, {_STATUS_ORDER}, "
                "n.confidence DESC, n.updated_at DESC, n.id ASC"
            )
        else:
            select = "SELECT n.* FROM nodes n"
            order = _ORDER_BY
        where = list(filters)
        if text_clause:
            where.append(text_clause)
        where_sql = " AND ".join(where) if where else "1=1"
        sql = f"{select} WHERE {where_sql} {order} LIMIT ?"
        return sql, list(filter_params) + list(text_params) + [limit]

    def _like_clause(self, text: str) -> tuple[str, list[Any]]:
        """LIKE 回退条件，覆盖标题、摘要、正文、标签与编号。"""
        pattern = f"%{_escape_like(text)}%"
        clause = (
            "(n.title LIKE ? ESCAPE '\\' OR n.summary LIKE ? ESCAPE '\\' "
            "OR n.body LIKE ? ESCAPE '\\' OR n.tags_text LIKE ? ESCAPE '\\' "
            "OR n.ids_text LIKE ? ESCAPE '\\')"
        )
        return clause, [pattern] * 5

    def search(self, query: Any, limit: int | None = None) -> list[Node]:
        """按硬过滤 + 全文检索返回节点列表。"""
        value = getattr(query, "limit", 10) if limit is None else limit
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = 10
        limit_value = max(0, min(value, _MAX_LIMIT))
        if limit_value == 0:
            return []

        filters, filter_params = self._filters(query)
        text = str(getattr(query, "text", "") or "").strip()
        rows: list[sqlite3.Row] | None = None

        if text:
            tokens = _fts_tokens(text)
            use_fts = bool(tokens) and bool(self._fts)
            if use_fts and self._fts == "trigram":
                use_fts = max(len(token) for token in tokens) >= 3
            if use_fts:
                sql, args = self._compose(
                    filters,
                    filter_params,
                    "nodes_fts MATCH ?",
                    [_fts_expression(tokens)],
                    limit_value,
                    use_fts=True,
                )
                try:
                    rows = self._conn.execute(sql, args).fetchall()
                except sqlite3.OperationalError:
                    rows = None
            if rows is None:
                clause, text_params = self._like_clause(text)
                sql, args = self._compose(
                    filters, filter_params, clause, text_params, limit_value, use_fts=False
                )
                rows = self._conn.execute(sql, args).fetchall()
        else:
            sql, args = self._compose(filters, filter_params, "", [], limit_value, use_fts=False)
            rows = self._conn.execute(sql, args).fetchall()

        return [_row_to_node(row) for row in rows]

    def get(self, node_id: str) -> Node | None:
        """按 id 读取单个节点。"""
        row = self._conn.execute("SELECT * FROM nodes WHERE id = ?", (str(node_id),)).fetchone()
        return _row_to_node(row) if row is not None else None

    def edges_from(self, node_id: str, relation: str | None = None) -> list[Edge]:
        """读取从某节点出发的边。"""
        if relation is None:
            rows = self._conn.execute(
                "SELECT * FROM edges WHERE src = ? ORDER BY relation ASC, dst ASC",
                (str(node_id),),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM edges WHERE src = ? AND relation = ? ORDER BY dst ASC",
                (str(node_id), str(relation)),
            ).fetchall()
        return [_row_to_edge(row) for row in rows]

    def iter_nodes(self) -> Iterator[Node]:
        """按 id 顺序遍历全部节点。"""
        cursor = self._conn.execute("SELECT * FROM nodes ORDER BY id ASC")
        for row in cursor:
            yield _row_to_node(row)

    # ---------- 统计 ----------

    def _group_count(self, column: str) -> dict[str, int]:
        """按固定列分组计数。column 只能来自内部常量。"""
        rows = self._conn.execute(
            f"SELECT {column} AS key, COUNT(*) AS total FROM nodes "
            f"GROUP BY {column} ORDER BY {column} ASC"
        ).fetchall()
        return {str(row["key"]): int(row["total"]) for row in rows}

    def stats(self) -> dict[str, Any]:
        """节点数、边数与按 type/domain/status 的分布。"""
        node_count = int(self._conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
        edge_count = int(self._conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
        return {
            "nodes": node_count,
            "edges": edge_count,
            "node_count": node_count,
            "edge_count": edge_count,
            "by_type": self._group_count("type"),
            "by_domain": self._group_count("domain"),
            "by_status": self._group_count("status"),
        }

    def build_meta(self) -> dict[str, str]:
        """读取构建元信息。"""
        rows = self._conn.execute("SELECT key, value FROM meta ORDER BY key ASC").fetchall()
        return {str(row["key"]): str(row["value"]) for row in rows}

    # ---------- 生命周期 ----------

    def close(self) -> None:
        """关闭连接，可重复调用。"""
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def __enter__(self) -> "KnowledgeStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


__all__ = ["DEFAULT_INDEX", "KnowledgeStore"]
