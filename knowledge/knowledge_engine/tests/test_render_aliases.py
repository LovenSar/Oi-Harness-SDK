"""平台标签到技能名的同义映射测试。"""

from __future__ import annotations

from pathlib import Path

from knowledge_engine.model import Node
from knowledge_engine.render import render_for_snapshot
from knowledge_engine.store import KnowledgeStore


def _store(tmp_path: Path, node_id: str, skill_tag: str) -> KnowledgeStore:
    store = KnowledgeStore.build(
        [
            Node(
                id=node_id,
                type="recipe",
                domain="engineering",
                title=skill_tag,
                summary="fixture",
                tags=(skill_tag,),
                status="inferred",
                confidence=0.6,
            )
        ],
        [],
        path=tmp_path / "index.sqlite3",
    )
    return store


def test_origin_trust_maps_to_origin_gate(tmp_path: Path) -> None:
    store = _store(
        tmp_path, "K-RECIPE-skill-origin-gate", "origin-gate"
    )
    try:
        text = render_for_snapshot(
            {
                "category": "web",
                "title": "WidgetGrid",
                "tags": ["origin_trust"],
            },
            store=store,
        )
    finally:
        store.close()
    assert "K-RECIPE-skill-origin-gate" in text


def test_2fa_bypass_maps_to_weak_auth(tmp_path: Path) -> None:
    store = _store(tmp_path, "K-RECIPE-skill-weak-auth", "weak-auth")
    try:
        text = render_for_snapshot(
            {
                "category": "web",
                "title": "AuthRelay",
                "tags": ["2fa_bypass"],
            },
            store=store,
        )
    finally:
        store.close()
    assert "K-RECIPE-skill-weak-auth" in text


def test_agentic_ai_maps_to_ai_card(tmp_path: Path) -> None:
    store = _store(tmp_path, "K-RECIPE-method-card-ai", "ai")
    try:
        text = render_for_snapshot(
            {
                "category": "web",
                "title": "TravelMate",
                "tags": ["agentic_ai", "prompt_injection"],
            },
            store=store,
        )
    finally:
        store.close()
    assert "K-RECIPE-method-card-ai" in text
