"""Two-layer knowledge base retrieval benchmark evaluator.

Evaluates MRR@k, Recall@k, nDCG@k, latency (p50/p95/mean ms), and anti-leak
compliance across four quadrants: ``zh_symptom``, ``en_symptom``,
``vuln_class``, and ``anti_leak``.
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
TOOLS_DIR = REPO_ROOT / "harness" / "tools" / "kb"
DEFAULT_BENCH_PATH = Path(__file__).resolve().parent / "kb_retrieval_bench.json"
DEFAULT_INDEX_PATH = REPO_ROOT / "knowledge_local" / "index" / "knowledge.sqlite"
QUADRANTS: tuple[str, ...] = ("zh_symptom", "en_symptom", "vuln_class", "anti_leak")


def _import_kb_index() -> Any:
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from harness.tools.kb import kb_index

    return kb_index


def load_bench(path: Path = DEFAULT_BENCH_PATH) -> list[dict[str, Any]]:
    """Load and validate the 4-quadrant retrieval benchmark JSON."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else payload
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"benchmark file has no cases: {path}")
    seen_ids: set[str] = set()
    for item in cases:
        cid = str(item.get("id") or "").strip()
        quadrant = str(item.get("quadrant") or "").strip()
        query = str(item.get("query") or "").strip()
        expected = item.get("expected_any")
        if not cid or cid in seen_ids:
            raise ValueError(f"invalid or duplicate case id: {cid!r}")
        if quadrant not in QUADRANTS:
            raise ValueError(f"invalid quadrant {quadrant!r} on case {cid}")
        if not query:
            raise ValueError(f"empty query on case {cid}")
        if not isinstance(expected, list) or not expected:
            raise ValueError(f"expected_any must be a non-empty list on case {cid}")
        seen_ids.add(cid)
    return cases


def build_index(out_dir: Path) -> Path:
    """Build a standalone SQLite FTS5 index via ``harness/tools/kb/kb_build.py --out``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(TOOLS_DIR / "kb_build.py"), "--out", str(out_dir)]
    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True, capture_output=True, text=True)
    index_path = out_dir / "index" / "knowledge.sqlite"
    if not index_path.is_file():
        raise FileNotFoundError(f"expected built index at {index_path}")
    return index_path


def row_matches_expected(row: dict[str, Any], expected_any: Sequence[str]) -> bool:
    """Return True if ``doc_id`` or ``path`` matches any expected substring."""
    haystack = " ".join(
        str(row.get(field) or "").lower() for field in ("doc_id", "id", "path")
    )
    return any(str(pat).lower() in haystack for pat in expected_any)


def row_violates_anti_leak(row: dict[str, Any], forbidden_case_ids: Sequence[str]) -> bool:
    """Return True if a result row exposes any forbidden case identifier."""
    if not forbidden_case_ids:
        return False
    row_case = str(row.get("case_id") or "").strip().lower()
    haystack = " ".join(
        str(row.get(field) or "").lower() for field in ("doc_id", "id", "path", "title")
    )
    for raw_cid in forbidden_case_ids:
        cid = str(raw_cid).strip().lower()
        if not cid:
            continue
        if row_case == cid or cid in haystack:
            return True
    return False


def percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile ``pct`` in [0, 100]."""
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (pct / 100.0) * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def _compute_ndcg(rels: Sequence[int]) -> float:
    positives = sum(1 for r in rels if r > 0)
    if positives == 0:
        return 0.0
    dcg = sum(rel / math.log2(idx + 2) for idx, rel in enumerate(rels) if rel > 0)
    idcg = sum(1.0 / math.log2(idx + 2) for idx in range(positives))
    return dcg / idcg if idcg > 0 else 0.0


def compute_metrics(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate IR, latency, and anti-leak metrics for a list of case results."""
    n = len(records)
    if n == 0:
        return {
            "count": 0,
            "mrr_at_k": 0.0,
            "recall_at_k": 0.0,
            "ndcg_at_k": 0.0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "mean_ms": 0.0,
            "anti_leak_self_hit_rate": 0.0,
            "anti_leak_violations": 0,
        }
    latencies = sorted(float(r["latency_ms"]) for r in records)
    anti_leak_records = [r for r in records if r.get("has_forbidden")]
    anti_leak_hits = sum(1 for r in anti_leak_records if r.get("violated"))
    anti_leak_violations = sum(int(r.get("violation_count", 0)) for r in anti_leak_records)
    return {
        "count": n,
        "mrr_at_k": round(sum(float(r["rr"]) for r in records) / n, 6),
        "recall_at_k": round(sum(float(r["recall"]) for r in records) / n, 6),
        "ndcg_at_k": round(sum(float(r["ndcg"]) for r in records) / n, 6),
        "p50_ms": round(percentile(latencies, 50.0), 3),
        "p95_ms": round(percentile(latencies, 95.0), 3),
        "mean_ms": round(statistics.fmean(latencies), 3),
        "anti_leak_self_hit_rate": round(
            anti_leak_hits / len(anti_leak_records), 6
        )
        if anti_leak_records
        else 0.0,
        "anti_leak_violations": anti_leak_violations,
    }


def evaluate_search(
    cases: Sequence[dict[str, Any]],
    search_fn: Callable[[dict[str, Any], int], list[dict[str, Any]]],
    *,
    k: int = 5,
) -> dict[str, Any]:
    """Score a search callable across all benchmark cases and quadrants."""
    if k < 1:
        raise ValueError("k must be >= 1")
    per_case: list[dict[str, Any]] = []
    for case in cases:
        started = time.perf_counter()
        rows = list(search_fn(case, k))[:k]
        latency_ms = (time.perf_counter() - started) * 1000.0

        expected_any = case.get("expected_any", [])
        forbidden = case.get("forbidden_case_ids", [])

        rels = [1 if row_matches_expected(row, expected_any) else 0 for row in rows]
        first_rank = next((idx + 1 for idx, rel in enumerate(rels) if rel), None)
        rr = (1.0 / first_rank) if first_rank is not None else 0.0
        recall = 1.0 if first_rank is not None else 0.0
        ndcg = _compute_ndcg(rels)

        violation_count = sum(
            1 for row in rows if row_violates_anti_leak(row, forbidden)
        )
        per_case.append(
            {
                "id": case["id"],
                "quadrant": case["quadrant"],
                "rr": rr,
                "recall": recall,
                "ndcg": ndcg,
                "latency_ms": round(latency_ms, 3),
                "has_forbidden": bool(forbidden),
                "violated": violation_count > 0,
                "violation_count": violation_count,
                "top_doc_ids": [str(row.get("doc_id") or "") for row in rows],
            }
        )

    quadrants: dict[str, dict[str, Any]] = {}
    for quadrant in QUADRANTS:
        q_records = [r for r in per_case if r["quadrant"] == quadrant]
        quadrants[quadrant] = compute_metrics(q_records)

    return {
        "schema": 1,
        "k": k,
        "overall": compute_metrics(per_case),
        "quadrants": quadrants,
        "cases": per_case,
    }


def evaluate_index(
    index_path: Path,
    bench_path: Path = DEFAULT_BENCH_PATH,
    *,
    k: int = 5,
    lexical_only: bool = False,
    enforce_anti_leak: bool = True,
) -> dict[str, Any]:
    """Run the retrieval benchmark against an existing SQLite FTS5 index."""
    cases = load_bench(bench_path)
    kb_index = _import_kb_index()
    con = kb_index.connect(index_path)
    try:
        def _search(case: dict[str, Any], limit: int) -> list[dict[str, Any]]:
            exclude_ids = (
                case.get("exclude_case_ids") if enforce_anti_leak else None
            )
            return kb_index.search(
                con,
                case["query"],
                category=case.get("category"),
                limit=limit,
                exclude_case_ids=exclude_ids,
                lexical_only=lexical_only,
            )

        report = evaluate_search(cases, _search, k=k)
        report["index_path"] = str(index_path)
        report["bench_path"] = str(bench_path)
        report["lexical_only"] = lexical_only
        report["enforce_anti_leak"] = enforce_anti_leak
        return report
    finally:
        con.close()


def format_table(report: dict[str, Any]) -> str:
    """Format benchmark results into a readable summary table."""
    k = report["k"]
    lines = [
        f"KB Retrieval Benchmark (k={k}, lexical_only={report.get('lexical_only', False)}, "
        f"anti_leak={report.get('enforce_anti_leak', True)})",
        "| segment | n | MRR@k | Recall@k | nDCG@k | p50_ms | p95_ms | mean_ms | self_hit_rate | violations |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    rows: list[tuple[str, dict[str, Any]]] = [
        (q, report["quadrants"][q]) for q in QUADRANTS if q in report["quadrants"]
    ]
    rows.append(("overall", report["overall"]))
    for name, m in rows:
        lines.append(
            f"| {name} | {m['count']} | {m['mrr_at_k']:.3f} | {m['recall_at_k']:.3f} "
            f"| {m['ndcg_at_k']:.3f} | {m['p50_ms']:.2f} | {m['p95_ms']:.2f} "
            f"| {m['mean_ms']:.2f} | {m['anti_leak_self_hit_rate']:.3f} "
            f"| {m['anti_leak_violations']} |"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--index",
        type=Path,
        default=DEFAULT_INDEX_PATH,
        help="Path to SQLite FTS5 knowledge index",
    )
    parser.add_argument(
        "--auto-build",
        action="store_true",
        help="Build a standalone temporary index using harness/tools/kb/kb_build.py before evaluating",
    )
    parser.add_argument(
        "--build-to",
        type=Path,
        default=None,
        help="Build standalone index into <dir> via harness/tools/kb/kb_build.py and evaluate it",
    )
    parser.add_argument(
        "--bench",
        type=Path,
        default=DEFAULT_BENCH_PATH,
        help="Path to benchmark JSON dataset",
    )
    parser.add_argument("--k", type=int, default=5, help="Top-K cutoff (default: 5)")
    parser.add_argument(
        "--lexical-only",
        action="store_true",
        help="Evaluate raw lexical mode without CJK bigram/synonym expansion",
    )
    parser.add_argument(
        "--no-anti-leak",
        action="store_true",
        help="Disable exclude_case_ids filtering to measure raw case leakage",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    args = parser.parse_args(argv)

    enforce_anti_leak = not args.no_anti_leak
    if args.build_to is not None:
        index_path = build_index(args.build_to)
        report = evaluate_index(
            index_path,
            args.bench,
            k=args.k,
            lexical_only=args.lexical_only,
            enforce_anti_leak=enforce_anti_leak,
        )
    elif args.auto_build:
        with tempfile.TemporaryDirectory() as tmpdir:
            index_path = build_index(Path(tmpdir))
            report = evaluate_index(
                index_path,
                args.bench,
                k=args.k,
                lexical_only=args.lexical_only,
                enforce_anti_leak=enforce_anti_leak,
            )
    else:
        if not args.index.is_file():
            raise SystemExit(
                f"index not found: {args.index}; pass --auto-build or --build-to <dir>"
            )
        report = evaluate_index(
            args.index,
            args.bench,
            k=args.k,
            lexical_only=args.lexical_only,
            enforce_anti_leak=enforce_anti_leak,
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
