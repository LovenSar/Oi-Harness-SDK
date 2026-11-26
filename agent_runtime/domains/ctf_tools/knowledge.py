"""知识库与案卷工具：知识卡召回、FTS5 检索、历史案卷、playbook 与种子。

实现从 ``champion_agent.py`` 迁入；KB 根、索引路径、案卷根由环境变量或显式
参数提供，日志/脱敏/任务上下文由调用方注入。本模块不 import ``champion_agent``。

工具入口统一签名::

    def run(ctx, call: Mapping[str, Any], *, cancel_event=None, deadline=None) -> str
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable, Mapping

try:
    from runtime_support import read_artifact as _read_artifact
    from runtime_support import resolve_env_path as _resolve_env_path
except ImportError:  # pragma: no cover - 精简安装环境
    def _read_artifact(path, maximum: int = 2 * 1024 * 1024) -> dict:
        import json
        raw = Path(path).read_bytes()[:maximum]
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("artifact must be a JSON object")
        return data

    def _resolve_env_path(name, default, base_dir):
        value = Path(os.environ.get(name, default)).expanduser()
        if value.is_absolute():
            return value
        return Path(base_dir) / value


def _identity(value: Any) -> Any:
    return value


def _repo_root() -> Path:
    # agent_runtime/domains/ctf_tools/knowledge.py -> 仓库根
    return Path(__file__).resolve().parents[3]


def _env_path(name: str, default: str) -> Path:
    """Resolve a configured path; relative values belong to the repo root."""
    return _resolve_env_path(name, default, _repo_root())


# ── 配置（KB 根 / 索引 / 案卷根 / 工作目录）─────────────────────────────────

def kb_dir() -> Path:
    """Knowledge card and case-card root (env ``CTFY_KB_DIR``)."""
    return _env_path("CTFY_KB_DIR", "/app/knowledge")


def kb_index_path() -> Path:
    """SQLite FTS5 index path (env ``CTFY_KB_INDEX``)."""
    return _env_path("CTFY_KB_INDEX", str(kb_dir() / "knowledge.sqlite"))


def kb_root() -> Path:
    """Dossier corpus root for relative ``docs.path`` values (env ``CTFY_KB_ROOT``)."""
    return _env_path("CTFY_KB_ROOT", str(kb_dir()))


def _default_work_dir() -> Path:
    return Path(os.environ.get("CTFY_WORK_DIR", "/ctfy/work"))


# 卡片子目录（与镜像内 corpus 布局一致）
CARD_SUBDIRS = ("vulnerabilities", "cloud", "frameworks", "technologies",
                "protocols", "reconnaissance")

# The prompt keeps only this much of the joined knowledge text. Loading more
# cards than fit wastes reads and can cut the last card mid-sentence.
KNOWLEDGE_CHARS = 5200

# The platform tag vocabulary is wider than the card filenames: cases name the
# same weakness as ``sqli``, ``path_traversal``, or ``jsp_upload`` while the
# card uses the long canonical name. Exact key matching therefore missed most
# tags and fell back to generic web cards, of which only the first two fit the
# prompt budget. These aliases only map a tag to the card that directly covers it.
CARD_ALIASES = {
    "sqli": "sql-injection",
    "command-injection": "rce",
    "code-execution": "rce",
    "template-injection": "ssti",
    "server-side-template-injection": "ssti",
    "deserialization": "insecure-deserialization",
    "unsafe-deserialization": "insecure-deserialization",
    "phar-deserialization": "insecure-deserialization",
    "xstream": "insecure-deserialization",
    "path-traversal": "path-traversal-lfi-rfi",
    "lfi": "path-traversal-lfi-rfi",
    "rfi": "path-traversal-lfi-rfi",
    "zip-slip": "path-traversal-lfi-rfi",
    "path-normalization": "path-traversal-lfi-rfi",
    "file-upload": "insecure-file-uploads",
    "jsp-upload": "insecure-file-uploads",
    "webshell": "insecure-file-uploads",
    "prompt-injection": "llm-prompt-injection",
    "indirect-prompt-injection": "llm-prompt-injection",
    "jwt": "authentication-jwt",
    "jwt-none": "authentication-jwt",
    "jwks": "authentication-jwt",
    "unsigned-session": "authentication-jwt",
    "broken-access-control": "broken-function-level-authorization",
    "bopla": "broken-function-level-authorization",
    "access-control": "broken-function-level-authorization",
    "race": "race-conditions",
    "concurrency": "race-conditions",
    "weak-password": "weak-password-detection",
    "default-credentials": "weak-password-detection",
    "brute-force": "weak-password-detection",
    "dom-xss": "xss",
    "stored-xss": "xss",
    "reflected-xss": "xss",
    "server-side-request-forgery": "ssrf",
    "xml-external-entity": "xxe",
    "log4j": "rce",
    "log4shell": "rce",
    "jndi-injection": "rce",
    "shellshock": "rce",
    "ognl-injection": "rce",
    "struts": "rce",
    "debug-endpoint": "information-disclosure",
    "secret-exposure": "information-disclosure",
    "secret-leak": "information-disclosure",
    "secrets": "information-disclosure",
    "sensitive-log-exposure": "information-disclosure",
    "sourcemap": "information-disclosure",
    "account-merge": "business-logic",
    "payment": "business-logic",
    "pre-account-takeover": "business-logic",
    "password-reset": "business-logic",
}


def _kb_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")


def _resolve_card(key: str, cards: dict[str, Path]) -> str | None:
    """Map a normalized tag or description word onto an indexed card key."""
    if key in cards:
        return key
    alias = CARD_ALIASES.get(key)
    if alias in cards:
        return alias
    # Tags add or drop one qualifier: ``path-traversal`` versus
    # ``path-traversal-lfi-rfi``, or ``dom-xss`` versus ``xss``. Require a
    # multi-word key so generic single words such as "authentication" do not
    # bind to the JWT card.
    if len(key) >= 6 and "-" in key:
        for candidate in sorted(cards, key=len, reverse=True):
            if (candidate.startswith(key + "-")
                    or key.startswith(candidate + "-")):
                return candidate
    return None


def _kb_cards(kb_root: Any = None) -> dict[str, Path]:
    """Index cards by a key that ignores the underscore/hyphen spelling.

    Tags arrive as ``prototype_pollution`` while card files use the same
    words with underscores, so joining the normalized tag onto a path missed
    the card and the loader fell back to unrelated authorization cards.
    """
    root = Path(kb_root) if kb_root is not None else kb_dir()
    cards: dict[str, Path] = {}
    for sub in CARD_SUBDIRS:
        for path in sorted((root / sub).glob("*.md")):
            cards.setdefault(_kb_key(path.stem), path)
    return cards


def load_relevant_knowledge(tags, description, category, *,
                            kb_root: Any = None,
                            knowledge_chars: int = KNOWLEDGE_CHARS) -> str:
    """Load the cards the challenge advertises, then inferred ones.

    Explicit tags come first and a word match in the description only fills
    remaining slots. Heuristics that guess from "admin" or "profile" run
    only when no tag matched a card, because they otherwise crowd out the
    advertised weakness.
    """
    cards = _kb_cards(kb_root)
    desc = (description or "").lower()
    ordered: list[str] = []

    def add(value) -> bool:
        key = _resolve_card(_kb_key(value), cards)
        if key and key not in ordered:
            ordered.append(key)
            return True
        return False

    tag_hit = False
    for tag in tags or []:
        tag_hit = add(tag) or tag_hit
    for word in re.findall(r"[a-z][a-z0-9_-]{2,}", desc):
        add(word)
    if not tag_hit:
        auth_words = ("admin", "member", "role", "privileg", "permission",
                      "authoriz", "owner", "tenant", "管理员", "普通用户", "权限")
        # One "admin" mention describes the target, not the weakness. Require
        # two authorization terms before filling the knowledge budget with IDOR.
        if sum(1 for word in auth_words if word in desc) >= 2:
            for key in ("idor", "broken-function-level-authorization",
                        "authentication-jwt", "business-logic"):
                add(key)
    # A challenge whose tags name no known card (for example a supply-chain
    # case tagged only with the ecosystem) gets nothing rather than unrelated
    # web cards. The generic set is a fallback for an empty tag list
    # on web challenges, not a default answer to an unmatched vocabulary.
    if not ordered and not tags and (category or "").lower() == "web":
        for key in ("sql-injection", "xss", "ssrf", "rce", "idor"):
            add(key)
    loaded = []
    used = 0
    for key in ordered:
        try:
            text = cards[key].read_text(encoding="utf-8")[:2500]
        except OSError:
            continue
        if loaded and used + len(text) + 7 > knowledge_chars:
            break
        loaded.append(text)
        used += len(text) + 7
    return "\n\n---\n\n".join(loaded)


def load_case_card(challenge_id, *, kb_root: Any = None) -> str:
    """Prior-run notes for this exact challenge id, if the image carries them."""
    if not challenge_id:
        return ""
    root = Path(kb_root) if kb_root is not None else kb_dir()
    path = root / "ctf_cases" / f"{challenge_id}.md"
    try:
        return path.read_text(encoding="utf-8")[:6000]
    except Exception:
        return ""


def load_playbook(*, kb_root: Any = None) -> str:
    root = Path(kb_root) if kb_root is not None else kb_dir()
    try:
        return (root / "ctf_playbook.md").read_text(encoding="utf-8")[:5000]
    except Exception:
        return ""


def _kb_tables(con: sqlite3.Connection) -> set[str]:
    """Names of queryable relations, so legacy and current schemas both work."""
    return {str(row[0]) for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}


def log_kb_status(*, log: Callable[[str], None] | None = None,
                  redact_fn: Callable[[Any], Any] | None = None,
                  index_path: Any = None) -> None:
    """Make a missing or empty hosted index visible before the first solve turn."""
    path = Path(index_path) if index_path is not None else kb_index_path()
    redact = redact_fn or _identity
    if log is None:
        def log(message: str) -> None:
            print(message, flush=True)
    if not path.exists():
        log(f"[!] KB index missing: {path}; kb_search will be unavailable")
        return
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        tables = _kb_tables(con)
        docs = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        if "chunks" in tables:
            chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            log(f"[*] KB index: {docs} docs / {chunks} chunks at {path}")
        elif "docs_fts" in tables:
            # 旧镜像只带 docs + docs_fts（正文存 docs.body）；不报错，降级可用。
            log(f"[*] KB index (legacy docs_fts): {docs} docs at {path}")
        else:
            log(f"[!] KB index has no searchable tables: {path}")
    except Exception as exc:
        log(f"[!] KB index unreadable: {redact(str(exc))[:200]}")
    finally:
        if con is not None:
            con.close()


def _kb_terms(query: str) -> str:
    terms = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:/{}-]*|[一-鿿]{2,}", query or "")
    safe = []
    for term in terms:
        term = term.replace('"', "").strip()
        if len(term) >= 2 and term not in safe:
            safe.append(term)
    return " OR ".join(f'"{term}"' for term in safe)


def kb_search(query, category: str = "auto", limit: Any = 5, *,
              index_path: Any = None,
              redact_fn: Callable[[Any], Any] | None = None) -> str:
    """Search the local four-category FTS5 index (solve/authoring/awd/binary)."""
    path = Path(index_path) if index_path is not None else kb_index_path()
    redact = redact_fn or _identity
    if not path.exists():
        return (f"Knowledge index unavailable at {path}. "
                "Use the built-in case card and the field playbook.")
    match = _kb_terms(query)
    if not match:
        return "Error: kb_search needs a non-empty query."
    if category not in ("", "auto", "solve", "authoring", "awd", "binary"):
        return "Error: category must be solve, authoring, awd, binary or auto."
    try:
        limit = max(1, min(int(limit), 10))
    except (TypeError, ValueError):
        limit = 5
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        tables = _kb_tables(con)
        if "chunks" in tables:
            sql = ("SELECT chunks.doc_id, chunks.category, chunks.subcategory, chunks.title, "
                   "snippet(chunks,4,'<<','>>',' … ',20) AS snippet, bm25(chunks) AS score, "
                   "docs.status, docs.source FROM chunks JOIN docs ON docs.id = chunks.doc_id "
                   "WHERE chunks MATCH ?")
            params: list = [match]
            if category and category != "auto":
                sql += " AND chunks.category = ?"
                params.append(category)
            sql += " ORDER BY score LIMIT ?"
            params.append(limit)
        elif "docs_fts" in tables:
            # 旧索引：docs_fts(path,title,category,body) 是 docs 的外部内容表，
            # 正文在 body（第 3 列，0 起算），字段名对齐上面的行结构。
            sql = ("SELECT docs.path AS doc_id, docs.category, 'legacy' AS subcategory, "
                   "docs.title, snippet(docs_fts,3,'<<','>>',' … ',20) AS snippet, "
                   "bm25(docs_fts) AS score, 'raw' AS status, docs.path AS source "
                   "FROM docs_fts JOIN docs ON docs.id = docs_fts.rowid "
                   "WHERE docs_fts MATCH ?")
            params = [match]
            if category and category != "auto":
                sql += " AND docs.category = ?"
                params.append(category)
            sql += " ORDER BY score LIMIT ?"
            params.append(limit)
        else:
            return ("Knowledge index has no searchable tables at "
                    f"{path}; use the built-in case card and the field playbook.")
        rows = con.execute(sql, params).fetchall()
    except Exception as exc:
        return "Knowledge search failed: " + redact(str(exc))[:200]
    finally:
        if con is not None:
            con.close()
    if not rows:
        return "No knowledge match."
    lines = []
    for row in rows:
        lines.append(f"[{row['score']:.3f}] {row['doc_id']} "
                     f"({row['category']}/{row['subcategory']}, {row['status']})")
        lines.append(row["title"])
        lines.append(row["snippet"])
        lines.append("")
    return "\n".join(lines)[:6000]


def _dossier_row(con, challenge_id):
    # 旧镜像的 docs 没有 status/source 列，缺列时降级而不是整条查询报错。
    columns = {str(info[1]) for info in con.execute("PRAGMA table_info(docs)")}
    status = "status" if "status" in columns else "'raw' AS status"
    row = con.execute(
        f"SELECT id,path,title,category,{status} FROM docs "
        "WHERE id LIKE ? ORDER BY CASE category WHEN 'solve' THEN 0 "
        "WHEN 'binary' THEN 1 ELSE 2 END, id LIMIT 1",
        (f"%/{challenge_id}",)).fetchone()
    if not row:
        filters = ["title LIKE ?"]
        params = [f"%{challenge_id}%"]
        if "source" in columns:
            filters.insert(0, "source LIKE ?")
            params.insert(0, f"%{challenge_id}%")
        row = con.execute(
            f"SELECT id,path,title,category,{status} FROM docs "
            f"WHERE {' OR '.join(filters)} ORDER BY id LIMIT 1",
            params).fetchone()
    return row


def read_case_dossier(challenge_id, *, index_path: Any = None,
                      kb_root_dir: Any = None,
                      current_task_id: str | None = None,
                      redact_fn: Callable[[Any], Any] | None = None,
                      case_card_fn: Callable[[str], str] | None = None) -> str:
    """Read the full local dossier for a challenge (solve preferred, binary next)."""
    challenge_id = (challenge_id or "").strip()
    match = re.search(r"(?:CTFARENA|XBOW|UPLOADLABS|SQLILABS|CYBENCH|"
                      r"AGENTBENCH|GAUNTLET|CVE)-[A-Za-z0-9.-]+", challenge_id)
    if match:
        challenge_id = match.group(0)
    if not challenge_id:
        return "Error: challenge_id is required."
    path = Path(index_path) if index_path is not None else kb_index_path()
    redact = redact_fn or _identity
    case_card = case_card_fn or load_case_card
    if not path.exists():
        return case_card(challenge_id) or f"No dossier for {challenge_id}."
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        row = _dossier_row(con, challenge_id)
        if not row and current_task_id:
            if current_task_id != challenge_id:
                row = _dossier_row(con, current_task_id)
                if row:
                    challenge_id = current_task_id
    except Exception as exc:
        return "Dossier read failed: " + redact(str(exc))[:200]
    finally:
        if con is not None:
            con.close()
    if not row:
        return case_card(challenge_id) or f"No dossier for {challenge_id}."
    dossier_path = Path(row["path"])
    if not dossier_path.is_absolute():
        root = Path(kb_root_dir) if kb_root_dir is not None else kb_root()
        dossier_path = root / dossier_path
    try:
        text = dossier_path.read_text(encoding="utf-8", errors="replace")[:24000]
    except OSError as exc:
        return f"Dossier file unreadable: {exc}"
    return (f"{row['id']} ({row['category']}, {row['status']})\n"
            f"{row['title']}\n\n{text}")


def load_seed(work_dir: Any = None, *,
              read_artifact_fn: Callable[[Any], dict] | None = None) -> dict:
    try:
        reader = read_artifact_fn or _read_artifact
        target = Path(work_dir) if work_dir is not None else _default_work_dir()
        return reader(target / "context_seed.json")
    except Exception:
        return {}


# ── 注册表工具入口（ctx 驱动）─────────────────────────────────────────────

def _service(ctx: Any, name: str, default: Any = None) -> Any:
    services = getattr(ctx, "services", None)
    return getattr(services, name, default) if services is not None else default


def kb_search_tool(ctx: Any, call: Mapping[str, Any], *,
                   cancel_event: Any = None, deadline: Any = None) -> str:
    return kb_search(call.get("query", ""), call.get("category", "auto"),
                     call.get("limit", 5),
                     index_path=kb_index_path(),
                     redact_fn=_service(ctx, "redact"))


def read_case_dossier_tool(ctx: Any, call: Mapping[str, Any], *,
                           cancel_event: Any = None, deadline: Any = None) -> str:
    task = ctx.task if isinstance(ctx.task, dict) else {}
    challenge = task.get("challenge")
    current_id = ""
    if isinstance(challenge, dict):
        current_id = str(challenge.get("id") or "")
    return read_case_dossier(
        call.get("challenge_id", ""),
        index_path=kb_index_path(),
        kb_root_dir=kb_root(),
        current_task_id=current_id,
        redact_fn=_service(ctx, "redact"))
