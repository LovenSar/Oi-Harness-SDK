"""本任务测试专用的共享 fixture。

注意：knowledge_engine/tests/conftest.py 由并行代理维护，这里不占用它；
需要 fixture 的测试模块显式导入本模块中的同名对象即可。
"""

from __future__ import annotations

import pytest

from knowledge_engine import Edge, KnowledgeStore, Node


def make_sample_nodes() -> list[Node]:
    return [
        Node(
            id="K-TECH-T1190",
            type="technique",
            domain="engineering",
            title="Exploit Public-Facing Application",
            summary="公网应用利用入口",
            body="ATT&CK T1190 的实战要点",
            tags=("web", "rce"),
            taxonomy={"attack": ["T1190"], "cwe": ["CWE-22"]},
            status="verified",
            confidence=0.8,
            evidence_refs=({"path": "a.md"}, {"path": "b.md"}),
            updated_at="2025-03-01",
        ),
        Node(
            id="K-VULN-CVE1",
            type="vulnerability",
            domain="oss",
            title="CVE-2017-9841 PHP unit test RCE",
            summary="SQL 注入与远程代码执行",
            tags=("web", "injection"),
            taxonomy={
                "cve": ["CVE-2017-9841"],
                "cwe": ["CWE-89"],
                "osv": ["OSV-2020-1"],
            },
            status="inferred",
            confidence=0.95,
            updated_at="2024-01-01",
        ),
        Node(
            id="K-CASE-CN1",
            type="case",
            domain="case",
            title="反序列化漏洞利用链",
            summary="Java 反序列化实战",
            body="从 gadget 到命令执行",
            tags=("web", "反序列化"),
            taxonomy={"cwe": ["CWE-502"]},
            status="raw",
            confidence=0.9,
            updated_at="2025-01-01",
        ),
        Node(
            id="K-LESSON-OLD",
            type="lesson",
            domain="awd",
            title="过时的 AWD 经验",
            summary="仅作历史记录",
            tags=("web",),
            status="deprecated",
            confidence=1.0,
            updated_at="2026-01-01",
        ),
        Node(
            id="K-DETECT-SQLI",
            type="detection",
            domain="engineering",
            title="SQL injection detection rule",
            summary="检测 union select 模式",
            body="sigma rule for web logs",
            tags=("detection",),
            status="verified",
            confidence=0.5,
            updated_at="2023-01-01",
        ),
        Node(
            id="K-CLAIM-REFUTED",
            type="claim",
            domain="academic",
            title="A refuted claim",
            summary="已被反驳的结论",
            tags=("paper",),
            status="refuted",
            confidence=0.99,
            updated_at="2022-01-01",
        ),
    ]


def make_sample_edges() -> list[Edge]:
    return [
        Edge(
            src="K-TECH-T1190",
            dst="K-CASE-CN1",
            relation="observed_in",
            status="verified",
            confidence=0.7,
        ),
        Edge(
            src="K-DETECT-SQLI",
            dst="K-VULN-CVE1",
            relation="detects",
            status="inferred",
            confidence=0.6,
        ),
    ]


@pytest.fixture()
def sample_nodes() -> list[Node]:
    return make_sample_nodes()


@pytest.fixture()
def sample_edges() -> list[Edge]:
    return make_sample_edges()


@pytest.fixture()
def built_store(tmp_path):
    path = tmp_path / "knowledge.sqlite3"
    store = KnowledgeStore.build(
        make_sample_nodes(), make_sample_edges(), meta={"source": "pytest"}, path=path
    )
    try:
        yield store, path
    finally:
        store.close()
