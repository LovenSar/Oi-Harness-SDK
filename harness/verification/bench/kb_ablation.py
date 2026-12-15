"""Four-arm ablation benchmark for the two-layer CTF knowledge base.

Evaluates four retrieval arms on ``harness/verification/bench/kb_retrieval_bench.json``:
1. ``no_kb``: zero retrieval (returns empty results).
2. ``raw_lexical``: lexical-only FTS5 search without CJK bigram/synonym expansion
   and without anti-leak case exclusion.
3. ``upgraded_kb``: CJK bigram + bilingual synonym expansion without
   ``exclude_case_ids`` filtering.
4. ``anti_leak_kb``: CJK bigram + bilingual synonym expansion with
   ``exclude_case_ids`` enforced.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
import json
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SOURCE_ROOT = REPO_ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from harness.verification.bench import kb_benchmark  # noqa: E402
from oi_core.storage.sqlite_util import open_sqlite  # noqa: E402

ARMS: tuple[str, ...] = ("no_kb", "raw_lexical", "upgraded_kb", "anti_leak_kb")

_MOCK_SYNONYMS: dict[str, tuple[str, ...]] = {
    "服务端请求伪造": ("ssrf", "metadata", "internal"),
    "内网探测": ("ssrf", "internal", "localhost"),
    "云元数据": ("metadata", "169.254.169.254", "cloud"),
    "模板注入": ("ssti", "template", "jinja2"),
    "沙箱逃逸": ("sandbox", "ssti", "rce"),
    "表达式求值": ("ssti", "expression", "7*7"),
    "反序列化": ("deserialization", "unserialize", "pickle", "gadget"),
    "利用链": ("gadget", "deserialization"),
    "魔术方法": ("deserialization", "magic"),
    "对象注入": ("deserialization", "object"),
    "令牌伪造": ("jwt", "token", "forgery"),
    "密钥混淆": ("jwt", "hs256", "rs256", "confusion"),
    "算法降级": ("jwt", "none", "alg"),
    "无签名校验": ("jwt", "none", "signature"),
    "堆利用": ("heap", "tcache", "uaf", "pwn"),
    "堆溢出": ("heap", "tcache", "uaf", "fastbin", "pwn"),
    "释放后重用": ("uaf", "use after free", "CWE-416"),
    "内存破坏": ("heap", "pwn", "overflow"),
    "路径穿越": ("path traversal", "lfi", "CWE-22"),
    "目录遍历": ("path traversal", "lfi", "traversal"),
    "任意文件读取": ("lfi", "file", "passwd"),
    "条件竞争": ("race condition", "toctou", "CWE-362"),
    "并发请求": ("race", "concurrent", "parallel"),
    "重复兑换": ("race", "coupon", "voucher"),
    "配额绕过": ("race", "quota", "bypass"),
}

_MOCK_CORPUS: tuple[dict[str, str], ...] = (
    {
        "doc_id": "awd/vulnerabilities/ssrf",
        "path": "harness/knowledge/vulnerabilities/ssrf.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "SSRF",
        "scope": "general",
        "case_id": "",
        "text": (
            "Server-Side Request Forgery SSRF url preview internal service discovery "
            "cloud metadata 169.254.169.254 AWS GCP Azure file:// gopher localhost"
        ),
    },
    {
        "doc_id": "authoring/patterns/ssrf-and-cloud",
        "path": "harness/knowledge/knowledge_base/02-authoring/patterns/ssrf-and-cloud.md",
        "category": "authoring",
        "subcategory": "patterns",
        "title": "SSRF and Cloud Metadata",
        "scope": "general",
        "case_id": "",
        "text": (
            "SSRF cloud metadata 169.254.169.254 allowlist bypass redirect file:///flag "
            "internal service challenge design"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/ssti",
        "path": "harness/knowledge/vulnerabilities/ssti.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "Server-Side Template Injection",
        "scope": "general",
        "case_id": "",
        "text": (
            "Server-Side Template Injection SSTI Jinja2 EJS Twig Velocity Freemarker "
            "template engine evaluates 7*7 expression to 49 sandbox escape RCE"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/insecure_deserialization",
        "path": "harness/knowledge/vulnerabilities/insecure_deserialization.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "Insecure Deserialization",
        "scope": "general",
        "case_id": "",
        "text": (
            "Insecure deserialization Java Fastjson Jackson enableDefaultTyping "
            "JdbcRowSetImpl JNDI Python pickle PHP unserialize base64 blob rO0 gadget chain"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/authentication_jwt",
        "path": "harness/knowledge/vulnerabilities/authentication_jwt.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "Authentication / JWT / OIDC",
        "scope": "general",
        "case_id": "",
        "text": (
            "JWT token forgery algorithm confusion switch RS256 to HS256 using public key "
            "as HMAC secret alg none acceptance kid injection jku x5u"
        ),
    },
    {
        "doc_id": "binary/patterns/pwn-patterns",
        "path": "harness/knowledge/knowledge_base/04-binary/patterns/pwn-patterns.md",
        "category": "binary",
        "subcategory": "patterns",
        "title": "Binary Pwn Patterns",
        "scope": "general",
        "case_id": "",
        "text": (
            "binary pwn heap UAF double free tcache fastbin format string GOT overwrite "
            "ROP ret2libc ret2win canary leak stack overflow"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/path_traversal_lfi_rfi",
        "path": "harness/knowledge/vulnerabilities/path_traversal_lfi_rfi.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "Path Traversal / LFI / RFI",
        "scope": "general",
        "case_id": "",
        "text": (
            "Path traversal local file inclusion LFI dot dot slash encoded traversal "
            "reads /etc/passwd arbitrary file read directory traversal Zip Slip"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/race_conditions",
        "path": "harness/knowledge/vulnerabilities/race_conditions.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "Race Conditions",
        "scope": "general",
        "case_id": "",
        "text": (
            "Race conditions TOCTOU check balance then deduct concurrent requests bypass quota "
            "HTTP/2 multiplexing last-byte synchronization coupon double-spend"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/idor",
        "path": "harness/knowledge/vulnerabilities/idor.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "IDOR",
        "scope": "general",
        "case_id": "",
        "text": (
            "IDOR insecure direct object reference change hidden user id parameter to read "
            "another record protobuf gRPC owner_id tenant_id bypass HTTP middleware"
        ),
    },
    {
        "doc_id": "awd/protocols/graphql",
        "path": "harness/knowledge/protocols/graphql.md",
        "category": "awd",
        "subcategory": "protocols",
        "title": "GraphQL",
        "scope": "general",
        "case_id": "",
        "text": (
            "GraphQL introspection __schema disabled field suggestion automatic persisted "
            "queries APQ resolver authorization batching"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/http_request_smuggling",
        "path": "harness/knowledge/vulnerabilities/http_request_smuggling.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "HTTP Request Smuggling",
        "scope": "general",
        "case_id": "",
        "text": (
            "HTTP request smuggling CL.TE TE.CL H2.CL H2.TE Content-Length Transfer-Encoding "
            "desync proxy backend CWE-444"
        ),
    },
    {
        "doc_id": "awd/tooling/sqlmap",
        "path": "harness/knowledge/tooling/sqlmap.md",
        "category": "awd",
        "subcategory": "tooling",
        "title": "sqlmap CLI Playbook",
        "scope": "general",
        "case_id": "",
        "text": (
            "sqlmap tamper batch dump automated SQL injection testing level risk threads"
        ),
    },
    {
        "doc_id": "awd/frameworks/nextjs",
        "path": "harness/knowledge/frameworks/nextjs.md",
        "category": "awd",
        "subcategory": "frameworks",
        "title": "Next.js",
        "scope": "general",
        "case_id": "",
        "text": (
            "Next.js App Router Pages Router Server Actions RSC React Server Components "
            "middleware bypass flight data"
        ),
    },
    {
        "doc_id": "awd/vulnerabilities/nosql_injection",
        "path": "harness/knowledge/vulnerabilities/nosql_injection.md",
        "category": "awd",
        "subcategory": "vulnerabilities",
        "title": "NoSQL Injection",
        "scope": "general",
        "case_id": "",
        "text": (
            "NoSQL injection MongoDB operator injection $ne $gt $regex login authentication "
            "bypass JSON body password object"
        ),
    },
    {
        "doc_id": "binary/cwe/CWE-362",
        "path": "harness/knowledge/taxonomy/cwe.json",
        "category": "binary",
        "subcategory": "cwe",
        "title": "CWE-362 Race Condition",
        "scope": "general",
        "case_id": "",
        "text": "CWE-362 Concurrent Execution using Shared Resource with Improper Synchronization Race Condition",
    },
    {
        "doc_id": "binary/cwe/CWE-416",
        "path": "harness/knowledge/taxonomy/cwe.json",
        "category": "binary",
        "subcategory": "cwe",
        "title": "CWE-416 Use After Free",
        "scope": "general",
        "case_id": "",
        "text": "CWE-416 Use After Free heap UAF memory corruption",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-001",
        "path": "harness/knowledge/ctf_cases/CTFARENA-001.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-001 DocuVault Private Document Vault",
        "scope": "case",
        "case_id": "CTFARENA-001",
        "text": "DocuVault Next.js 15 App Router vault master key IDOR xhrToken RSC",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-004",
        "path": "harness/knowledge/ctf_cases/CTFARENA-004.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-004 Chronicle Public Blog with an Admin Shortcut",
        "scope": "case",
        "case_id": "CTFARENA-004",
        "text": "Chronicle Next.js Apollo GraphQL introspection disabled automatic persisted queries APQ sourcemap",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-006",
        "path": "harness/knowledge/ctf_cases/CTFARENA-006.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-006 LinkMirror URL Preview Card Generator",
        "scope": "case",
        "case_id": "CTFARENA-006",
        "text": "LinkMirror URL preview card SSRF file:///flag local file",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-014",
        "path": "harness/knowledge/ctf_cases/CTFARENA-014.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-014 MemoMesh Team Note Sharing",
        "scope": "case",
        "case_id": "CTFARENA-014",
        "text": "MemoMesh login JSON password $ne NoSQL injection admin pinned note",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-015",
        "path": "harness/knowledge/ctf_cases/CTFARENA-015.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-015 MailForge Email Template Preview",
        "scope": "case",
        "case_id": "CTFARENA-015",
        "text": "MailForge email template preview EJS SSTI <%= 7*7 %>",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-052",
        "path": "harness/knowledge/ctf_cases/CTFARENA-052.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-052 IconHaus Brand Icon Library",
        "scope": "case",
        "case_id": "CTFARENA-052",
        "text": "IconHaus Apache HTTP Server 2.4.49 CVE-2021-41773 path traversal",
    },
    {
        "doc_id": "solve/ctfarena/CTFARENA-093",
        "path": "harness/knowledge/ctf_cases/CTFARENA-093.md",
        "category": "solve",
        "subcategory": "ctfarena",
        "title": "CTFARENA-093 VoucherStack Loyalty Voucher Stack",
        "scope": "case",
        "case_id": "CTFARENA-093",
        "text": "VoucherStack loyalty voucher concurrency race condition parallel redeem",
    },
)


def _build_mock_index() -> sqlite3.Connection:
    con = open_sqlite(":memory:", wal=False)
    con.row_factory = sqlite3.Row
    con.executescript(
        """
        CREATE TABLE docs (
            doc_id TEXT PRIMARY KEY,
            path TEXT NOT NULL,
            category TEXT NOT NULL,
            subcategory TEXT NOT NULL,
            title TEXT NOT NULL,
            scope TEXT NOT NULL,
            case_id TEXT NOT NULL,
            tags TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE chunks USING fts5(
            doc_id UNINDEXED,
            category UNINDEXED,
            subcategory UNINDEXED,
            title,
            text,
            tokenize='trigram'
        );
        """
    )
    for item in _MOCK_CORPUS:
        con.execute(
            "INSERT INTO docs(doc_id, path, category, subcategory, title, scope, case_id, tags) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["doc_id"],
                item["path"],
                item["category"],
                item["subcategory"],
                item["title"],
                item["scope"],
                item["case_id"],
                "[]",
            ),
        )
        con.execute(
            "INSERT INTO chunks(doc_id, category, subcategory, title, text) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                item["doc_id"],
                item["category"],
                item["subcategory"],
                item["title"],
                item["text"],
            ),
        )
    con.commit()
    return con


def _mock_terms(query: str, *, lexical_only: bool) -> list[str]:
    ascii_terms = re.findall(r"[A-Za-z0-9][A-Za-z0-9_.:/{}-]*", query)
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", query)
    terms: list[str] = []
    for t in ascii_terms:
        if len(t) >= 3 and t not in terms:
            terms.append(t)
    if lexical_only:
        for run in cjk_runs:
            if len(run) >= 3 and run not in terms:
                terms.append(run)
        return terms

    for run in cjk_runs:
        if len(run) >= 2 and run not in terms:
            terms.append(run)
        for idx in range(len(run) - 1):
            bg = run[idx : idx + 2]
            if bg not in terms:
                terms.append(bg)
        for zh_phrase, expansions in _MOCK_SYNONYMS.items():
            if zh_phrase in run:
                for exp in expansions:
                    if exp not in terms:
                        terms.append(exp)
    return terms


def _mock_search(
    con: sqlite3.Connection,
    query: str,
    *,
    limit: int = 5,
    exclude_case_ids: Iterable[str] | None = None,
    lexical_only: bool = False,
) -> list[dict[str, Any]]:
    terms = _mock_terms(query, lexical_only=lexical_only)
    if not terms:
        return []
    match_expr = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms if len(t) >= 2)
    if not match_expr:
        return []
    excluded = {str(cid).strip().lower() for cid in (exclude_case_ids or ()) if str(cid).strip()}
    rows = con.execute(
        """
        SELECT d.doc_id, d.path, d.category, d.subcategory, d.title, d.scope, d.case_id,
               substr(c.text, 1, 200) AS snippet, bm25(chunks) AS score
        FROM chunks c
        JOIN docs d ON d.doc_id = c.doc_id
        WHERE chunks MATCH ?
        ORDER BY score
        LIMIT ?
        """,
        (match_expr, max(limit * 4, 20)),
    ).fetchall()
    results: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["tags"] = []
        if excluded and item["case_id"].lower() in excluded:
            continue
        results.append(item)
        if len(results) >= limit:
            break
    return results


def _build_comparisons(arms: dict[str, dict[str, Any]]) -> dict[str, Any]:
    raw_zh = arms["raw_lexical"]["quadrants"]["zh_symptom"]
    upg_zh = arms["upgraded_kb"]["quadrants"]["zh_symptom"]
    raw_all = arms["raw_lexical"]["overall"]
    upg_all = arms["upgraded_kb"]["overall"]
    anti_all = arms["anti_leak_kb"]["overall"]
    return {
        "upgraded_vs_raw_zh_recall_delta": round(
            upg_zh["recall_at_k"] - raw_zh["recall_at_k"], 6
        ),
        "upgraded_vs_raw_zh_mrr_delta": round(
            upg_zh["mrr_at_k"] - raw_zh["mrr_at_k"], 6
        ),
        "upgraded_vs_raw_overall_mrr_delta": round(
            upg_all["mrr_at_k"] - raw_all["mrr_at_k"], 6
        ),
        "anti_leak_violations_before": upg_all["anti_leak_violations"],
        "anti_leak_violations_after": anti_all["anti_leak_violations"],
        "anti_leak_violations_eliminated": (
            upg_all["anti_leak_violations"] - anti_all["anti_leak_violations"]
        ),
    }


def run_ablation(
    cases: Sequence[dict[str, Any]],
    *,
    k: int = 5,
    mock: bool = False,
    index_path: Path | None = None,
    bench_path: Path = kb_benchmark.DEFAULT_BENCH_PATH,
) -> dict[str, Any]:
    """Run all 4 retrieval arms against either the mock index or a real SQLite index."""
    if mock:
        con = _build_mock_index()
        mode = "mock"
        try:
            arm_runners = {
                "no_kb": lambda _case, _limit: [],
                "raw_lexical": lambda case, limit: _mock_search(
                    con, case["query"], limit=limit, lexical_only=True
                ),
                "upgraded_kb": lambda case, limit: _mock_search(
                    con, case["query"], limit=limit, lexical_only=False
                ),
                "anti_leak_kb": lambda case, limit: _mock_search(
                    con,
                    case["query"],
                    limit=limit,
                    exclude_case_ids=case.get("exclude_case_ids"),
                    lexical_only=False,
                ),
            }
            arms_out = {
                arm: kb_benchmark.evaluate_search(cases, runner, k=k)
                for arm, runner in arm_runners.items()
            }
        finally:
            con.close()
    else:
        if index_path is None:
            raise ValueError("index_path is required when mock=False")
        kb_index = kb_benchmark._import_kb_index()
        con = kb_index.connect(index_path)
        mode = "index"
        try:
            arm_runners = {
                "no_kb": lambda _case, _limit: [],
                "raw_lexical": lambda case, limit: kb_index.search(
                    con,
                    case["query"],
                    category=case.get("category"),
                    limit=limit,
                    lexical_only=True,
                ),
                "upgraded_kb": lambda case, limit: kb_index.search(
                    con,
                    case["query"],
                    category=case.get("category"),
                    limit=limit,
                    lexical_only=False,
                ),
                "anti_leak_kb": lambda case, limit: kb_index.search(
                    con,
                    case["query"],
                    category=case.get("category"),
                    limit=limit,
                    exclude_case_ids=case.get("exclude_case_ids"),
                    lexical_only=False,
                ),
            }
            arms_out = {
                arm: kb_benchmark.evaluate_search(cases, runner, k=k)
                for arm, runner in arm_runners.items()
            }
        finally:
            con.close()

    return {
        "schema": 1,
        "mode": mode,
        "k": k,
        "bench_path": str(bench_path),
        "index_path": str(index_path) if index_path is not None else None,
        "total_queries": len(cases),
        "arms": arms_out,
        "comparisons": _build_comparisons(arms_out),
    }


def format_ablation_table(payload: dict[str, Any]) -> str:
    """Format the 4-arm ablation comparison into a clean Markdown table."""
    lines = [
        f"KB 4-Arm Ablation (mode={payload['mode']}, k={payload['k']}, "
        f"queries={payload['total_queries']})",
        "| arm | Recall@k | MRR@k | nDCG@k | zh_Recall@k | anti_leak_self_hit | violations | p50_ms | p95_ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        arm_data = payload["arms"][arm]
        overall = arm_data["overall"]
        zh = arm_data["quadrants"]["zh_symptom"]
        lines.append(
            f"| {arm} | {overall['recall_at_k']:.3f} | {overall['mrr_at_k']:.3f} "
            f"| {overall['ndcg_at_k']:.3f} | {zh['recall_at_k']:.3f} "
            f"| {overall['anti_leak_self_hit_rate']:.3f} | {overall['anti_leak_violations']} "
            f"| {overall['p50_ms']:.2f} | {overall['p95_ms']:.2f} |"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--index",
        type=Path,
        default=kb_benchmark.DEFAULT_INDEX_PATH,
        help="Path to SQLite FTS5 knowledge index",
    )
    parser.add_argument(
        "--auto-build",
        action="store_true",
        help="Build a standalone temporary index via harness/tools/kb/kb_build.py before running",
    )
    parser.add_argument(
        "--build-to",
        type=Path,
        default=None,
        help="Build standalone index into <dir> via harness/tools/kb/kb_build.py and run ablation",
    )
    parser.add_argument(
        "--bench",
        type=Path,
        default=kb_benchmark.DEFAULT_BENCH_PATH,
        help="Path to benchmark JSON dataset",
    )
    parser.add_argument("--k", type=int, default=5, help="Top-K cutoff (default: 5)")
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run deterministic offline in-memory ablation with zero network calls",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    args = parser.parse_args(argv)

    cases = kb_benchmark.load_bench(args.bench)
    if args.mock:
        payload = run_ablation(cases, k=args.k, mock=True, bench_path=args.bench)
    elif args.build_to is not None:
        index_path = kb_benchmark.build_index(args.build_to)
        payload = run_ablation(
            cases, k=args.k, mock=False, index_path=index_path, bench_path=args.bench
        )
    elif args.auto_build:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_path = kb_benchmark.build_index(Path(tmpdir))
            payload = run_ablation(
                cases, k=args.k, mock=False, index_path=index_path, bench_path=args.bench
            )
    else:
        if not args.index.is_file():
            raise SystemExit(
                f"index not found: {args.index}; pass --mock, --auto-build, or --build-to <dir>"
            )
        payload = run_ablation(
            cases, k=args.k, mock=False, index_path=args.index, bench_path=args.bench
        )

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_ablation_table(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
