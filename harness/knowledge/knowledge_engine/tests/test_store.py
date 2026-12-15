"""SQLite 索引构建、只读查询、过滤与统计测试。"""

from __future__ import annotations

import sqlite3

import pytest

import knowledge_engine.store as store_module
from knowledge_engine import Edge, KnowledgeQuery, KnowledgeStore, Node
from knowledge_engine.tests._support import (  # noqa: F401
    built_store,
    sample_edges,
    sample_nodes,
)


def test_build_metadata_and_atomic_replace(built_store):
    store, path = built_store
    meta = store.build_meta()
    assert path.exists()
    assert not path.with_suffix(".tmp").exists()
    assert meta["node_count"] == "6"
    assert meta["edge_count"] == "2"
    assert meta["schema_version"] == "1"
    assert meta["fts_tokenizer"] in ("trigram", "unicode61")
    assert len(meta["build_id"]) == 64


def test_open_readonly_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        KnowledgeStore.open(tmp_path / "missing.sqlite3")


def test_readonly_connection_rejects_writes(built_store):
    store, path = built_store
    readonly = KnowledgeStore.open(path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            readonly._conn.execute("DELETE FROM nodes")
    finally:
        readonly.close()


def test_get_and_edges(built_store):
    store, _ = built_store
    node = store.get("K-TECH-T1190")
    assert isinstance(node, Node)
    assert node.title == "Exploit Public-Facing Application"
    assert node.tags == ("web", "rce")
    assert len(node.evidence_refs) == 2
    assert store.get("K-NOPE") is None

    edges = store.edges_from("K-TECH-T1190")
    assert [edge.relation for edge in edges] == ["observed_in"]
    assert store.edges_from("K-TECH-T1190", "detects") == []


def test_search_english_fts(built_store):
    store, _ = built_store
    ids = {node.id for node in store.search(KnowledgeQuery(text="injection"))}
    assert ids == {"K-DETECT-SQLI", "K-VULN-CVE1"}

    ids = {node.id for node in store.search(KnowledgeQuery(text="public-facing"))}
    assert ids == {"K-TECH-T1190"}


def test_search_chinese_fts_and_short_fallback(built_store):
    store, _ = built_store

    # 三字以上走 trigram 分词。
    ids = {node.id for node in store.search(KnowledgeQuery(text="序列化"))}
    assert "K-CASE-CN1" in ids

    # 两字无法使用 trigram，回退 LIKE。
    ids = {node.id for node in store.search(KnowledgeQuery(text="注入"))}
    assert ids == {"K-VULN-CVE1"}


def test_search_returns_nodes(built_store):
    store, _ = built_store
    result = store.search(KnowledgeQuery())
    assert all(isinstance(node, Node) for node in result)
    assert len(result) == 6


def test_status_then_confidence_ordering(built_store):
    store, _ = built_store
    ids = [node.id for node in store.search(KnowledgeQuery())]
    assert ids == [
        "K-TECH-T1190",
        "K-DETECT-SQLI",
        "K-VULN-CVE1",
        "K-CASE-CN1",
        "K-CLAIM-REFUTED",
        "K-LESSON-OLD",
    ]


def test_limit(built_store):
    store, _ = built_store
    assert len(store.search(KnowledgeQuery(limit=2))) == 2
    assert store.search(KnowledgeQuery(limit=0)) == []


def test_hard_filters(built_store):
    store, _ = built_store

    assert [n.id for n in store.search(KnowledgeQuery(types=("case",)))] == ["K-CASE-CN1"]
    assert [n.id for n in store.search(KnowledgeQuery(domains=("awd",)))] == ["K-LESSON-OLD"]
    assert {n.id for n in store.search(KnowledgeQuery(statuses=("verified",)))} == {
        "K-TECH-T1190",
        "K-DETECT-SQLI",
    }
    assert [n.id for n in store.search(KnowledgeQuery(tags=("rce",)))] == ["K-TECH-T1190"]


def test_tags_use_word_boundary(built_store):
    store, _ = built_store
    assert store.search(KnowledgeQuery(tags=("we",))) == []
    assert store.search(KnowledgeQuery(tags=("web", "rce")))[0].id == "K-TECH-T1190"


def test_multiple_tags_are_ored(built_store):
    store, _ = built_store
    ids = {node.id for node in store.search(KnowledgeQuery(tags=("rce", "paper")))}
    assert ids == {"K-TECH-T1190", "K-CLAIM-REFUTED"}


def test_taxonomy_id_filters(built_store):
    store, _ = built_store

    assert [n.id for n in store.search(KnowledgeQuery(attack_ids=("T1190",)))] == ["K-TECH-T1190"]
    assert [n.id for n in store.search(KnowledgeQuery(attack_ids=("attack:T1190",)))] == [
        "K-TECH-T1190"
    ]
    assert [n.id for n in store.search(KnowledgeQuery(cwe_ids=("CWE-22",)))] == ["K-TECH-T1190"]
    assert [n.id for n in store.search(KnowledgeQuery(cwe_ids=("cwe:22",)))] == ["K-TECH-T1190"]
    assert [n.id for n in store.search(KnowledgeQuery(cve_ids=("CVE-2017-9841",)))] == [
        "K-VULN-CVE1"
    ]
    assert [n.id for n in store.search(KnowledgeQuery(osv_ids=("OSV-2020-1",)))] == [
        "K-VULN-CVE1"
    ]


def test_unknown_filters_return_empty(built_store):
    store, _ = built_store
    assert store.search(KnowledgeQuery(text="不存在的词")) == []
    assert store.search(KnowledgeQuery(attack_ids=("T9999",))) == []
    assert store.search(KnowledgeQuery(cve_ids=("CVE-1999-0001",))) == []


def test_like_wildcards_are_escaped(built_store):
    store, _ = built_store
    # 若 % 没转义，会匹配全部节点。
    assert store.search(KnowledgeQuery(text="%")) == []


def test_stats(built_store):
    store, _ = built_store
    stats = store.stats()
    assert stats["nodes"] == 6
    assert stats["edges"] == 2
    assert stats["node_count"] == 6
    assert stats["edge_count"] == 2
    assert stats["by_type"] == {
        "case": 1,
        "claim": 1,
        "detection": 1,
        "lesson": 1,
        "technique": 1,
        "vulnerability": 1,
    }
    assert stats["by_domain"] == {
        "academic": 1,
        "awd": 1,
        "case": 1,
        "engineering": 2,
        "oss": 1,
    }
    assert stats["by_status"]["verified"] == 2


def test_iter_nodes(built_store):
    store, _ = built_store
    assert [node.id for node in store.iter_nodes()] == sorted(
        node.id for node in store.iter_nodes()
    )


def test_build_is_idempotent(tmp_path, sample_nodes, sample_edges):
    path = tmp_path / "idempotent.sqlite3"
    first = KnowledgeStore.build(sample_nodes, sample_edges, meta={"a": 1}, path=path)
    first_id = first.build_meta()["build_id"]
    first.close()

    second = KnowledgeStore.build(sample_nodes, sample_edges, meta={"a": 1}, path=path)
    second_id = second.build_meta()["build_id"]
    second.close()

    assert first_id == second_id


def test_rebuild_while_previous_store_is_open(tmp_path, sample_nodes, sample_edges):
    path = tmp_path / "reopen.sqlite3"
    first = KnowledgeStore.build(sample_nodes, sample_edges, path=path)
    try:
        second = KnowledgeStore.build(sample_nodes, sample_edges, path=path)
        try:
            assert first.build_meta()["build_id"] == second.build_meta()["build_id"]
            assert first.get("K-TECH-T1190") is not None
        finally:
            second.close()
    finally:
        first.close()


def test_build_fails_on_invalid_node_without_files(tmp_path):
    path = tmp_path / "invalid.sqlite3"
    bad = {
        "id": "bad-id",
        "type": "technique",
        "domain": "engineering",
        "title": "t",
        "summary": "s",
    }
    with pytest.raises(ValueError, match="id"):
        KnowledgeStore.build([bad], [], path=path)
    assert not path.exists()
    assert not path.with_suffix(".tmp").exists()


def test_build_fails_on_invalid_edge(tmp_path, sample_nodes):
    path = tmp_path / "badege.sqlite3"
    with pytest.raises(ValueError, match="relation"):
        KnowledgeStore.build(
            sample_nodes,
            [Edge(src="K-TECH-T1190", dst="K-CASE-CN1", relation="unknown")],
            path=path,
        )
    assert not path.exists()


def test_build_cleans_tmp_on_midway_failure(tmp_path, sample_nodes, sample_edges, monkeypatch):
    path = tmp_path / "boom.sqlite3"

    def boom(*args, **kwargs):
        raise RuntimeError("insert failed")

    monkeypatch.setattr(store_module, "_insert_all", boom)
    with pytest.raises(RuntimeError):
        KnowledgeStore.build(sample_nodes, sample_edges, path=path)
    assert not path.exists()
    assert not path.with_suffix(".tmp").exists()


def test_duplicate_nodes_rejected(tmp_path, sample_nodes):
    path = tmp_path / "dup.sqlite3"
    with pytest.raises(ValueError, match="重复节点"):
        KnowledgeStore.build([sample_nodes[0], sample_nodes[0]], [], path=path)
