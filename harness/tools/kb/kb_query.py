#!/usr/bin/env python3
"""Query the local four-category knowledge index."""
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
    sub = parser.add_subparsers(dest="command", required=True)
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--category", choices=["solve", "authoring", "awd", "binary"])
    search.add_argument("--limit", type=int, default=5)
    search.add_argument("--json", action="store_true")
    read = sub.add_parser("read")
    read.add_argument("doc_id")
    read.add_argument("--root", type=Path, default=None)
    read.add_argument("--json", action="store_true")
    sub.add_parser("stats")
    args = parser.parse_args()

    if not args.index.exists():
        raise SystemExit(f"index not found: {args.index}; run harness/tools/kb/kb_build.py first")
    con = kb_index.connect(args.index)
    try:
        if args.command == "search":
            rows = kb_index.search(con, args.query, args.category, args.limit)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=1))
            else:
                for row in rows:
                    print(f"[{row['score']:.3f}] {row['doc_id']}  ({row['category']}/{row['subcategory']})")
                    print(f"  {row['title']}")
                    print(f"  {row['snippet']}")
                    print()
            return 0
        if args.command == "read":
            doc = kb_index.read_doc(con, args.doc_id, root=str(args.root or args.index.parent.parent))
            if not doc:
                raise SystemExit(f"doc not found: {args.doc_id}")
            if args.json:
                print(json.dumps(doc, ensure_ascii=False, indent=1))
            else:
                print(f"# {doc['title']}")
                print(f"id: {doc['id']}  category: {doc['category']}/{doc['subcategory']}")
                print(f"source: {doc['source']}  status: {doc['status']}")
                print()
                print(doc["text"])
            return 0
        stats = kb_index.stats(con)
        print(json.dumps(stats, ensure_ascii=False, indent=1))
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
