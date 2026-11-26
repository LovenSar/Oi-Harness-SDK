"""SQLite FTS5 store for the local four-category knowledge base."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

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
    bytes INTEGER NOT NULL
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


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def create(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA)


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
    con.execute(
        "INSERT OR REPLACE INTO docs(id,path,category,subcategory,title,source,tags,status,confidence,bytes) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (doc["id"], doc["path"], doc["category"], doc["subcategory"], doc["title"],
         doc["source"], json.dumps(doc.get("tags", []), ensure_ascii=False),
         doc.get("status", "raw"), float(doc.get("confidence", 0.5)),
         int(doc.get("bytes", 0))))
    for chunk in chunk_text(doc["text"]):
        con.execute(
            "INSERT INTO chunks(doc_id,category,subcategory,title,text) VALUES (?,?,?,?,?)",
            (doc["id"], doc["category"], doc["subcategory"], doc["title"], chunk))


def finalize(con: sqlite3.Connection) -> None:
    con.commit()
    con.execute("PRAGMA optimize")
    con.commit()


STOPWORDS = {"the", "and", "for", "with", "from", "into", "after", "before",
             "detect", "detection", "intrusion", "using", "use", "about", "how",
             "to", "of", "in", "on", "a", "an"}


def normalize_query(query: str) -> str:
    terms = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:/{}-]*|[一-鿿]{2,}", query or "")
    safe = []
    for term in terms:
        term = term.replace('"', "").strip()
        if len(term) >= 2 and term not in safe:
            safe.append(term)
    filtered = [term for term in safe if term.lower() not in STOPWORDS]
    safe = filtered or safe
    return " OR ".join(f'"{term}"' for term in safe)


def search(con: sqlite3.Connection, query: str, category: str | None = None,
           limit: int = 5) -> list[dict]:
    match = normalize_query(query)
    rows: list[sqlite3.Row] = []
    if match:
        sql = ("SELECT doc_id, category, subcategory, title, "
               "snippet(chunks,4,'<<','>>',' … ',24) AS snippet, bm25(chunks) AS score "
               "FROM chunks WHERE chunks MATCH ?")
        params: list = [match]
        if category:
            sql += " AND category = ?"
            params.append(category)
        sql += " ORDER BY score LIMIT ?"
        params.append(max(limit * 4, 20))
        rows = con.execute(sql, params).fetchall()
    if len(rows) < limit:
        like_sql = ("SELECT doc_id, category, subcategory, title, "
                    "substr(text,1,360) AS snippet, 0.0 AS score "
                    "FROM chunks WHERE text LIKE ?")
        like_params: list = [f"%{query.strip()}%"]
        if category:
            like_sql += " AND category = ?"
            like_params.append(category)
        like_sql += " LIMIT ?"
        like_params.append(max(limit * 4, 20))
        try:
            rows += con.execute(like_sql, like_params).fetchall()
        except sqlite3.Error:
            pass
    best: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        item["tags"] = json.loads(con.execute(
            "SELECT tags FROM docs WHERE id=?", (item["doc_id"],)).fetchone()["tags"])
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
