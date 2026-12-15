"""taxonomy 加载、编号归一化与校验测试。"""

from __future__ import annotations

import json

from knowledge_engine.model import Node
from knowledge_engine.taxonomy import load, normalize_ids, validate_node_taxonomy


def _write(path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _node(taxonomy) -> Node:
    return Node(
        id="K-CASE-1",
        type="case",
        domain="case",
        title="t",
        summary="s",
        taxonomy=taxonomy,
    )


def test_load_missing_root_returns_empty(tmp_path):
    result = load(tmp_path / "nope")
    assert result == {"attack": {}, "cwe": {}, "capec": {}, "versions": {}}


def test_load_extracts_families_and_versions(tmp_path):
    root = tmp_path / "taxonomy"
    root.mkdir()
    _write(
        root / "attack-v20.0.json",
        {
            "version": "20.0",
            "techniques": {"T1190": {"name": "Exploit Public-Facing Application"}},
            "tactics": {"TA0001": {"name": "Initial Access"}},
        },
    )
    _write(
        root / "attack-extra.json",
        {"objects": [{"external_id": "T1000", "name": "extra"}]},
    )
    _write(
        root / "cwe-top25.json",
        {"version": "4.14", "weaknesses": {"CWE-22": {"name": "Path Traversal"}}},
    )
    _write(root / "capec.json", {"version": "3.9", "patterns": {"CAPEC-66": {}}})
    (root / "cwe-broken.json").write_text("{not json", encoding="utf-8")

    result = load(root)
    assert "T1190" in result["attack"]
    assert "TA0001" in result["attack"]
    assert "T1000" in result["attack"]
    assert "CWE-22" in result["cwe"]
    assert "CAPEC-66" in result["capec"]
    assert result["versions"]["attack"] == "20.0"
    assert result["versions"]["cwe"] == "4.14"
    assert result["versions"]["capec"] == "3.9"


def test_load_supports_flat_id_mapping(tmp_path):
    root = tmp_path / "taxonomy"
    root.mkdir()
    _write(root / "cwe-flat.json", {"CWE-79": {"name": "XSS"}, "22": {"name": "traversal"}})
    result = load(root)
    assert "CWE-79" in result["cwe"]
    assert "CWE-22" in result["cwe"]


def test_normalize_ids_nested_dedup_sorted():
    node = _node(
        {
            "attack": {"ids": ["T1190", "t1059.001", "T1190"]},
            "cwe": ["CWE-22", "cwe-502"],
            "cve": "CVE-2017-9841",
            "osv": ["OSV-2020-1", "OSV-2020-1"],
        }
    )
    assert normalize_ids(node) == [
        "attack:T1059.001",
        "attack:T1190",
        "cwe:CWE-22",
        "cwe:CWE-502",
        "cve:CVE-2017-9841",
        "osv:OSV-2020-1",
    ]


def test_normalize_ids_ignores_unrelated_text():
    node = _node({"note": "no identifiers here", "title": "T12345 is not valid"})
    assert normalize_ids(node) == []


def test_normalize_ids_accepts_node_dict():
    node = _node({"attack": ["T1190"]}).to_dict()
    assert normalize_ids(node) == ["attack:T1190"]


def test_validate_known_ids_no_warning(tmp_path):
    root = tmp_path / "taxonomy"
    root.mkdir()
    _write(root / "attack-v1.json", {"techniques": {"T1190": {}}})
    _write(root / "cwe-v1.json", {"weaknesses": {"CWE-22": {}}})
    tax = load(root)

    node = _node({"attack": ["T1190"], "cwe": ["CWE-22"]})
    assert validate_node_taxonomy(node, tax) == []


def test_validate_unknown_ids_warns(tmp_path):
    root = tmp_path / "taxonomy"
    root.mkdir()
    _write(root / "attack-v1.json", {"techniques": {"T1190": {}}})
    _write(root / "cwe-v1.json", {"weaknesses": {"CWE-22": {}}})
    tax = load(root)

    node = _node({"attack": ["T9999"], "cwe": ["CWE-999"]})
    warnings = validate_node_taxonomy(node, tax)
    assert any("T9999" in item for item in warnings)
    assert any("CWE-999" in item for item in warnings)


def test_validate_empty_tax_returns_empty():
    node = _node({"attack": ["T9999"]})
    assert validate_node_taxonomy(node, {}) == []
    assert validate_node_taxonomy(node, {"attack": {}, "cwe": {}}) == []


def test_validate_node_without_ids():
    assert validate_node_taxonomy(_node({}), {"attack": {"T1190": {}}}) == []
