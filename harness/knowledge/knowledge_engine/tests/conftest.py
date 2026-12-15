"""知识引擎测试的临时仓库夹具。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURE_FLAG = "FLAG{fixtureflag1234}"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def sample_root(tmp_path: Path) -> Path:
    """构造一个包含全部数据源类型的最小仓库。"""
    root = tmp_path / "repo"

    bundle = {
        "nodes": [
            {
                "id": "K-RECIPE-demo-record",
                "type": "recipe",
                "domain": "engineering",
                "title": "Demo Record",
                "summary": "record summary",
                "body": f"record body leaks {FIXTURE_FLAG}",
                "tags": ["demo-record"],
                "status": "raw",
                "confidence": 0.5,
            }
        ],
        "edges": [
            {
                "src": "K-RECIPE-demo-record",
                "dst": "K-RECIPE-skill-demo-skill",
                "relation": "derived_from",
                "status": "inferred",
                "confidence": 0.5,
            }
        ],
    }
    write(
        root / "knowledge" / "records" / "bundle.json",
        json.dumps(bundle, ensure_ascii=False),
    )

    single = {
        "id": "K-TECHNIQUE-single-form",
        "type": "technique",
        "domain": "engineering",
        "title": "Single Form",
        "summary": "",
    }
    write(
        root / "knowledge" / "records" / "single.json",
        json.dumps(single, ensure_ascii=False),
    )

    listed = [
        {
            "id": "K-RECIPE-list-form",
            "type": "recipe",
            "domain": "engineering",
            "title": "List Form",
            "summary": "",
        }
    ]
    write(
        root / "knowledge" / "records" / "list.json",
        json.dumps(listed, ensure_ascii=False),
    )

    # 缺少 title，校验应拒绝。
    bad = {
        "id": "K-RECIPE-bad",
        "type": "recipe",
        "domain": "engineering",
        "summary": "no title",
    }
    write(
        root / "knowledge" / "records" / "bad.json",
        json.dumps(bad, ensure_ascii=False),
    )

    # 禁止目录，不应被读取。
    ignored = {
        "id": "K-TECHNIQUE-ignored-blocked",
        "type": "technique",
        "domain": "engineering",
        "title": "Ignored",
        "summary": "",
    }
    write(
        root / "knowledge" / "records" / "runs-native" / "ignored.json",
        json.dumps(ignored, ensure_ascii=False),
    )

    write(
        root / "knowledge" / "mappings" / "links.jsonl",
        "\n".join(
            [
                json.dumps(
                    {
                        "src": "K-RECIPE-skill-demo-skill",
                        "dst": "K-RECIPE-method-card-web",
                        "relation": "cites",
                        "status": "inferred",
                        "confidence": 0.5,
                    }
                ),
                json.dumps(
                    {
                        "src": "K-LESSON-playbook",
                        "dst": "K-RECIPE-skill-demo-skill",
                        "relation": "supports",
                        "status": "inferred",
                        "confidence": 0.5,
                    }
                ),
            ]
        )
        + "\n",
    )

    write(
        root / "knowledge" / "skills" / "demo-skill" / "SKILL.md",
        "---\n"
        "name: demo-skill\n"
        f"description: A demo skill leaking {FIXTURE_FLAG}\n"
        "---\n"
        "# Demo Skill\n"
        "\n"
        f"Use CWE-79 and ATT&CK T1190. Again {FIXTURE_FLAG}.\n",
    )
    write(
        root / "knowledge" / "skills" / "demo-skill" / "recipes" / "r1.md",
        "# Child Recipe\n\nchild body mentions CWE-89.\n",
    )

    write(
        root / "knowledge" / "skills" / "private-skill" / "SKILL.md",
        "---\nname: private-skill\ndescription: contains a key\n---\n"
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAfixture\n"
        "-----END RSA PRIVATE KEY-----\n",
    )

    write(
        root / "knowledge" / "method_cards" / "web.md",
        "# Web Method Card\n\nReference CWE-89.\n",
    )

    write(root / "PLAYBOOK.md", "# Demo Playbook\n\nplaybook body.\n")
    return root
