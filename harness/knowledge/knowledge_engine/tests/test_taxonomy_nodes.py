"""taxonomy 节点与映射回写的构建期测试。"""

from __future__ import annotations

import json
from pathlib import Path

from knowledge_engine.ingest import collect_nodes
from knowledge_engine.query import KnowledgeQuery
from knowledge_engine.store import KnowledgeStore


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_taxonomy_nodes_and_mapping_propagation(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    _write(
        knowledge / "taxonomy" / "attack-v20.0.json",
        {
            "version": "20.0",
            "tactics": {"TA0001": {"name": "Initial Access"}},
            "techniques": {
                "T1190": {
                    "name": "Exploit Public-Facing Application",
                    "tactics": ["initial-access"],
                    "subtechnique_of": None,
                }
            },
        },
    )
    _write(
        knowledge / "taxonomy" / "cwe.json",
        {"version": "5.0", "weaknesses": {"CWE-89": {"name": "SQL Injection"}}},
    )
    _write(
        knowledge / "records" / "recipe.json",
        {
            "id": "K-RECIPE-demo",
            "type": "recipe",
            "domain": "engineering",
            "title": "demo",
            "summary": "demo recipe",
            "status": "inferred",
        },
    )
    (knowledge / "mappings").mkdir(parents=True, exist_ok=True)
    (knowledge / "mappings" / "demo.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "src": "K-RECIPE-demo",
                        "dst": "K-WEAKNESS-CWE-89",
                        "relation": "classified_as",
                    }
                ),
                json.dumps(
                    {
                        "src": "K-RECIPE-demo",
                        "dst": "K-TECHNIQUE-T1190",
                        "relation": "implements",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    nodes, edges, report = collect_nodes(tmp_path)
    by_id = {node.id: node for node in nodes}

    assert report.errors == []
    assert "K-TECHNIQUE-T1190" in by_id
    assert "K-WEAKNESS-CWE-89" in by_id
    assert by_id["K-TECHNIQUE-T1190"].domain == "academic"
    assert by_id["K-RECIPE-demo"].taxonomy["mapped"] == [
        "attack:T1190",
        "cwe:CWE-89",
    ]
    assert any(
        edge.src == "K-RECIPE-demo" and edge.relation == "implements"
        for edge in edges
    )

    store = KnowledgeStore.build(nodes, edges, path=tmp_path / "index.sqlite3")
    try:
        hits = store.search(KnowledgeQuery(cwe_ids=("CWE-89",)))
        assert any(node.id == "K-RECIPE-demo" for node in hits)
    finally:
        store.close()
