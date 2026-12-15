"""OSS-Fuzz / OSV 归一化语料适配器测试。"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

from knowledge_engine.adapters.oss import collect_oss_corpus
from knowledge_engine.ingest import IngestReport, collect_nodes
from knowledge_engine.model import node_id
from knowledge_engine.query import KnowledgeQuery
from knowledge_engine.store import KnowledgeStore

FIXTURE_FLAG = "FLAG{ossfixture1234}"
OVERLAP_ID = "OSV-2016-1"


def _write_jsonl_gz(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def _normalized_dir(root: Path) -> Path:
    return root / "knowledge" / "corpora" / "oss-fuzz" / "normalized"


def _sample_corpus(root: Path) -> Path:
    """构造两条来源、三条记录（含一个重叠 id）。"""
    osv_records = [
        {
            "id": OVERLAP_ID,
            "summary": "Heap buffer overflow in libfoo",
            "details": f"OSV details for libfoo. {FIXTURE_FLAG}",
            "aliases": ["CVE-2016-1234", "GHSA-aaaa-bbbb-cccc"],
            "packages": [{"name": "libfoo"}],
            "inferred_cwe": ["CWE-787"],
            "severity": "HIGH",
            "sources": [{"path": "osv/OSV-2016-1.json"}],
            "published": "2016-01-01T00:00:00Z",
            "modified": "2020-01-01T00:00:00Z",
        },
        {
            "id": "OSV-2020-2",
            "summary": "Use after free in libbar",
            "details": "OSV details for libbar.",
            "aliases": ["CVE-2020-9999"],
            "packages": [{"name": "libbar"}],
            "inferred_cwe": ["CWE-416"],
            "severity": "MEDIUM",
            "sources": [{"path": "osv/OSV-2020-2.json"}],
            "published": "2020-02-02T00:00:00Z",
            "modified": "2021-02-02T00:00:00Z",
        },
    ]
    oss_fuzz_records = [
        # 与 osv.jsonl.gz 的 OSV-2016-1 重叠：字段更少，sources 需要合并。
        {
            "id": OVERLAP_ID,
            "details": "OSS-Fuzz crash trace for libfoo.",
            "aliases": ["CVE-2016-1234"],
            "packages": [{"name": "libfoo"}],
            "inferred_cwe": ["CWE-787"],
            "severity": "HIGH",
            "sources": [{"path": "oss-fuzz/libfoo/crash-1.yaml"}],
        },
        # 只存在于 OSS-Fuzz（YAML 来源）的记录。
        {
            "id": "OSS-FUZZ-1234",
            "summary": "Stack overflow in expat",
            "details": "OSS-Fuzz crash trace for expat.",
            "packages": ["expat"],
            "inferred_cwe": ["CWE-121"],
            "severity": "CRITICAL",
            "sources": [{"path": "oss-fuzz/expat/crash-2.yaml"}],
            "published": "2018-03-03T00:00:00Z",
            "modified": "2019-03-03T00:00:00Z",
        },
    ]
    _write_jsonl_gz(_normalized_dir(root) / "osv.jsonl.gz", osv_records)
    _write_jsonl_gz(_normalized_dir(root) / "oss-fuzz.jsonl.gz", oss_fuzz_records)
    return root


def test_collect_oss_corpus_merges_and_maps(tmp_path: Path) -> None:
    root = _sample_corpus(tmp_path / "repo")
    report = IngestReport()
    nodes, edges = collect_oss_corpus(root / "knowledge", report)
    by_id = {node.id: node for node in nodes}

    assert len(nodes) == 3
    assert len(edges) == 3
    assert report.errors == []
    assert report.skipped == 0

    overlap_id = node_id("vulnerability", OVERLAP_ID)
    assert overlap_id == "K-VULNERABILITY-OSV-2016-1"
    assert "K-VULNERABILITY-OSV-2020-2" in by_id
    assert "K-VULNERABILITY-OSS-FUZZ-1234" in by_id

    overlap = by_id[overlap_id]
    assert overlap.type == "vulnerability"
    assert overlap.domain == "oss"
    assert overlap.status == "verified"
    assert overlap.confidence == 1.0
    assert overlap.title == "Heap buffer overflow in libfoo"
    assert overlap.summary == "Heap buffer overflow in libfoo | severity=HIGH"
    assert FIXTURE_FLAG not in overlap.body
    assert "[REDACTED:flag]" in overlap.body
    assert "CVE-2016-1234" in overlap.tags
    assert "GHSA-aaaa-bbbb-cccc" in overlap.tags
    assert "libfoo" in overlap.tags
    assert "CWE-787" in overlap.tags
    assert "source:oss-fuzz" in overlap.tags

    # 重叠 id：主记录取字段更全的 OSV 记录，sources 合并去重。
    assert set(overlap.source["paths"]) == {
        "osv/OSV-2016-1.json",
        "oss-fuzz/libfoo/crash-1.yaml",
    }
    assert overlap.source["published"] == "2016-01-01T00:00:00Z"
    assert overlap.source["modified"] == "2020-01-01T00:00:00Z"

    assert overlap.taxonomy["osv"] == {
        "id": OVERLAP_ID,
        "aliases": ["CVE-2016-1234", "GHSA-aaaa-bbbb-cccc"],
    }
    assert overlap.taxonomy["cve"] == ["CVE-2016-1234"]
    assert overlap.taxonomy["cwe"] == ["CWE-787"]
    assert overlap.taxonomy["severity"] == "HIGH"

    yaml_only = by_id["K-VULNERABILITY-OSS-FUZZ-1234"]
    assert yaml_only.title == "Stack overflow in expat"
    assert yaml_only.taxonomy["cwe"] == ["CWE-121"]
    assert yaml_only.taxonomy["severity"] == "CRITICAL"
    assert "expat" in yaml_only.tags

    edge_map = {(edge.src, edge.dst): edge for edge in edges}
    cwe_edge = edge_map[(overlap_id, node_id("weakness", "CWE-787"))]
    assert cwe_edge.relation == "classified_as"
    assert cwe_edge.status == "inferred"
    assert cwe_edge.confidence == 0.6


def test_duplicate_id_in_one_file_keeps_first(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write_jsonl_gz(
        _normalized_dir(root) / "osv.jsonl.gz",
        [
            {"id": "OSV-2015-9", "summary": "First", "details": ""},
            {"id": "OSV-2015-9", "summary": "Second", "details": ""},
        ],
    )
    report = IngestReport()
    nodes, _ = collect_oss_corpus(root / "knowledge", report)

    assert [node.title for node in nodes] == ["First"]
    assert report.skipped == 1
    assert any("重复 id" in message for message in report.errors)


def test_missing_corpus_returns_empty(tmp_path: Path) -> None:
    report = IngestReport()
    nodes, edges = collect_oss_corpus(tmp_path / "knowledge", report)
    assert nodes == []
    assert edges == []
    assert report.errors == []


def test_broken_file_reported_and_other_file_continues(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    normalized = _normalized_dir(root)
    normalized.mkdir(parents=True, exist_ok=True)
    (normalized / "osv.jsonl.gz").write_bytes(b"not a gzip file")
    _write_jsonl_gz(
        normalized / "oss-fuzz.jsonl.gz",
        [
            {
                "id": "OSS-FUZZ-77",
                "summary": "Crash in zlib",
                "inferred_cwe": ["CWE-122"],
            }
        ],
    )

    report = IngestReport()
    nodes, _ = collect_oss_corpus(root / "knowledge", report)
    assert [node.id for node in nodes] == ["K-VULNERABILITY-OSS-FUZZ-77"]
    assert any("读取 OSS 语料失败 osv.jsonl.gz" in message for message in report.errors)


def test_private_key_record_is_blocked(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write_jsonl_gz(
        _normalized_dir(root) / "oss-fuzz.jsonl.gz",
        [
            {
                "id": "OSS-FUZZ-88",
                "summary": "compromised",
                "details": (
                    "-----BEGIN RSA PRIVATE KEY-----\n"
                    "fixture\n"
                    "-----END RSA PRIVATE KEY-----"
                ),
            }
        ],
    )
    report = IngestReport()
    nodes, edges = collect_oss_corpus(root / "knowledge", report)
    assert nodes == []
    assert edges == []
    assert report.blocked == 1


def test_ingest_and_cwe_filter(tmp_path: Path) -> None:
    root = _sample_corpus(tmp_path / "repo")
    nodes, edges, report = collect_nodes(root)
    assert len(nodes) == 3
    assert len(edges) == 3
    assert report.nodes == 3
    assert report.edges == 3
    assert report.redactions == 1

    store = KnowledgeStore.build(nodes, edges, path=tmp_path / "index.sqlite3")
    try:
        hits = store.search(KnowledgeQuery(cwe_ids=("CWE-787",)))
        assert [hit.id for hit in hits] == ["K-VULNERABILITY-OSV-2016-1"]

        hits = store.search(KnowledgeQuery(cwe_ids=("CWE-121",)))
        assert [hit.id for hit in hits] == ["K-VULNERABILITY-OSS-FUZZ-1234"]

        assert store.search(KnowledgeQuery(cwe_ids=("CWE-999",))) == []
    finally:
        store.close()
