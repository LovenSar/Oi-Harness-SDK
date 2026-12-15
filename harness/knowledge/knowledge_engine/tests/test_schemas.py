"""JSON Schema 与模型一致性测试（不依赖 jsonschema 库）。"""

from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path

from knowledge_engine.model import DOMAINS, EDGE_RELATIONS, NODE_TYPES, STATUSES, Edge, Node
from knowledge_engine.query import KnowledgeQuery

SCHEMA_DIR = Path(__file__).resolve().parents[2] / "schemas"


def _load(name: str) -> dict:
    return json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))


def test_schema_files_are_valid_json_schema_draft_2020_12():
    for name in ("node.schema.json", "edge.schema.json", "query.schema.json"):
        schema = _load(name)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False


def test_node_schema_matches_model_fields():
    schema = _load("node.schema.json")
    assert set(schema["required"]) == {"id", "type", "domain", "title", "summary"}
    assert set(schema["properties"]) == {item.name for item in fields(Node)}
    assert set(schema["properties"]["type"]["enum"]) == NODE_TYPES
    assert set(schema["properties"]["domain"]["enum"]) == DOMAINS
    assert set(schema["properties"]["status"]["enum"]) == STATUSES


def test_edge_schema_matches_model_fields():
    schema = _load("edge.schema.json")
    assert set(schema["required"]) == {"src", "dst", "relation"}
    assert set(schema["properties"]) == {item.name for item in fields(Edge)}
    assert set(schema["properties"]["relation"]["enum"]) == EDGE_RELATIONS
    assert set(schema["properties"]["status"]["enum"]) == STATUSES


def test_query_schema_matches_model_fields():
    schema = _load("query.schema.json")
    assert set(schema["properties"]) == {item.name for item in fields(KnowledgeQuery)}
    assert "required" not in schema
    assert set(schema["properties"]["types"]["items"]["enum"]) == NODE_TYPES
    assert set(schema["properties"]["domains"]["items"]["enum"]) == DOMAINS
    assert set(schema["properties"]["statuses"]["items"]["enum"]) == STATUSES


def test_schema_defaults_match_model_defaults():
    node_defaults = {
        "status": Node(
            id="K-X-1", type="case", domain="case", title="t", summary="s"
        ).status,
        "confidence": Node(
            id="K-X-1", type="case", domain="case", title="t", summary="s"
        ).confidence,
        "schema_version": Node(
            id="K-X-1", type="case", domain="case", title="t", summary="s"
        ).schema_version,
    }
    schema = _load("node.schema.json")["properties"]
    assert schema["status"]["default"] == node_defaults["status"]
    assert schema["confidence"]["default"] == node_defaults["confidence"]
    assert schema["schema_version"]["default"] == node_defaults["schema_version"]
    assert _load("query.schema.json")["properties"]["limit"]["default"] == 10
