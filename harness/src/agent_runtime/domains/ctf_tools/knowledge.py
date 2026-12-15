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

from oi_core.storage.sqlite_util import open_sqlite

try:
    from harness.tools.kb.kb_index import normalize_query as _kb_normalize_query
except ImportError:  # pragma: no cover - 精简安装环境
    _kb_normalize_query = None

try:
    from oi_core.storage.atomic import read_artifact as _read_artifact
    from oi_core.storage.atomic import resolve_env_path as _resolve_env_path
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
    source_root = Path(__file__).resolve().parents[3]
    # Source checkout nests this package under harness/src; the image flattens it.
    if source_root.name == "src" and source_root.parent.name == "harness":
        return source_root.parent.parent
    return source_root


def _env_path(name: str, default: str) -> Path:
    """Resolve a configured path; relative values belong to the repo root."""
    return _resolve_env_path(name, default, _repo_root())


# ── 配置（KB 根 / 索引 / 案卷根 / 工作目录）─────────────────────────────────

def kb_dir() -> Path:
    """Knowledge card and case-card root (env ``CTFY_KB_DIR``)."""
    configured = os.environ.get("CTFY_KB_DIR", "").strip()
    if configured:
        return _env_path("CTFY_KB_DIR", "/app/knowledge")
    app_default = Path("/app/knowledge")
    if app_default.is_dir():
        return app_default
    repo_default = _repo_root() / "harness" / "knowledge"
    if repo_default.is_dir():
        return repo_default
    return app_default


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
                            knowledge_chars: int = KNOWLEDGE_CHARS,
                            exclude_case_ids: Any = None) -> str:
    """Load the cards the challenge advertises, then inferred ones.

    Explicit tags come first and a word match in the description only fills
    remaining slots. Heuristics that guess from "admin" or "profile" run
    only when no tag matched a card, because they otherwise crowd out the
    advertised weakness.
    """
    cards = _kb_cards(kb_root)
    desc = (description or "").lower()
    ordered: list[str] = []

    raw_excl: list[str] = []
    for src in (exclude_case_ids, os.environ.get("OI_KB_EXCLUDE_CASE_IDS", "")):
        if not src:
            continue
        items = re.split(r"[\s,;]+", src) if isinstance(src, str) else list(src)
        raw_excl.extend(str(item).strip().lower() for item in items if str(item or "").strip())
    excluded_lower = set(raw_excl)

    def _parse_fm(raw: str) -> dict[str, Any]:
        m = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", raw, re.S)
        if not m:
            return {}
        meta: dict[str, Any] = {}
        list_key: str | None = None
        for line in m.group(1).splitlines():
            st = line.strip()
            if not st or st.startswith("#"):
                continue
            if st.startswith("- ") and list_key is not None:
                val = st[2:].strip().strip("\"'")
                if val:
                    meta.setdefault(list_key, []).append(val)
                continue
            list_key = None
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            k, v = k.strip().lower(), v.strip()
            if not k:
                continue
            if not v:
                meta[k] = []
                list_key = k
            elif v.startswith("[") and v.endswith("]"):
                meta[k] = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip()]
            elif k in {"aliases", "tags"}:
                meta[k] = [x.strip().strip("\"'") for x in v.split(",") if x.strip()]
            else:
                meta[k] = v.strip("\"'")
        return meta

    def _prioritize_sections(raw: str, max_chars: int = 2500) -> str:
        if len(raw) <= max_chars:
            return raw
        parts = re.split(r"(?m)(?=^##\s+)", raw)
        if len(parts) <= 1:
            return raw[:max_chars]
        preamble, sections = parts[0], parts[1:]
        priority = [s for s in sections
                    if re.match(r"^##\s+(?:Quick Probes|Key Vulnerabilities)\b", s, re.I)]
        if not priority:
            return raw[:max_chars]
        rest = [s for s in sections
                if not re.match(r"^##\s+(?:Quick Probes|Key Vulnerabilities)\b", s, re.I)]
        reordered = "".join([preamble, *priority, *rest])
        return reordered[:max_chars]

    card_texts: dict[str, str] = {}
    excluded_cards: set[str] = set()
    alias_to_cards: dict[str, list[str]] = {}
    card_aliases: dict[str, list[str]] = {}

    for key, path in cards.items():
        if path.stem.lower() in excluded_lower:
            excluded_cards.add(key)
            continue
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        card_texts[key] = raw_text
        fm = _parse_fm(raw_text)
        fm_case = str(fm.get("case_id") or "").strip().lower()
        if fm_case and fm_case in excluded_lower:
            excluded_cards.add(key)
            continue
        aliases = [str(x).strip() for x in (fm.get("aliases") or []) if str(x).strip()]
        fm_tags = [str(x).strip() for x in (fm.get("tags") or []) if str(x).strip()]
        if aliases:
            card_aliases[key] = aliases
        for item in aliases + fm_tags:
            for norm in (item.lower(), _kb_key(item)):
                if norm:
                    alias_to_cards.setdefault(norm, [])
                    if key not in alias_to_cards[norm]:
                        alias_to_cards[norm].append(key)

    def add(value) -> bool:
        raw_val = str(value or "").strip().lower()
        norm_val = _kb_key(value)
        key = _resolve_card(norm_val, cards)
        if key and key not in excluded_cards and key not in ordered:
            ordered.append(key)
            return True
        for lookup in (raw_val, norm_val):
            for candidate in alias_to_cards.get(lookup, ()):
                if candidate not in excluded_cards and candidate not in ordered:
                    ordered.append(candidate)
                    return True
        return False

    tag_hit = False
    for tag in tags or []:
        tag_hit = add(tag) or tag_hit
    for word in re.findall(r"[a-z][a-z0-9_-]{2,}", desc):
        add(word)
    if desc and card_aliases:
        alias_scores: list[tuple[int, str]] = []
        for key, aliases in card_aliases.items():
            if key in ordered or key in excluded_cards:
                continue
            hits = 0
            for alias in aliases:
                al = alias.lower()
                if re.search(r"[\u4e00-\u9fff]", al):
                    if len(al) >= 2 and al in desc:
                        hits += 1
                elif len(al) >= 3:
                    if (" " in al or "-" in al) and al in desc:
                        hits += 1
                    elif re.search(r"\b" + re.escape(al) + r"\b", desc):
                        hits += 1
            if hits:
                alias_scores.append((hits, key))
        for _score, key in sorted(alias_scores, key=lambda item: (-item[0], item[1])):
            if key not in ordered:
                ordered.append(key)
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
        if key in excluded_cards:
            continue
        raw_text = card_texts.get(key)
        if raw_text is None:
            try:
                raw_text = cards[key].read_text(encoding="utf-8")
            except OSError:
                continue
        text = _prioritize_sections(raw_text, 2500)
        if loaded and used + len(text) + 7 > knowledge_chars:
            break
        loaded.append(text)
        used += len(text) + 7
    return "\n\n---\n\n".join(loaded)


def load_case_card(challenge_id, *, kb_root: Any = None,
                   exclude_case_ids: Any = None) -> str:
    """Prior-run notes for this exact challenge id, if the image carries them."""
    if not challenge_id:
        return ""
    excl: set[str] = set()
    for src in (exclude_case_ids, os.environ.get("OI_KB_EXCLUDE_CASE_IDS", "")):
        if src:
            items = re.split(r"[\s,;]+", src) if isinstance(src, str) else list(src)
            excl.update(str(x).strip().lower() for x in items if str(x or "").strip())
    if str(challenge_id).strip().lower() in excl:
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
        con = open_sqlite(path, read_only=True)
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


def _kb_terms(query: str, *, expand_synonyms: bool = True) -> str:
    if _kb_normalize_query is not None:
        return _kb_normalize_query(query, expand_synonyms=expand_synonyms)
    terms = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:/{}-]*|[\u4e00-\u9fff]{2,}", query or "")
    safe: list[str] = []
    seen: set[str] = set()
    for term in terms:
        cleaned = term.replace('"', "").strip()
        if len(cleaned) >= 2 and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            safe.append(cleaned)
        if expand_synonyms and re.fullmatch(r"[\u4e00-\u9fff]{3,}", cleaned):
            capped = cleaned[:16]
            for n in (2, 3):
                for i in range(len(capped) - n + 1):
                    sub = capped[i:i + n]
                    if sub not in seen:
                        seen.add(sub)
                        safe.append(sub)
    return " OR ".join(f'"{term}"' for term in safe)


def kb_search(query, category: str = "auto", limit: Any = 5, *,
              index_path: Any = None,
              redact_fn: Callable[[Any], Any] | None = None,
              scope: str | None = None,
              case_id: str | None = None,
              exclude_case_ids: Any = None,
              lexical_only: bool = False) -> str:
    """Search the local four-category FTS5 index (solve/authoring/awd/binary)."""
    path = Path(index_path) if index_path is not None else kb_index_path()
    redact = redact_fn or _identity
    if not path.exists():
        return (f"Knowledge index unavailable at {path}. "
                "Use the built-in case card and the field playbook.")
    match = _kb_terms(query, expand_synonyms=not lexical_only)
    if not match:
        return "Error: kb_search needs a non-empty query."
    if category not in ("", "auto", "solve", "authoring", "awd", "binary"):
        return "Error: category must be solve, authoring, awd, binary or auto."
    try:
        limit = max(1, min(int(limit), 10))
    except (TypeError, ValueError):
        limit = 5

    excluded: list[str] = []
    seen_excl: set[str] = set()
    for src in (exclude_case_ids, os.environ.get("OI_KB_EXCLUDE_CASE_IDS", "")):
        if not src:
            continue
        items = re.split(r"[\s,;]+", src) if isinstance(src, str) else src
        for item in items:
            cid = str(item or "").strip()
            if cid and cid.lower() not in seen_excl:
                seen_excl.add(cid.lower())
                excluded.append(cid)

    def _esc(val: str) -> str:
        return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    con: sqlite3.Connection | None = None
    try:
        con = open_sqlite(path, read_only=True)
        tables = _kb_tables(con)
        if "chunks" in tables:
            doc_cols = {str(info[1]) for info in con.execute("PRAGMA table_info(docs)")}
            has_scope = "scope" in doc_cols
            has_case_id = "case_id" in doc_cols

            def _add_filters(clauses: list[str], params: list[Any]) -> None:
                if category and category != "auto":
                    clauses.append("chunks.category = ?")
                    params.append(category)
                if scope:
                    clauses.append("docs.scope = ?" if has_scope else "'general' = ?")
                    params.append(scope)
                if case_id:
                    if has_case_id:
                        clauses.append("LOWER(docs.case_id) = LOWER(?)")
                        params.append(case_id)
                    else:
                        esc = _esc(case_id.lower())
                        clauses.append(
                            "(LOWER(chunks.doc_id) LIKE ? ESCAPE '\\' "
                            "OR LOWER(docs.path) LIKE ? ESCAPE '\\')"
                        )
                        params.extend([f"%/{esc}", f"%{esc}%"])
                for ex_id in excluded:
                    ex_low = ex_id.lower()
                    esc = _esc(ex_low)
                    if has_case_id:
                        clauses.append("LOWER(docs.case_id) != ?")
                        params.append(ex_low)
                    clauses.append("LOWER(chunks.doc_id) NOT LIKE ? ESCAPE '\\'")
                    params.append(f"%{esc}%")
                    clauses.append("LOWER(docs.path) NOT LIKE ? ESCAPE '\\'")
                    params.append(f"%{esc}%")

            clauses = ["chunks MATCH ?"]
            params: list[Any] = [match]
            _add_filters(clauses, params)
            sql = (
                "SELECT chunks.doc_id, chunks.category, chunks.subcategory, chunks.title, "
                "snippet(chunks,4,'<<','>>',' … ',20) AS snippet, bm25(chunks) AS score, "
                "docs.status, docs.source FROM chunks JOIN docs ON docs.id = chunks.doc_id "
                f"WHERE {' AND '.join(clauses)} ORDER BY score LIMIT ?"
            )
            params.append(max(limit * 4, 20))
            rows = con.execute(sql, params).fetchall()
            if len(rows) < limit and (query or "").strip():
                q_pat = f"%{_esc(query.strip())}%"
                like_clauses = ["(chunks.text LIKE ? ESCAPE '\\' OR chunks.title LIKE ? ESCAPE '\\')"]
                like_params: list[Any] = [q_pat, q_pat]
                _add_filters(like_clauses, like_params)
                like_sql = (
                    "SELECT chunks.doc_id, chunks.category, chunks.subcategory, chunks.title, "
                    "substr(chunks.text,1,360) AS snippet, 0.0 AS score, "
                    "docs.status, docs.source FROM chunks JOIN docs ON docs.id = chunks.doc_id "
                    f"WHERE {' AND '.join(like_clauses)} LIMIT ?"
                )
                like_params.append(max(limit * 4, 20))
                try:
                    rows += con.execute(like_sql, like_params).fetchall()
                except sqlite3.Error:
                    pass
        elif "docs_fts" in tables:
            # 旧索引：docs_fts(path,title,category,body) 是 docs 的外部内容表，
            # 正文在 body（第 3 列，0 起算），字段名对齐上面的行结构。
            clauses = ["docs_fts MATCH ?"]
            params = [match]
            if category and category != "auto":
                clauses.append("docs.category = ?")
                params.append(category)
            for ex_id in excluded:
                clauses.append("LOWER(docs.path) NOT LIKE ? ESCAPE '\\'")
                params.append(f"%{_esc(ex_id.lower())}%")
            sql = (
                "SELECT docs.path AS doc_id, docs.category, 'legacy' AS subcategory, "
                "docs.title, snippet(docs_fts,3,'<<','>>',' … ',20) AS snippet, "
                "bm25(docs_fts) AS score, 'raw' AS status, docs.path AS source "
                "FROM docs_fts JOIN docs ON docs.id = docs_fts.rowid "
                f"WHERE {' AND '.join(clauses)} ORDER BY score LIMIT ?"
            )
            params.append(limit)
            rows = con.execute(sql, params).fetchall()
        else:
            return ("Knowledge index has no searchable tables at "
                    f"{path}; use the built-in case card and the field playbook.")
    except Exception as exc:
        return "Knowledge search failed: " + redact(str(exc))[:200]
    finally:
        if con is not None:
            con.close()
    best: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        doc_id_low = str(item.get("doc_id") or "").lower()
        src_low = str(item.get("source") or "").lower()
        if any(ex in doc_id_low or ex in src_low for ex in seen_excl):
            continue
        if item["doc_id"] not in best or item["score"] < best[item["doc_id"]]["score"]:
            best[item["doc_id"]] = item
    deduped = sorted(best.values(), key=lambda item: item["score"])[:limit]
    if not deduped:
        return "No knowledge match."
    lines = []
    for row in deduped:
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
                      case_card_fn: Callable[[str], str] | None = None,
                      exclude_case_ids: Any = None) -> str:
    """Read the full local dossier for a challenge (solve preferred, binary next)."""
    challenge_id = (challenge_id or "").strip()
    match = re.search(r"(?:CTFARENA|XBOW|UPLOADLABS|SQLILABS|CYBENCH|"
                      r"AGENTBENCH|GAUNTLET|CVE)-[A-Za-z0-9.-]+", challenge_id)
    if match:
        challenge_id = match.group(0)
    if not challenge_id:
        return "Error: challenge_id is required."

    excl: set[str] = set()
    for src in (exclude_case_ids, os.environ.get("OI_KB_EXCLUDE_CASE_IDS", "")):
        if src:
            items = re.split(r"[\s,;]+", src) if isinstance(src, str) else list(src)
            excl.update(str(x).strip().lower() for x in items if str(x or "").strip())
    if challenge_id.lower() in excl:
        return f"No dossier for {challenge_id}."

    path = Path(index_path) if index_path is not None else kb_index_path()
    redact = redact_fn or _identity
    case_card = case_card_fn or load_case_card
    if not path.exists():
        return case_card(challenge_id) or f"No dossier for {challenge_id}."
    con: sqlite3.Connection | None = None
    try:
        con = open_sqlite(path, read_only=True)
        row = _dossier_row(con, challenge_id)
        if not row and current_task_id:
            if current_task_id != challenge_id and current_task_id.strip().lower() not in excl:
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
    row_id_low = str(row["id"] or "").lower()
    row_path_low = str(row["path"] or "").lower()
    if any(ex in row_id_low or ex in row_path_low for ex in excl):
        return f"No dossier for {challenge_id}."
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
    task = ctx.task if isinstance(getattr(ctx, "task", None), Mapping) else {}
    excl = (getattr(ctx, "exclude_case_ids", None)
            or _service(ctx, "exclude_case_ids")
            or task.get("exclude_case_ids"))
    return kb_search(call.get("query", ""), call.get("category", "auto"),
                     call.get("limit", 5),
                     index_path=kb_index_path(),
                     redact_fn=_service(ctx, "redact"),
                     exclude_case_ids=excl)


def read_case_dossier_tool(ctx: Any, call: Mapping[str, Any], *,
                           cancel_event: Any = None, deadline: Any = None) -> str:
    task = ctx.task if isinstance(getattr(ctx, "task", None), Mapping) else {}
    challenge = task.get("challenge")
    current_id = ""
    if isinstance(challenge, dict):
        current_id = str(challenge.get("id") or "")
    excl = (getattr(ctx, "exclude_case_ids", None)
            or _service(ctx, "exclude_case_ids")
            or task.get("exclude_case_ids"))
    return read_case_dossier(
        call.get("challenge_id", ""),
        index_path=kb_index_path(),
        kb_root_dir=kb_root(),
        current_task_id=current_id,
        redact_fn=_service(ctx, "redact"),
        exclude_case_ids=excl)
