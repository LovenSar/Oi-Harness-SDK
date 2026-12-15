"""ingest.py 的收集、脱敏与去重测试。"""

from __future__ import annotations

import json
from pathlib import Path

from knowledge_engine.ingest import audit_sources, collect_nodes
from knowledge_engine.model import Node, node_id

FIXTURE_FLAG = "FLAG{fixtureflag1234}"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _all_text(node: Node) -> str:
    return "\n".join([node.title, node.summary, node.body, *node.tags])


def test_collect_nodes_counts_and_content(sample_root: Path) -> None:
    nodes, edges, report = collect_nodes(sample_root)
    ids = {node.id for node in nodes}

    assert len(nodes) == 7
    assert len(edges) == 4
    assert report.nodes == 7
    assert report.edges == 4
    assert report.skipped == 1  # bad.json 缺少 title
    assert report.blocked == 1  # 私钥技能
    assert report.redactions == 3
    assert report.errors

    assert "K-RECIPE-skill-demo-skill" in ids
    assert "K-RECIPE-skill-demo-skill-r1" in ids
    assert "K-RECIPE-method-card-web" in ids
    assert "K-LESSON-playbook" in ids
    assert "K-TECHNIQUE-single-form" in ids
    assert "K-RECIPE-list-form" in ids
    assert "K-RECIPE-demo-record" in ids

    # 禁止目录与私钥技能不得进入索引。
    assert "K-TECHNIQUE-ignored-blocked" not in ids
    assert "K-RECIPE-skill-private-skill" not in ids


def test_skill_node_fields(sample_root: Path) -> None:
    nodes, _, _ = collect_nodes(sample_root)
    by_id = {node.id: node for node in nodes}
    skill = by_id["K-RECIPE-skill-demo-skill"]

    assert skill.id == node_id("recipe", "skill-demo-skill")
    assert skill.type == "recipe"
    assert skill.domain == "engineering"
    assert skill.status == "inferred"
    assert skill.confidence == 0.6
    assert "demo-skill" in skill.tags
    assert "source:knowledge-skill" in skill.tags
    assert "CWE-79" in skill.tags
    assert "T1190" in skill.tags
    assert skill.title == "demo-skill"
    assert skill.taxonomy == {"attack": ["T1190"], "cwe": ["CWE-79"]}


def test_recipe_child_edge(sample_root: Path) -> None:
    nodes, edges, _ = collect_nodes(sample_root)
    ids = {node.id for node in nodes}
    child = node_id("recipe", "skill-demo-skill-r1")
    assert child in ids

    edge = next(edge for edge in edges if edge.src == child)
    assert edge.dst == node_id("recipe", "skill-demo-skill")
    assert edge.relation == "derived_from"
    assert edge.status == "inferred"


def test_flags_are_redacted(sample_root: Path) -> None:
    nodes, _, _ = collect_nodes(sample_root)
    for node in nodes:
        assert FIXTURE_FLAG not in _all_text(node)
    combined = "\n".join(_all_text(node) for node in nodes)
    assert "[REDACTED:flag]" in combined


def test_lesson_classification_and_confidence(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write(
        root / "knowledge" / "skills" / "vuln-knowledge-base" / "SKILL.md",
        "---\nname: vuln-knowledge-base\ndescription: lessons\n---\nbody\n",
    )
    write(
        root / "knowledge" / "skills" / "breakthrough-hints" / "SKILL.md",
        "---\nname: 全局反思突破口\ndescription: hints\n---\nbody\n",
    )
    nodes, _, _ = collect_nodes(root)
    by_id = {node.id: node for node in nodes}

    vuln = by_id[node_id("lesson", "skill-vuln-knowledge-base")]
    assert vuln.type == "lesson"
    assert vuln.confidence == 0.7

    breakthrough = by_id[node_id("lesson", "skill-breakthrough-hints")]
    assert breakthrough.type == "lesson"
    assert breakthrough.confidence == 0.6
    assert breakthrough.title == "全局反思突破口"


def test_duplicate_id_identical_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    node = {
        "id": "K-RECIPE-dupe",
        "type": "recipe",
        "domain": "engineering",
        "title": "Dupe",
        "summary": "",
    }
    payload = json.dumps(node, ensure_ascii=False)
    write(root / "knowledge" / "records" / "a.json", payload)
    write(root / "knowledge" / "records" / "b.json", payload)

    nodes, _, report = collect_nodes(root)
    assert [item.id for item in nodes] == ["K-RECIPE-dupe"]
    assert report.skipped == 1
    assert not report.errors


def test_duplicate_id_conflict_reports_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    first = {
        "id": "K-RECIPE-dupe",
        "type": "recipe",
        "domain": "engineering",
        "title": "First",
        "summary": "",
    }
    second = dict(first, title="Second")
    write(
        root / "knowledge" / "records" / "a.json",
        json.dumps(first, ensure_ascii=False),
    )
    write(
        root / "knowledge" / "records" / "b.json",
        json.dumps(second, ensure_ascii=False),
    )

    nodes, _, report = collect_nodes(root)
    assert [item.title for item in nodes] == ["First"]
    assert report.skipped == 1
    assert any("重复 id" in message for message in report.errors)


def test_invalid_json_reported(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    write(root / "knowledge" / "records" / "broken.json", "{not json")
    nodes, edges, report = collect_nodes(root)
    assert nodes == []
    assert edges == []
    assert any("JSON 解析失败" in message for message in report.errors)


def test_no_adapters_only_reads_records_and_mappings(sample_root: Path) -> None:
    nodes, edges, _ = collect_nodes(sample_root, include_adapters=False)
    ids = {node.id for node in nodes}
    assert ids == {
        "K-RECIPE-demo-record",
        "K-TECHNIQUE-single-form",
        "K-RECIPE-list-form",
    }
    assert len(edges) == 3


def test_audit_reports_sensitive_and_blocked(sample_root: Path) -> None:
    result = audit_sources(sample_root)

    assert result["files"] > 0
    kinds = {hit["kind"] for hit in result["sensitive"]}
    assert "flag" in kinds
    assert "private_key" in kinds
    assert any("private-skill" in path for path in result["blocked"])
    assert result["invalid"]
    assert result["duplicate_ids"] == []


def test_audit_duplicate_ids(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    node = {
        "id": "K-RECIPE-dupe",
        "type": "recipe",
        "domain": "engineering",
        "title": "Dupe",
        "summary": "",
    }
    payload = json.dumps(node, ensure_ascii=False)
    write(root / "knowledge" / "records" / "a.json", payload)
    write(root / "knowledge" / "records" / "b.json", payload)

    result = audit_sources(root)
    assert result["duplicate_ids"] == ["K-RECIPE-dupe"]
