"""快照渲染测试，重点覆盖 fail-open 与预算。"""

from __future__ import annotations

from knowledge_engine.render import HEADER, ROLE_BUDGETS, render_for_snapshot
from knowledge_engine.tests._support import built_store  # noqa: F401


def test_role_budgets_contract():
    assert ROLE_BUDGETS == {
        "planner": 1500,
        "worker": 3000,
        "analyst": 1000,
        "leader": 3000,
        "scout": 1200,
    }


def test_no_index_returns_empty(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert render_for_snapshot({"title": "SQL injection"}) == ""


def test_no_hits_returns_empty(built_store):
    store, _ = built_store
    assert render_for_snapshot({"title": "zzzzzzzzzz"}, store=store) == ""


def test_empty_snapshot_returns_empty(built_store):
    store, _ = built_store
    assert render_for_snapshot({}, store=store) == ""


def test_english_hits(built_store):
    store, _ = built_store
    text = render_for_snapshot({"title": "SQL injection"}, store=store)
    assert text.startswith(HEADER)
    assert "K-DETECT-SQLI" in text
    assert "\n- [" in text


def test_chinese_description_hits(built_store):
    store, _ = built_store
    text = render_for_snapshot({"description": "反序列化漏洞利用链"}, store=store)
    assert "K-CASE-CN1" in text


def test_attack_id_derived_from_title(built_store):
    store, _ = built_store
    text = render_for_snapshot({"title": "T1190 exploit"}, store=store)
    assert "K-TECH-T1190" in text


def test_cwe_id_derived_from_tags(built_store):
    store, _ = built_store
    text = render_for_snapshot(
        {"name": "gadget", "tags": ["CWE-502", "java"]}, store=store
    )
    assert "K-CASE-CN1" in text


def test_max_chars_budget(built_store):
    store, _ = built_store
    text = render_for_snapshot({"title": "SQL injection"}, store=store, max_chars=250)
    assert len(text) <= 250
    assert render_for_snapshot(
        {"title": "SQL injection"}, store=store, max_chars=10
    ) == ""


def test_role_budget_applies(built_store):
    store, _ = built_store
    text = render_for_snapshot({"title": "SQL injection"}, role="analyst", store=store)
    assert len(text) <= ROLE_BUDGETS["analyst"]


def test_store_exception_fails_open():
    class Boom:
        def search(self, query):
            raise RuntimeError("boom")

        def close(self):
            raise RuntimeError("close boom")

    assert render_for_snapshot({"title": "SQL injection"}, store=Boom()) == ""


def test_provided_store_is_not_closed(built_store):
    store, _ = built_store
    render_for_snapshot({"title": "SQL injection"}, store=store)
    assert store.get("K-DETECT-SQLI") is not None
