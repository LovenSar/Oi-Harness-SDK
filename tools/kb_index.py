"""SQLite FTS5 store for the local four-category knowledge base."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Iterable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
SOURCE_ROOT = _REPO_ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from oi_core.storage.sqlite_util import open_sqlite  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    tags TEXT NOT NULL,
    status TEXT NOT NULL,
    confidence REAL NOT NULL,
    bytes INTEGER NOT NULL,
    scope TEXT NOT NULL DEFAULT 'general',
    case_id TEXT NOT NULL DEFAULT ''
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks USING fts5(
    doc_id UNINDEXED,
    category UNINDEXED,
    subcategory UNINDEXED,
    title,
    text,
    tokenize='trigram'
);
"""

STOPWORDS = {"the", "and", "for", "with", "from", "into", "after", "before",
             "detect", "detection", "intrusion", "using", "use", "about", "how",
             "to", "of", "in", "on", "a", "an"}

SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("反序列化", "deserialization", "pickle", "marshal", "unserialize"),
    ("越权", "水平越权", "垂直越权", "idor", "broken access control", "privilege", "bola"),
    ("模板注入", "ssti", "jinja2", "template injection"),
    ("命令注入", "远程代码执行", "rce", "command injection"),
    ("路径穿越", "目录穿越", "任意文件读取", "path traversal", "lfi"),
    ("ssrf", "服务端请求伪造", "server-side request forgery"),
    ("sqli", "sql注入", "sql 注入", "sql injection", "union select"),
    ("xss", "跨站脚本", "cross-site scripting"),
    ("堆溢出", "heap", "uaf", "fastbin", "tcache"),
    ("格式化字符串", "format string"),
    ("栈溢出", "stack overflow", "rop", "ret2libc"),
    ("xxe", "xml external entity", "实体注入"),
    ("jwt", "json web token", "alg none", "jwks"),
    ("race condition", "条件竞争", "toctou", "concurrency"),
    ("文件上传", "file upload", "webshell"),
    ("原型链污染", "prototype pollution"),
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_SEG_RE = re.compile(r"^[\u4e00-\u9fff]{2,}$")


def connect(path: Path) -> sqlite3.Connection:
    """Open or create the SQLite knowledge index using shared storage factory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    return open_sqlite(path, wal=False)


def _doc_columns(con: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in con.execute("PRAGMA table_info(docs)")}


def create(con: sqlite3.Connection) -> None:
    """Create tables and migrate older ``docs`` schemas missing scope/case_id."""
    con.executescript(SCHEMA)
    cols = _doc_columns(con)
    if "scope" not in cols:
        con.execute("ALTER TABLE docs ADD COLUMN scope TEXT NOT NULL DEFAULT 'general'")
    if "case_id" not in cols:
        con.execute("ALTER TABLE docs ADD COLUMN case_id TEXT NOT NULL DEFAULT ''")


def chunk_text(text: str, max_chars: int = 1200, min_chars: int = 40) -> list[str]:
    """Paragraph chunks with a hard cap; long paragraphs split on lines."""
    pieces: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text or ""):
        paragraph = paragraph.strip()
        while len(paragraph) > max_chars:
            cut = paragraph.rfind("\n", 0, max_chars)
            if cut < max_chars // 2:
                cut = max_chars
            piece, paragraph = paragraph[:cut].strip(), paragraph[cut:].strip()
            if piece:
                pieces.append(piece)
        if paragraph:
            pieces.append(paragraph)
    chunks, current = [], ""
    for piece in pieces:
        if current and len(current) + len(piece) + 2 > max_chars:
            if len(current) >= min_chars:
                chunks.append(current)
            current = piece
        else:
            current = (current + "\n\n" + piece).strip() if current else piece
    if len(current) >= min_chars:
        chunks.append(current)
    elif chunks and current:
        chunks[-1] = chunks[-1] + "\n\n" + current
    if not chunks and (text or "").strip():
        chunks = [(text or "").strip()[:max_chars]]
    return chunks


def insert_doc(con: sqlite3.Connection, doc: dict) -> None:
    """Insert or replace a document and its FTS5 chunks."""
    cols = _doc_columns(con)
    tags_json = json.dumps(doc.get("tags", []), ensure_ascii=False)
    status = doc.get("status", "raw")
    confidence = float(doc.get("confidence", 0.5))
    size_bytes = int(doc.get("bytes", 0))
    if "scope" in cols and "case_id" in cols:
        con.execute(
            "INSERT OR REPLACE INTO docs"
            "(id,path,category,subcategory,title,source,tags,status,confidence,bytes,scope,case_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc["id"], doc["path"], doc["category"], doc["subcategory"], doc["title"],
             doc["source"], tags_json, status, confidence, size_bytes,
             str(doc.get("scope") or "general"), str(doc.get("case_id") or "")),
        )
    else:
        con.execute(
            "INSERT OR REPLACE INTO docs"
            "(id,path,category,subcategory,title,source,tags,status,confidence,bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (doc["id"], doc["path"], doc["category"], doc["subcategory"], doc["title"],
             doc["source"], tags_json, status, confidence, size_bytes),
        )
    for chunk in chunk_text(doc["text"]):
        con.execute(
            "INSERT INTO chunks(doc_id,category,subcategory,title,text) VALUES (?,?,?,?,?)",
            (doc["id"], doc["category"], doc["subcategory"], doc["title"], chunk),
        )


def finalize(con: sqlite3.Connection) -> None:
    con.commit()
    con.execute("PRAGMA optimize")
    con.commit()


def _extract_terms(query: str) -> list[str]:
    terms = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:/{}-]*|[\u4e00-\u9fff]{2,}", query or "")
    safe: list[str] = []
    for term in terms:
        cleaned = term.replace('"', "").strip()
        if len(cleaned) >= 2 and cleaned not in safe:
            safe.append(cleaned)
    filtered = [term for term in safe if term.lower() not in STOPWORDS]
    return filtered or safe


def normalize_query(query: str, *, expand_synonyms: bool = True) -> str:
    """Build an FTS5 OR match query with optional CJK n-grams and bilingual synonyms."""
    safe = _extract_terms(query)
    if not expand_synonyms:
        return " OR ".join(f'"{term}"' for term in safe)

    expanded: list[str] = []
    seen_lower: set[str] = set()

    def add_term(term: str) -> None:
        cleaned = term.replace('"', "").strip()
        low = cleaned.lower()
        if len(cleaned) >= 2 and low not in seen_lower:
            seen_lower.add(low)
            expanded.append(cleaned)

    for term in safe:
        add_term(term)
        if _CJK_SEG_RE.match(term) and len(term) >= 3:
            capped = term[:16]
            for i in range(len(capped) - 1):
                add_term(capped[i:i + 2])
            for i in range(len(capped) - 2):
                add_term(capped[i:i + 3])

    lowered_query = (query or "").lower()
    lowered_terms = {t.lower() for t in safe}
    for group in SYNONYM_GROUPS:
        matched = False
        for trigger in group:
            if _CJK_RE.search(trigger):
                if trigger in lowered_query:
                    matched = True
                    break
            elif " " in trigger:
                if re.search(r"\b" + re.escape(trigger) + r"\b", lowered_query):
                    matched = True
                    break
            elif trigger in lowered_terms:
                matched = True
                break
        if matched:
            for candidate in group:
                add_term(candidate)

    return " OR ".join(f'"{term}"' for term in expanded)


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_excluded(exclude_case_ids: Iterable[str] | str | None) -> list[str]:
    if not exclude_case_ids:
        return []
    raw_items = (re.split(r"[\s,;]+", exclude_case_ids)
                 if isinstance(exclude_case_ids, str) else exclude_case_ids)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        cid = str(item or "").strip()
        if cid and cid.lower() not in seen:
            seen.add(cid.lower())
            out.append(cid)
    return out


def _append_doc_filters(
    clauses: list[str],
    params: list,
    *,
    category: str | None,
    scope: str | None,
    case_id: str | None,
    excluded: list[str],
    has_scope: bool,
    has_case_id: bool,
) -> None:
    if category:
        clauses.append("chunks.category = ?")
        params.append(category)
    if scope:
        clauses.append("d.scope = ?" if has_scope else "'general' = ?")
        params.append(scope)
    if case_id:
        if has_case_id:
            clauses.append("LOWER(d.case_id) = LOWER(?)")
            params.append(case_id)
        else:
            esc = _like_escape(case_id.lower())
            clauses.append(
                "(LOWER(chunks.doc_id) LIKE ? ESCAPE '\\' OR LOWER(d.path) LIKE ? ESCAPE '\\')"
            )
            params.extend([f"%/{esc}", f"%{esc}%"])
    for ex_id in excluded:
        ex_low = ex_id.lower()
        esc = _like_escape(ex_low)
        if has_case_id:
            clauses.append("LOWER(d.case_id) != ?")
            params.append(ex_low)
        clauses.append("LOWER(chunks.doc_id) NOT LIKE ? ESCAPE '\\'")
        params.append(f"%{esc}%")
        clauses.append("LOWER(d.path) NOT LIKE ? ESCAPE '\\'")
        params.append(f"%{esc}%")


def search(
    con: sqlite3.Connection,
    query: str,
    category: str | None = None,
    limit: int = 5,
    *,
    scope: str | None = None,
    case_id: str | None = None,
    exclude_case_ids: Iterable[str] | str | None = None,
    lexical_only: bool = False,
) -> list[dict]:
    """Search indexed chunks via FTS5 BM25 + LIKE fallback with anti-leak filtering."""
    match = normalize_query(query, expand_synonyms=not lexical_only)
    cols = _doc_columns(con)
    has_scope = "scope" in cols
    has_case_id = "case_id" in cols
    scope_expr = "d.scope" if has_scope else "'general' AS scope"
    case_expr = "d.case_id" if has_case_id else "'' AS case_id"
    excluded = _normalize_excluded([
        *_normalize_excluded(os.environ.get("OI_KB_EXCLUDE_CASE_IDS", "")),
        *_normalize_excluded(exclude_case_ids),
    ])

    rows: list[sqlite3.Row] = []
    if match:
        clauses = ["chunks MATCH ?"]
        params: list = [match]
        _append_doc_filters(
            clauses, params,
            category=category, scope=scope, case_id=case_id,
            excluded=excluded, has_scope=has_scope, has_case_id=has_case_id,
        )
        sql = (
            f"SELECT chunks.doc_id, chunks.category, chunks.subcategory, chunks.title, "
            f"snippet(chunks,4,'<<','>>',' … ',24) AS snippet, bm25(chunks) AS score, "
            f"d.tags, d.path, {scope_expr}, {case_expr} "
            f"FROM chunks JOIN docs d ON d.id = chunks.doc_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY score LIMIT ?"
        )
        params.append(max(limit * 4, 20))
        rows = con.execute(sql, params).fetchall()

    if len(rows) < limit and (query or "").strip():
        q_clean = query.strip()
        like_patterns = [f"%{_like_escape(q_clean)}%"]
        if not lexical_only:
            for term in _extract_terms(q_clean):
                if _CJK_SEG_RE.match(term) and len(term) == 2:
                    pat = f"%{_like_escape(term)}%"
                    if pat not in like_patterns:
                        like_patterns.append(pat)
        or_parts = []
        like_params: list = []
        for pat in like_patterns:
            or_parts.append("chunks.text LIKE ? ESCAPE '\\' OR chunks.title LIKE ? ESCAPE '\\'")
            like_params.extend([pat, pat])
        like_clauses = [f"({' OR '.join(or_parts)})"]
        _append_doc_filters(
            like_clauses, like_params,
            category=category, scope=scope, case_id=case_id,
            excluded=excluded, has_scope=has_scope, has_case_id=has_case_id,
        )
        like_sql = (
            f"SELECT chunks.doc_id, chunks.category, chunks.subcategory, chunks.title, "
            f"substr(chunks.text,1,360) AS snippet, 0.0 AS score, "
            f"d.tags, d.path, {scope_expr}, {case_expr} "
            f"FROM chunks JOIN docs d ON d.id = chunks.doc_id "
            f"WHERE {' AND '.join(like_clauses)} LIMIT ?"
        )
        like_params.append(max(limit * 4, 20))
        try:
            rows += con.execute(like_sql, like_params).fetchall()
        except sqlite3.Error:
            pass

    best: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        raw_tags = item.get("tags", "[]")
        if isinstance(raw_tags, str):
            try:
                item["tags"] = json.loads(raw_tags)
            except ValueError:
                item["tags"] = [raw_tags] if raw_tags else []
        if item["doc_id"] not in best or item["score"] < best[item["doc_id"]]["score"]:
            best[item["doc_id"]] = item
    return sorted(best.values(), key=lambda item: item["score"])[:limit]


def read_doc(con: sqlite3.Connection, doc_id: str, max_chars: int = 24000,
             root: str | None = None) -> dict | None:
    row = con.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
    if not row:
        return None
    item = dict(row)
    item["tags"] = json.loads(item["tags"])
    path = Path(row["path"])
    if not path.is_absolute():
        path = Path(root or os.environ.get("KB_ROOT", ".")) / path
    try:
        item["text"] = path.read_text(encoding="utf-8", errors="replace")[:max_chars]
    except OSError as exc:
        item["text"] = f"(unreadable: {exc})"
    return item


def stats(con: sqlite3.Connection) -> dict:
    docs = con.execute("SELECT category, COUNT(*) AS n FROM docs GROUP BY category").fetchall()
    chunks = con.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
    return {"docs": {row["category"]: row["n"] for row in docs},
            "chunks": chunks,
            "db_bytes": Path(con.execute("PRAGMA database_list").fetchone()["file"]).stat().st_size
            if con.execute("PRAGMA database_list").fetchone()["file"] else 0}
