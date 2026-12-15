#!/usr/bin/env python3
"""Retrieval-quality checks for the local four-category knowledge base."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[2]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[2]))

from harness.tools.kb import kb_index


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--index", type=Path,
                        default=HERE.parents[2] / "knowledge_local" / "index" / "knowledge.sqlite")
    parser.add_argument("--queries", type=Path, default=HERE / "kb_queries.json")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--strict", action="store_true")
    args = parser.parse_args()
    queries = json.loads(args.queries.read_text(encoding="utf-8"))
    con = kb_index.connect(args.index)
    hits, rr, category_ok, misses = 0, 0.0, 0, []
    try:
        for item in queries:
            rows = kb_index.search(con, item["query"], item.get("category"), item.get("k", 5))
            ids = [row["doc_id"] for row in rows]
            expect = set(item.get("expect", []))
            rank = next((i + 1 for i, doc_id in enumerate(ids) if doc_id in expect), None)
            if rank:
                hits += 1
                rr += 1.0 / rank
            else:
                misses.append((item, ids))
            if rows and rows[0]["category"] == item.get("category"):
                category_ok += 1
            if args.verbose or not rank:
                print(f"{'HIT' if rank else 'MISS'} {item['category']:9} {item['query']}")
                print("  expect:", ", ".join(sorted(expect)))
                print("  top:   ", ", ".join(ids) or "(none)")
            if args.verbose and rows:
                for row in rows:
                    print(f"    [{row['score']:.3f}] {row['doc_id']} — {row['title']}")
        total = len(queries)
        print(f"\nhit@k={hits}/{total} ({hits/total:.1%})  MRR={rr/total:.3f}  "
              f"category_top1={category_ok}/{total} ({category_ok/total:.1%})")
        if misses:
            print("misses:", ", ".join(item["query"] for item, _ in misses))
        return 1 if args.strict and misses else 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
