#!/usr/bin/env python3
"""Build the local four-category knowledge corpus and SQLite FTS5 index."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parents[2]) not in sys.path:
    sys.path.insert(0, str(HERE.parents[2]))

from harness.tools.kb import kb_index  # noqa: E402
from harness.tools.kb import kb_sources  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case-root", type=Path,
                        default=HERE.parents[2] / "harness" / "knowledge" / "knowledge_base" / "_source" / "0xCCAgent_CTFCase")
    parser.add_argument("--out", type=Path, default=HERE.parents[2] / "knowledge_local")
    parser.add_argument("--attack-full", type=Path, default=None)
    parser.add_argument("--no-index", action="store_true")
    parser.add_argument("--strict", action="store_true",
                        help="Fail if external SlowDatabase_AB case archive is absent")
    args = parser.parse_args()

    case_root: Path | None = args.case_root
    has_case_archive = bool(case_root and (case_root / "SlowDatabase_AB").is_dir())
    if not has_case_archive:
        if args.strict:
            raise SystemExit(f"case archive not found: {case_root}")
        print(f"note: case archive absent at {case_root}; building standalone from in-repo knowledge/",
              file=sys.stderr)
        case_root = None
    out = args.out
    corpus = out / "corpus"
    corpus.mkdir(parents=True, exist_ok=True)
    attack_full = args.attack_full
    if attack_full is None:
        candidate = out / "sources" / "enterprise-attack.json"
        attack_full = candidate if candidate.exists() else None

    docs = kb_sources.build_all(case_root, HERE.parents[2], attack_full, out / "sources" / "cve")
    entries = []
    for doc in docs:
        entries.append(kb_sources.write_doc(out, doc))
    manifest = {"generated_from": str(case_root) if case_root else "in-repo",
                "root": str(out), "docs": entries, "counts": {}}
    for entry in entries:
        manifest["counts"][entry["category"]] = manifest["counts"].get(entry["category"], 0) + 1
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
    print("docs:", manifest["counts"], "total", len(entries))

    if not args.no_index:
        index_path = out / "index" / "knowledge.sqlite"
        con = kb_index.connect(index_path)
        con.executescript("DROP TABLE IF EXISTS chunks; DROP TABLE IF EXISTS docs;")
        kb_index.create(con)
        by_id = {doc["id"]: doc for doc in docs}
        for entry in entries:
            doc = dict(by_id[entry["id"]])
            doc["path"] = entry["path"]
            doc["bytes"] = entry["bytes"]
            kb_index.insert_doc(con, doc)
        kb_index.finalize(con)
        print("index:", index_path, kb_index.stats(con))
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
