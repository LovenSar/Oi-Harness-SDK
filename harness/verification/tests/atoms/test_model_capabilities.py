"""ModelCapabilities contract atoms: source priority, assumed trace, degradation.

Pure resolver tests: no network, no urllib, no real catalog call. Malformed or
missing input degrades to the next source; an assumed fallback must stay
traceable through ``assumed_fields`` and the optional ``on_assumed`` callback.
"""
from __future__ import annotations

from oi_core.model_capabilities import (
    CapabilitySource,
    ModelCapabilities,
    advertised_window,
    capabilities_from_catalog,
    catalog_entry,
    resolve_model_capabilities,
)


def test_catalog_window_rejects_invalid_values_and_keeps_searching():
    for bad in (True, 0, -3, 17.5, "9.1", "unknown", 10**500):
        entry = {"context_window": bad, "context_length": "8192"}
        assert capabilities_from_catalog(entry)["context_window_tokens"] == 8192
    for entry in ({"context_window_tokens": 4096}, {"top_provider": {"context_length": 4096}}):
        assert capabilities_from_catalog(entry)["context_window_tokens"] == 4096


def test_assumptions_never_become_provider_window_limits():
    for catalog in (None, {"supports_tools": True}):
        cap = resolve_model_capabilities(catalog=catalog, assumed={"context_window_tokens": 8192})
        assert cap.context_window_tokens == 8192
        assert "context_window_tokens" in cap.assumed_fields
        assert advertised_window(cap) is None


def test_declared_wins_over_catalog():
    """显式配置压过目录：同一字段取 explicit 值，source=declared。"""
    cap = resolve_model_capabilities(
        explicit={"context_window_tokens": 128000},
        catalog={"context_window_tokens": 64000},
    )
    assert cap.context_window_tokens == 128000
    assert cap.source is CapabilitySource.DECLARED


def test_catalog_wins_over_probed():
    """无显式配置时目录压过运行时探测，source=catalog。"""
    cap = resolve_model_capabilities(
        catalog={"context_window_tokens": 64000},
        probe={"context_window_tokens": 32000},
    )
    assert cap.context_window_tokens == 64000
    assert cap.source is CapabilitySource.CATALOG


def test_probed_wins_over_assumed():
    """无显式/目录时探测值生效，source=probed。"""
    cap = resolve_model_capabilities(probe={"max_output_tokens": 4096})
    assert cap.max_output_tokens == 4096
    assert cap.source is CapabilitySource.PROBED


def test_assumed_fallback_is_traced():
    """全缺省回落类型默认值：source=assumed，字段留痕且回调被调用。"""
    seen: list[tuple[CapabilitySource, tuple[str, ...]]] = []
    cap = resolve_model_capabilities(on_assumed=lambda s, f: seen.append((s, f)))
    assert cap.source is CapabilitySource.ASSUMED
    assert "context_window_tokens" in cap.assumed_fields
    assert "supports_tools" in cap.assumed_fields
    assert seen == [(CapabilitySource.ASSUMED, cap.assumed_fields)]


def test_partial_declared_leaves_rest_assumed():
    """显式只覆盖部分字段；其余回落 assumed 并记录，已覆盖字段不留痕。"""
    cap = resolve_model_capabilities(
        explicit={"context_window_tokens": 128000, "supports_tools": True})
    assert cap.source is CapabilitySource.DECLARED
    assert "context_window_tokens" not in cap.assumed_fields
    assert "supports_tools" not in cap.assumed_fields
    assert "max_output_tokens" in cap.assumed_fields
    assert cap.supports_tools is True


def test_bad_values_degrade_to_next_source():
    """坏数值/非布尔/非标 modalities 被丢弃，向下一档回落而不是猜值。"""
    cap = resolve_model_capabilities(
        catalog={"context_window_tokens": "abc", "supports_tools": "yes",
                 "parallel_tool_calls": 1, "input_modalities": "text"},
        probe={"context_window_tokens": 32000, "supports_tools": False})
    assert cap.context_window_tokens == 32000
    assert cap.supports_tools is False
    assert cap.parallel_tool_calls is False
    assert cap.input_modalities == frozenset()


def test_catalog_entry_handles_malformed_payload():
    """目录响应缺 data、非序列、模型不存在时返回 None，不抛异常。"""
    assert catalog_entry({"data": [{"id": "m1"}]}, "m1")["id"] == "m1"
    assert catalog_entry({"data": []}, "m1") is None
    assert catalog_entry("not-a-body", "m1") is None
    assert catalog_entry(None, "m1") is None
    assert catalog_entry({"data": {"id": "m1"}}, "m1") is None


def test_capabilities_from_catalog_maps_known_keys():
    """目录条目把 context/output/modalities 白名单字段映射到能力快照。"""
    item = {
        "id": "m1",
        "limit": {"context": 128000, "max_output_tokens": 4096},
        "modalities": ["text", "image"],
    }
    extracted = capabilities_from_catalog(item)
    assert extracted["context_window_tokens"] == 128000
    assert extracted["max_output_tokens"] == 4096
    assert extracted["input_modalities"] == frozenset({"text", "image"})


def test_capabilities_from_catalog_empty_on_bad_item():
    """坏条目或缺字段返回空映射，交由解析器降级。"""
    assert capabilities_from_catalog(None) == {}
    assert capabilities_from_catalog({"limit": {"context": -5}}) == {}
    assert capabilities_from_catalog({"modalities": 123}) == {}


def test_source_enum_has_four_ranks():
    """source 取值只能是 declared/catalog/probed/assumed 四档。"""
    assert {s.value for s in CapabilitySource} == {"declared", "catalog", "probed", "assumed"}
    assert isinstance(resolve_model_capabilities(), ModelCapabilities)


def test_reasoning_levels_are_declared_in_order():
    """reasoning_levels 是 adapter 声明的有序档位，顺序原样保留。"""
    cap = resolve_model_capabilities(
        explicit={"reasoning_levels": ("low", "medium", "high")})
    assert cap.reasoning_levels == ("low", "medium", "high")
    assert "reasoning_levels" not in cap.assumed_fields


def test_reasoning_levels_default_is_empty_and_traced():
    """未声明时为空元组，并进入 assumed 留痕。"""
    cap = resolve_model_capabilities()
    assert cap.reasoning_levels == ()
    assert "reasoning_levels" in cap.assumed_fields


def test_reasoning_levels_reject_scalar_or_blank_items():
    """标量或空白项不是有效档位列表，降级到默认。"""
    cap = resolve_model_capabilities(explicit={"reasoning_levels": "high"})
    assert cap.reasoning_levels == ()
    cap = resolve_model_capabilities(explicit={"reasoning_levels": ["  ", ""]})
    assert cap.reasoning_levels == ()


def test_catalog_entry_with_nested_modalities_and_reasoning_levels():
    """真实网关条目：modalities 是 {input/output} 对象，档位是 [{effort}] 列表。"""
    item = {
        "id": "workbuddy/glm-5.4",
        "context_window": 512000,
        "max_output_tokens": 128000,
        "modalities": {"input": ["text", "image"], "output": ["text"]},
        "reasoning": True,
        "reasoning_levels": ["low", "high", "max"],
        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"},
                                       {"effort": "max"}],
        "tool_call": True,
        "supported_parameters": ["tools", "tool_choice", "reasoning"],
    }
    extracted = capabilities_from_catalog(item)
    assert extracted["context_window_tokens"] == 512000
    assert extracted["max_output_tokens"] == 128000
    assert extracted["input_modalities"] == frozenset({"text", "image"})
    assert extracted["supports_reasoning"] is True
    assert extracted["reasoning_levels"] == ("low", "high", "max")
    assert extracted["supports_tools"] is True


def test_catalog_entry_without_reasoning_levels():
    """cursor 条目：reasoning=false，档位为空列表，不产出该字段。"""
    item = {
        "id": "cursor/auto",
        "context_window": 200000,
        "modalities": {"input": ["text", "image"]},
        "reasoning": False,
        "reasoning_levels": [],
        "tool_call": True,
    }
    extracted = capabilities_from_catalog(item)
    assert extracted["supports_reasoning"] is False
    assert "reasoning_levels" not in extracted
    assert extracted["supports_tools"] is True


def test_catalog_entry_levels_from_object_list_only():
    """只有 supported_reasoning_levels 对象列表时也能提取 effort。"""
    item = {"id": "m", "supported_reasoning_levels": [{"effort": "low"},
                                                      {"effort": "xhigh"}]}
    extracted = capabilities_from_catalog(item)
    assert extracted["reasoning_levels"] == ("low", "xhigh")


def test_opencode_nested_catalog_round_trips_without_losing_capabilities():
    item = {
        "id": "deepseek-v4.1-flash",
        "name": "DeepSeek V4.1 Flash 1214",
        "modalities": {
            "input": ["text", "image/jpeg", "image/png"],
            "output": ["text"],
        },
        "capabilities": {
            "tools": {"supported": True},
            "reasoning": {"supported": True, "effort": ["low", "high", "max"]},
        },
        "limit": {"context": 1000000, "output": 384000},
    }
    extracted = capabilities_from_catalog(item)
    assert extracted == {
        "context_window_tokens": 1000000,
        "max_output_tokens": 384000,
        "input_modalities": frozenset({"text", "image/jpeg", "image/png"}),
        "supports_tools": True,
        "supports_reasoning": True,
        "reasoning_levels": ("low", "high", "max"),
    }

    resolved = resolve_model_capabilities(catalog=extracted)
    assert resolved.context_window_tokens == 1000000
    assert resolved.max_output_tokens == 384000
    assert resolved.supports_tools is True
    assert resolved.supports_reasoning is True
    assert resolved.reasoning_levels == ("low", "high", "max")
    assert resolved.input_modalities == extracted["input_modalities"]
    assert "input_modalities" not in resolved.assumed_fields


def test_catalog_levels_accept_set_forms_for_round_trip():
    extracted = capabilities_from_catalog({
        "id": "m",
        "reasoning_levels": frozenset({"max"}),
    })
    assert extracted["reasoning_levels"] == ("max",)
    resolved = resolve_model_capabilities(catalog=extracted)
    assert resolved.reasoning_levels == ("max",)
