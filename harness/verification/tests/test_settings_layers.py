"""B7/B8：分层配置（六层）与深合并策略。

覆盖：

1. 六层顺序 plugin < user < project < local < flag < policy，高覆盖低；
2. 标量覆盖（含 None 显式清空）；
3. 对象递归深合并；
4. 数组拼接去重、保序，高层的空数组不能撤销低层值；
5. provenance 记录每个叶子最后来源层/贡献层；
6. 快照深冻结不可变；
7. 非法层/重复层/非映射载荷/坏 JSON 报 SettingsError；
8. Hypothesis 属性：重排输入不影响结果、空层不改结果、幂等、数组保序累加、
   标量胜利。
"""
from __future__ import annotations

import json

import pytest
from hypothesis import given, settings, strategies as st

from oi_core.settings import (
    SETTINGS_LAYER_ORDER,
    SettingsError,
    SettingsLayer,
    load_settings_file,
    resolve_settings,
)


def test_layer_order_is_the_documented_order():
    assert [layer.value for layer in SETTINGS_LAYER_ORDER] == [
        "plugin", "user", "project", "local", "flag", "policy"]


def test_higher_layer_scalar_overrides_lower_in_any_input_order():
    sources = {
        SettingsLayer.POLICY: {"model": "policy-model"},
        "user": {"model": "user-model", "timeout": 10},
        "project": {"model": "project-model"},
    }
    snap = resolve_settings(sources)
    assert snap.values["model"] == "policy-model"
    assert snap.values["timeout"] == 10
    assert snap.provenance["model"] == ("policy",)
    assert snap.provenance["timeout"] == ("user",)


def test_none_is_an_explicit_scalar_that_clears():
    snap = resolve_settings({"user": {"token": "abc"}, "flag": {"token": None}})
    assert snap.values["token"] is None
    assert snap.provenance["token"] == ("flag",)


def test_mappings_merge_recursively_and_provenance_tracks_leaves():
    snap = resolve_settings({
        "plugin": {"a": {"b": 1, "c": {"d": 2}}, "keep": True},
        "local": {"a": {"c": {"e": 3}, "f": 4}},
        "policy": {"a": {"b": 9}},
    })
    assert snap.values["a"]["b"] == 9
    assert snap.values["a"]["c"] == {"d": 2, "e": 3}
    assert snap.values["a"]["f"] == 4
    assert snap.values["keep"] is True
    assert snap.provenance["a.b"] == ("policy",)
    assert snap.provenance["a.c.d"] == ("plugin",)
    assert snap.provenance["a.c.e"] == ("local",)
    assert snap.provenance["a.f"] == ("local",)


def test_arrays_concatenate_dedupe_and_keep_order():
    snap = resolve_settings({
        "user": {"allow": ["read", "write", "read"]},
        "project": {"allow": ["exec", "write"]},
        "flag": {"allow": ["exec", "net"]},
    })
    assert list(snap.values["allow"]) == ["read", "write", "exec", "net"]
    assert snap.provenance["allow"] == ("user", "project", "flag")


def test_empty_array_in_high_layer_cannot_revoke_lower_values():
    snap = resolve_settings({
        "user": {"deny": ["rm -rf"]},
        "policy": {"deny": []},
    })
    assert list(snap.values["deny"]) == ["rm -rf"]
    assert snap.provenance["deny"] == ("user", "policy")


def test_list_dedupe_keeps_type_distinct():
    # True and 1 are equal in Python but are different JSON values.
    snap = resolve_settings({"user": {"flags": [True, 1, "1"]}})
    assert list(snap.values["flags"]) == [True, 1, "1"]


def test_snapshot_is_deep_frozen():
    snap = resolve_settings({"user": {"a": {"b": [1]}, "c": [2]}})
    with pytest.raises(TypeError):
        snap.values["a"]["b"] = 3  # type: ignore[index]
    with pytest.raises(TypeError):
        snap.values["c"][0] = 3  # type: ignore[index]
    with pytest.raises(TypeError):
        snap.values["new"] = 1  # type: ignore[index]


def test_unknown_duplicate_and_bad_payloads_raise_settings_error():
    with pytest.raises(SettingsError):
        resolve_settings({"bogus": {"x": 1}})
    with pytest.raises(SettingsError):
        resolve_settings([("user", {"x": 1}), (SettingsLayer.USER, {"x": 2})])
    with pytest.raises(SettingsError):
        resolve_settings({"user": ["not", "a", "mapping"]})  # type: ignore[dict-item]


def test_load_settings_file_round_trip_and_errors(tmp_path):
    good = tmp_path / "settings.json"
    good.write_text(json.dumps({"a": [1, 2], "b": {"c": True}}), encoding="utf-8")
    assert load_settings_file(good) == {"a": [1, 2], "b": {"c": True}}

    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings_file(bad)

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(SettingsError):
        load_settings_file(broken)

    with pytest.raises(SettingsError):
        load_settings_file(tmp_path / "missing.json")


# --- Hypothesis properties -------------------------------------------------

_leaf = st.one_of(
    st.none(), st.booleans(), st.integers(-100, 100),
    st.text(max_size=6),
)
_array_item = st.one_of(st.integers(0, 5), st.sampled_from(["a", "b", "c"]), st.booleans())
_value = st.recursive(
    _leaf,
    lambda children: st.one_of(
        st.lists(_array_item, max_size=4),
        st.dictionaries(st.text(alphabet="abcd", min_size=1, max_size=2), children, max_size=3),
    ),
    max_leaves=8,
)
_layer_payload = st.dictionaries(
    st.text(alphabet="abcd", min_size=1, max_size=2), _value, max_size=4)
_layers = st.lists(st.sampled_from(list(SettingsLayer)), unique=True, max_size=6)


def _as_sources(order, payloads):
    return {layer: payload for layer, payload in zip(order, payloads)}


@given(order=_layers, payloads=st.lists(_layer_payload, min_size=0, max_size=6))
def test_property_resolution_is_independent_of_input_order(order, payloads):
    raw_pairs = list(zip(order, payloads))
    if not raw_pairs:
        return
    forward = resolve_settings(raw_pairs)
    backward = resolve_settings(list(reversed(raw_pairs)))
    assert forward.values == backward.values
    assert forward.provenance == backward.provenance


@given(payload=_layer_payload)
def test_property_empty_layer_changes_nothing(payload):
    before = resolve_settings({"user": payload})
    after = resolve_settings({"user": payload, "policy": {}})
    assert before.values == after.values


@given(order=_layers, payloads=st.lists(_layer_payload, min_size=1, max_size=6))
def test_property_repeating_highest_layer_is_idempotent(order, payloads):
    pairs = list(zip(order, payloads))
    if not pairs:
        return
    before = resolve_settings(pairs)
    # Re-apply every layer as extra copies of the topmost existing layer:
    # scalars stay, arrays de-duplicate, nested maps stay.
    layer_map = dict(pairs)
    top = max(layer_map, key=SETTINGS_LAYER_ORDER.index)
    top_payload = layer_map[top]
    merged = {"user": dict(before.values), "policy": top_payload}
    after = resolve_settings(merged)
    assert after.values == before.values


@given(
    lower=st.lists(st.sampled_from(["a", "b", "c", "d"]), max_size=5),
    higher=st.lists(st.sampled_from(["c", "d", "e", "f"]), max_size=5),
)
def test_property_arrays_preserve_lower_order_and_append(higher, lower):
    snap = resolve_settings({"user": {"xs": lower}, "policy": {"xs": higher}})
    result = list(snap.values["xs"])
    # All distinct lower elements survive and keep their relative order.
    lower_distinct = list(dict.fromkeys(lower))
    assert all(item in result for item in lower_distinct)
    positions = [result.index(item) for item in lower_distinct]
    assert positions == sorted(positions)
    # Every higher element is present too.
    assert set(higher) <= set(result)


@given(payload=_layer_payload, key=st.text(alphabet="abcd", min_size=1, max_size=2),
       higher=st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=4)))
def test_property_scalar_winner_is_the_highest_layer(payload, key, higher):
    snap = resolve_settings({"user": payload, "policy": {key: higher}})
    assert snap.values[key] == higher
    assert snap.provenance[key] == ("policy",)