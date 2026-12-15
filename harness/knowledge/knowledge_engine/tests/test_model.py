"""模型、校验与编号生成测试。"""

from __future__ import annotations

import re

import pytest

from knowledge_engine.model import (
    DOMAINS,
    EDGE_RELATIONS,
    NODE_TYPES,
    STATUSES,
    Edge,
    Node,
    node_id,
    validate_edge_dict,
    validate_edge_dict as validate_edge,
    validate_node_dict,
)


def _valid_node() -> dict:
    return Node(
        id="K-TECH-T1190",
        type="technique",
        domain="engineering",
        title="Exploit Public-Facing Application",
        summary="摘要",
        body="正文",
        tags=("web", "rce"),
        taxonomy={"attack": ["T1190"]},
        status="verified",
        confidence=0.8,
        source={"kind": "manual"},
        evidence_refs=({"path": "a.md"},),
        created_at="2026-01-01",
        updated_at="2026-01-02",
        schema_version=1,
    ).to_dict()


def test_constants_match_contract():
    assert "technique" in NODE_TYPES and len(NODE_TYPES) == 15
    assert "awd" in DOMAINS
    assert "verified" in STATUSES
    assert "observed_in" in EDGE_RELATIONS


def test_node_roundtrip_preserves_fields():
    data = _valid_node()
    node = Node.from_dict(data)
    assert node == Node.from_dict(node.to_dict())
    assert node.tags == ("web", "rce")
    assert node.evidence_refs == ({"path": "a.md"},)
    assert node.to_dict()["tags"] == ["web", "rce"]


def test_node_from_dict_defaults():
    node = Node.from_dict({"id": "K-X-1", "type": "case", "domain": "case", "title": "t", "summary": "s"})
    assert node.body == ""
    assert node.tags == ()
    assert node.status == "raw"
    assert node.confidence == 0.5
    assert node.schema_version == 1


def test_validate_valid_node():
    assert validate_node_dict(_valid_node()) == []


@pytest.mark.parametrize("field", ["id", "type", "domain", "title", "summary"])
def test_validate_node_missing_required(field):
    data = _valid_node()
    del data[field]
    errors = validate_node_dict(data)
    assert any(field in item for item in errors)


def test_validate_node_rejects_null_required():
    data = _valid_node()
    data["summary"] = None
    assert any("summary" in item for item in validate_node_dict(data))


def test_validate_node_type_and_domain_enums():
    data = _valid_node()
    data["type"] = "unknown"
    data["domain"] = "web"
    errors = validate_node_dict(data)
    assert any("type" in item for item in errors)
    assert any("domain" in item for item in errors)


def test_validate_node_confidence_range():
    data = _valid_node()
    data["confidence"] = 1.5
    assert any("confidence" in item for item in validate_node_dict(data))
    data["confidence"] = True
    assert any("confidence" in item for item in validate_node_dict(data))
    data["confidence"] = "0.5"
    assert any("confidence" in item for item in validate_node_dict(data))


def test_validate_node_id_pattern():
    data = _valid_node()
    data["id"] = "TECH-T1190"
    assert any("id" in item for item in validate_node_dict(data))
    data["id"] = "K-"
    assert any("id" in item for item in validate_node_dict(data))


def test_validate_node_tags_and_taxonomy_types():
    data = _valid_node()
    data["tags"] = "web"
    data["taxonomy"] = ["attack"]
    errors = validate_node_dict(data)
    assert any("tags" in item for item in errors)
    assert any("taxonomy" in item for item in errors)

    data["tags"] = ["web", 1]
    data["taxonomy"] = {}
    assert any("tags" in item for item in validate_node_dict(data))


def test_validate_node_non_mapping():
    assert validate_node_dict(None)  # type: ignore[arg-type]


def test_edge_roundtrip_and_validation():
    edge = Edge(
        src="K-A-1",
        dst="K-B-2",
        relation="requires",
        status="inferred",
        confidence=0.6,
        evidence_refs=({"path": "e.md"},),
    )
    assert Edge.from_dict(edge.to_dict()) == edge
    assert validate_edge_dict(edge.to_dict()) == []

    data = edge.to_dict()
    del data["dst"]
    assert any("dst" in item for item in validate_edge_dict(data))

    data = edge.to_dict()
    data["relation"] = "not-a-relation"
    assert any("relation" in item for item in validate_edge_dict(data))

    data = edge.to_dict()
    data["confidence"] = -0.1
    assert any("confidence" in item for item in validate_edge_dict(data))


def test_validate_edge_rejects_empty_endpoint():
    data = Edge(src="K-A-1", dst="K-B-2", relation="requires").to_dict()
    data["src"] = "   "
    assert any("src" in item for item in validate_edge(data))


def test_node_id_basic_and_uppercase_kind():
    assert node_id("technique", "T1190") == "K-TECHNIQUE-T1190"
    assert node_id("awd scenario", "CVE/2024:1234") == "K-AWD-SCENARIO-CVE-2024:1234"


def test_node_id_keeps_allowed_characters():
    result = node_id("case", "a.b_c:d-e")
    assert result == "K-CASE-a.b_c:d-e"
    assert re.fullmatch(r"K-[A-Za-z0-9][A-Za-z0-9._:-]*", result)


def test_node_id_truncates_to_120_char_slug():
    result = node_id("case", "a" * 200)
    assert result.startswith("K-CASE-")
    assert len(result[len("K-CASE-"):]) == 120


def test_node_id_rejects_empty_key():
    with pytest.raises(ValueError):
        node_id("case", "")
    with pytest.raises(ValueError):
        node_id("case", "   ")
    with pytest.raises(ValueError):
        node_id("case", "///")
    with pytest.raises(ValueError):
        node_id("", "key")


def test_node_id_result_is_always_valid():
    for key in ("a b", "x/y", "..", "CVE-2020-1"):
        value = node_id("unit test", key)
        assert validate_node_dict(
            {
                "id": value,
                "type": "case",
                "domain": "case",
                "title": "t",
                "summary": "s",
            }
        ) == []
