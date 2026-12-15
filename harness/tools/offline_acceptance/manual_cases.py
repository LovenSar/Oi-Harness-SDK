"""Offline checks for document structure, retrieval and snapshot publication."""
from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from harness.tools.kb.kb_index import chunk_text

from .manuals import Fragment, Manual, ManualSnapshot, PublishedManuals, sections


_SIGNATURE = "def open_preview(path: str, *, readonly: bool = True) -> Preview:"
_TABLE_HEADER = "| Parameter | Meaning |"
_TABLE_ROW = "| readonly | Open a read-only preview without modifying the file. |"
_EXPECTED_ORDER = ("Quick start", "Preview API", "Export API")
_PREVIEW = "viewer#Preview API"
_EXPORT = "viewer#Export API"
_VECTORS = {"viewer#Quick start": (0.0, 0.0), _PREVIEW: (1.0, 0.0), _EXPORT: (0.0, 1.0)}


def sample_manual(version: str = "v2", document: str = "viewer") -> Manual:
    version_symbol = "viewer.preview_legacy" if version == "v1" else "viewer.preview_sync"
    lines = (
        "## Quick start", "Mode=A", "",
        "## Preview API",
        f"Symbols: `viewer.open_preview`, `E_VIEW_OPEN`, `VIEW_READONLY`, `{version_symbol}`",
        "",
        "```python", _SIGNATURE, "    return Preview(path, readonly)", "```",
        "",
        _TABLE_HEADER, "| --- | --- |", _TABLE_ROW, "",
        "## Export API", "Symbols: `viewer.open_previewX`, `viewer.export_log`",
        "Export the display report as a file.",
    )
    return Manual(document, version, "\n".join(lines))


def _search_scores(results: tuple[Fragment, ...], expected: set[str], limit: int) -> dict:
    seen = [piece.key for piece in results]
    matched = set(seen) & expected
    ranks = [rank for rank, key in enumerate(seen, 1) if key in expected]
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(limit, len(expected)) + 1))
    return {"recall_at_k": len(matched) / len(expected),
            "precision_at_k": len(matched) / limit,
            "mrr": 1 / ranks[0] if ranks else 0,
            "ndcg_at_k": sum(1 / math.log2(rank + 1) for rank in ranks) / ideal}


def _search_report(snapshot: ManualSnapshot) -> list[dict]:
    methods = (
        ("exact", "viewer.open_preview", (1.0, 0.0)),
        ("alias", "preview error", (1.0, 0.0)),
        ("bm25", "readonly parameter", (1.0, 0.0)),
        ("fixed_vectors", "look without making changes", (1.0, 0.0)),
    )
    alias = {"preview error": "E_VIEW_OPEN"}
    reports = []
    limit = 2
    for method, query, vector in methods:
        if method in {"exact", "alias"}:
            hits = snapshot.exact(alias.get(query, query), "v2", limit)
        elif method == "bm25":
            hits = snapshot.lexical(query, "v2", limit)
        else:
            hits = snapshot.vector(vector, "v2", limit, _VECTORS)
        reports.append({"method": method, "query": query, "version": "v2", "k": limit,
                        "scores": _search_scores(hits, {_PREVIEW}, limit),
                        "matches": snapshot.references(hits)})
    return reports


def _read_sections(snapshot: ManualSnapshot, version: str) -> tuple[bool, dict]:
    version_word = "legacy" if version == "v1" else "sync"
    probes = {"Mode": "Quick start", "readonly": "Preview API", "display": "Export API",
              version_word: "Preview API"}
    reports = {term: snapshot.references(snapshot.lexical(term, version, 3)) for term in probes}
    complete = all(
        len(refs) == 1 and refs[0]["section"] == probes[term]
        and refs[0]["version"] == version and refs[0]["build_id"] == snapshot.build_id
        for term, refs in reports.items()
    )
    return complete, reports


def _publication_report() -> tuple[ManualSnapshot, dict]:
    original = ManualSnapshot.build((sample_manual("v1"),))
    published = PublishedManuals(original)
    started, release = Event(), Event()

    def interrupt() -> None:
        started.set()
        if not release.wait(10):
            raise TimeoutError("fixture reader did not finish")
        raise InterruptedError("fixture update was interrupted")

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(published.update, (sample_manual(),), after_first=interrupt)
        try:
            if not started.wait(10):
                raise TimeoutError("fixture writer did not start")
            reader = published.read()
            during_complete, during = _read_sections(reader, "v1")
        finally:
            release.set()
        aborted = pending.exception(timeout=10)
    after_abort = published.read().build_id
    published.update((sample_manual(),))
    current = published.read()
    new_complete, new_query = _read_sections(current, "v2")
    after_repeat = published.update((sample_manual(),))
    stale_hits = current.exact("viewer.preview_legacy", "v2", 2)
    old_version_hits = (*current.lexical("legacy", "v2", 2),
                        *current.lexical("readonly", "v1", 2))
    pinned_hits = reader.exact("viewer.preview_legacy", "v1", 2)
    passed = (
        isinstance(aborted, InterruptedError) and after_abort == original.build_id
        and reader.build_id == original.build_id and during_complete and new_complete
        and current.build_id != original.build_id and current.build_id == after_repeat.build_id
        and current.fragments == after_repeat.fragments
        and not stale_hits and not old_version_hits and bool(pinned_hits)
    )
    return current, {
        "passed": int(passed), "during_interrupted_update": during,
        "after_interruption_build_id": after_abort, "after_publication": new_query,
        "error": type(aborted).__name__ if aborted else None,
        "stale_hits": len(stale_hits) + len(old_version_hits),
        "repeat_build_id": after_repeat.build_id,
    }


def manual_report(answer: str = "readonly") -> dict:
    snapshot, publication = _publication_report()
    fragments = sections(sample_manual())
    preview = fragments[1]
    blocks_retained = all(block in preview.text for block in (_SIGNATURE, _TABLE_HEADER, _TABLE_ROW))
    right_order = tuple(piece.section for piece in fragments) == _EXPECTED_ORDER
    short_preserved = "Mode=A" in fragments[0].text
    long_baseline = chunk_text("a" * 1190 + "\n\n" + "b" * 20)
    short_baseline = chunk_text("Mode=A\n\n" + "a" * 1200)
    sizes = [len(piece.text) for piece in fragments]
    token_estimates = [(len(piece.text.encode("utf-8")) + 3) // 4 for piece in fragments]
    searches = _search_report(snapshot)
    cited = snapshot.exact("viewer.open_preview", "v2", 1)
    references = snapshot.references(cited)
    answer_relevant = answer == "readonly"
    answer_supported = any(
        f"| {answer} | Open a read-only preview without modifying the file. |" in piece.text
        for piece in cited
    )
    checks = {
        "read_order": int(right_order), "table_and_signature": int(blocks_retained),
        "short_section": int(short_preserved), "character_budget": int(max(sizes) <= 1200),
        "exact_identity": int(not snapshot.exact("viewer.open_previe", "v2", 2)
                              and all(item["scores"]["mrr"] == 1 for item in searches
                                      if item["method"] in {"exact", "alias"})),
        "retrieval_gold": int(all(item["scores"]["recall_at_k"] == 1 for item in searches)),
        "document_version": publication["passed"], "fixed_answer_evidence": int(
            answer_relevant and answer_supported),
    }
    return {
        "passed": int(all(checks.values())),
        "checks": checks, "index_update": publication, "retrieval": searches,
        "parser": "synthetic_markdown", "pdf_ocr": {"status": "not_run"},
        "chunk_characters": sizes, "estimated_chunk_tokens": token_estimates,
        "token_estimator": "utf8_bytes_divided_by_four_rounded_up",
        "existing_splitter_baseline": {"short_fragment_preserved": any(
            "Mode=A" in block for block in short_baseline),
            "max_tail_characters": max(map(len, long_baseline))},
        "fixed_answer": {"text": answer, "relevance": int(answer_relevant),
                         "faithfulness": int(answer_supported), "references": references},
    }
