"""D3 Trace2Skill 前段管线：抽取、签名、门槛、门禁、冲突标注。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "harness" / "tools"))

import trace2skill as t2s  # noqa: E402


def _event(tool, ok, target="t1", detail="", seq=0, kind="tool_finished"):
    return t2s.Event(kind=kind, tool=tool, ok=ok, target_id=target,
                     detail=detail, evidence_ref=f"run#{seq}")


# --- 抽取 ---------------------------------------------------------------


def test_extract_pairs_matches_same_tool_after_failure():
    events = [
        _event("bash", False, detail="bash: ./run.sh: Permission denied", seq=1),
        _event("bash", True, detail="chmod +x run.sh", seq=2),
    ]
    obs = t2s.extract_pairs(events)
    assert len(obs) == 1
    assert obs[0].error_class == "permission"
    assert obs[0].action == "chmod +x run.sh"
    assert obs[0].evidence_ref == "run#1"


def test_extract_pairs_does_not_pair_a_different_tool_success():
    events = [
        _event("bash", False, detail="exec format error", seq=1),
        _event("python", True, detail="wrote a helper script", seq=2),
    ]
    assert t2s.extract_pairs(events) == []


def test_extract_pairs_keeps_targets_apart():
    events = [
        _event("bash", False, target="t1", detail="permission denied", seq=1),
        _event("bash", True, target="t2", detail="chmod +x", seq=2),
    ]
    assert t2s.extract_pairs(events) == []


def test_normalize_event_reads_the_journal_record_shape():
    raw = {"ts": 1.0, "session_id": "s1", "run_id": "r1", "sequence": 7,
           "kind": "tool_finished",
           "payload": {"name": "bash", "ok": False, "error": "permission denied",
                       "target_id": "box-1"}}
    event = t2s.normalize_event(raw)
    assert event is not None
    assert (event.tool, event.ok, event.target_id) == ("bash", False, "box-1")
    assert event.evidence_ref == "s1#r1#7"


def test_normalize_event_skips_records_without_tool_or_target():
    assert t2s.normalize_event({"kind": "tool_started", "payload": {"name": "bash"}}) is None


# --- 签名与聚类 ---------------------------------------------------------


def test_signature_is_whitespace_and_case_insensitive():
    assert t2s.signature("  BASH ", "Permission Denied", "chmod   +x") == \
        t2s.signature("bash", "permission denied", "chmod +x")


def test_cluster_dedupes_the_same_target_but_not_across_targets():
    obs = [
        t2s.Observation("bash", "permission", "chmod +x", "t1", "e1"),
        t2s.Observation("bash", "permission", "chmod +x", "t1", "e2"),
        t2s.Observation("bash", "permission", "chmod +x", "t2", "e3"),
    ]
    groups = t2s.cluster(obs)
    key = t2s.signature("bash", "permission", "chmod +x")
    assert len(groups[key]) == 2


def test_gate_requires_three_distinct_targets():
    key = t2s.signature("bash", "permission", "chmod +x")
    two = t2s.gate({key: [t2s.Observation("bash", "permission", "chmod +x", "t1", "e1"),
                          t2s.Observation("bash", "permission", "chmod +x", "t2", "e2")]})
    assert two == []
    three = t2s.gate({key: [t2s.Observation("bash", "permission", "chmod +x", "t1", "e1"),
                            t2s.Observation("bash", "permission", "chmod +x", "t2", "e2"),
                            t2s.Observation("bash", "permission", "chmod +x", "t3", "e3")]})
    assert len(three) == 1


# --- A1：每张卡带 >=3 个不同来源 + 适用条件 ------------------------------


def test_a1_every_card_carries_three_sources_and_conditions():
    obs = [t2s.Observation("bash", "exec_format", "chmod +x", f"box-{i}", f"run#{i}")
           for i in range(3)]
    card = t2s.build_cards([(t2s.signature("bash", "exec_format", "chmod +x"), obs)])[0]
    assert len(card.sources) == 3
    assert len(card.targets) == 3
    assert card.applicability.strip()
    assert card.not_applicable.strip()
    assert t2s.rule_validate(card).ok
    markdown = card.to_markdown()
    assert "- sources:" in markdown
    assert "- applicable_when:" in markdown


def test_a1_a_card_built_with_short_sources_is_rejected():
    obs = [t2s.Observation("bash", "permission", "chmod +x", "t1", "e1")]
    card = t2s.build_cards([(t2s.signature("bash", "permission", "chmod +x"), obs)])[0]
    verdict = t2s.rule_validate(card)
    assert not verdict.ok
    assert any("targets<3" in issue for issue in verdict.issues)


# --- A2：validation 未过 0 入库 -----------------------------------------


def test_a2_a_failing_validator_writes_nothing(tmp_path):
    obs = [t2s.Observation("bash", "permission", "chmod +x", f"box-{i}", f"run#{i}")
           for i in range(3)]
    cards = t2s.build_cards([(t2s.signature("bash", "permission", "chmod +x"), obs)])
    written, rejected = t2s.write_incoming(
        tmp_path, cards, validator=lambda card: t2s.ValidationResult(False, ("model says no",)))
    assert written == []
    assert len(rejected) == 1
    assert not list(tmp_path.iterdir())


def test_a2_writer_rechecks_even_without_a_validator(tmp_path):
    card = t2s.SkillCard(slug="under-sourced", title="bad", theme="bash",
                         error_class="permission", action="chmod +x",
                         applicability="", not_applicable="", sources=["e1"], targets=["t1"])
    written, rejected = t2s.write_incoming(tmp_path, [card])
    assert written == []
    assert len(rejected) == 1


def test_a2_redaction_blocks_flag_like_and_instance_addresses():
    card = t2s.SkillCard(slug="leaky", title="leak", theme="bash",
                         error_class="auth", action="curl https://box.example.com",
                         applicability="any", not_applicable="none",
                         sources=["e1", "e2", "e3"], targets=["t1", "t2", "t3"])
    verdict = t2s.rule_validate(card)
    assert not verdict.ok
    assert "instance address" in verdict.issues

    card.action = "flag: CTF{not-a-real-flag}"
    verdict = t2s.rule_validate(card)
    assert not verdict.ok
    assert "flag-like secret" in verdict.issues


# --- 合并与冲突 ---------------------------------------------------------


def test_merge_theme_flags_conflicting_actions_instead_of_overwriting():
    obs_a = [t2s.Observation("bash", "timeout", "raise the timeout", f"b{i}", f"e{i}")
             for i in range(3)]
    obs_b = [t2s.Observation("bash", "timeout", "split the input", f"b{i}", f"f{i}")
             for i in range(3)]
    cards = t2s.build_cards([
        (t2s.signature("bash", "timeout", "raise the timeout"), obs_a),
        (t2s.signature("bash", "timeout", "split the input"), obs_b),
    ])
    patches = t2s.merge_theme(cards)
    assert len(patches) == 1
    assert len(patches[0].cards) == 2
    assert patches[0].conflicts


# --- Hypothesis：纯函数性质 ---------------------------------------------


@given(st.text(min_size=0, max_size=200))
@settings(max_examples=80, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_classify_error_always_returns_a_known_class(text):
    assert t2s.classify_error(text) in t2s.ERROR_CLASSES


@given(st.text(), st.text(), st.text())
@settings(max_examples=60, deadline=None)
def test_signature_is_stable_under_extra_whitespace_and_case(tool, err, action):
    base = t2s.signature(tool, err, action)
    padded = t2s.signature(f"  {tool.upper()}  ", f"\t{err}\n", f" {action} ")
    assert base == padded


@given(st.integers(min_value=1, max_value=5))
@settings(max_examples=60, deadline=None)
def test_gate_never_accepts_fewer_than_min_targets(k):
    key = t2s.signature("bash", "timeout", "retry")
    obs = [t2s.Observation("bash", "timeout", "retry", f"t{i}", f"e{i}") for i in range(k)]
    accepted = t2s.gate({key: obs})
    assert bool(accepted) == (k >= t2s.MIN_TARGETS)


@given(st.lists(st.text(min_size=1, max_size=20), min_size=1, max_size=10))
@settings(max_examples=50, deadline=None)
def test_cluster_never_grows_beyond_input(targets):
    obs = [t2s.Observation("bash", "other", "retry", target, f"e{i}")
           for i, target in enumerate(targets)]
    groups = t2s.cluster(obs)
    total = sum(len(items) for items in groups.values())
    assert total <= len(obs)
    assert len({(item.signature, item.target_id) for items in groups.values() for item in items}) == total
