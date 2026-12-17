"""模型侧工具参数说明的投影：只描述形状与语义，人为上限留在运行时契约里。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


# 这些关键字都是人为写下的边界或白名单，不该出现在发给模型的参数说明里。
MODEL_SCHEMA_LIMIT_KEYS = frozenset({
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minLength", "maxLength", "pattern", "minItems", "maxItems",
    "uniqueItems", "multipleOf", "not", "if", "then", "else", "const",
    "dependentRequired", "dependentSchemas", "minProperties",
    "maxProperties", "propertyNames", "contains", "prefixItems",
})

_SCHEMA_MAP_KEYS = ("properties", "$defs")
_SCHEMA_LIST_KEYS = ("anyOf", "oneOf", "allOf")


def strip_model_limits(node: Any) -> Any:
    """返回去掉人为上限之后的模型侧 schema 副本。

    模型侧 schema 只回答三件事：有哪些字段、字段是什么类型、字段用来做什么。
    长度、数量、数值区间、正则和"禁止额外字段"这类边界由运行时契约与执行器
    负责；写进参数说明只会把模型框死在人为数字上，多一次往返也换不来正确率。
    必填字段与字段类型保留，它们描述的是形状而不是上限。
    """
    if not isinstance(node, Mapping):
        return node
    cleaned: dict[str, Any] = {}
    for key, value in node.items():
        if key in MODEL_SCHEMA_LIMIT_KEYS:
            continue
        if key == "additionalProperties":
            # 只下发"允许额外字段"的宽松声明，字段白名单不下发。
            if value is False:
                continue
            cleaned[key] = value
            continue
        if key in _SCHEMA_MAP_KEYS and isinstance(value, Mapping):
            cleaned[key] = {name: strip_model_limits(sub)
                            for name, sub in value.items()}
            continue
        if key == "items":
            cleaned[key] = ([strip_model_limits(sub) for sub in value]
                            if isinstance(value, list)
                            else strip_model_limits(value))
            continue
        if key in _SCHEMA_LIST_KEYS and isinstance(value, list):
            branches = []
            for sub in value:
                cleaned_sub = strip_model_limits(sub)
                if cleaned_sub in ({}, []) and sub not in ({}, []):
                    # 分支只剩人为上限，整条丢掉。
                    continue
                branches.append(cleaned_sub)
            if branches:
                cleaned[key] = branches
            continue
        cleaned[key] = value
    return cleaned


def model_schema_limit_keys(node: Any) -> set[str]:
    """列出模型侧 schema 里仍然存在的人为上限关键字，供回归用例使用。"""
    found: set[str] = set()

    def walk(current: Any) -> None:
        if isinstance(current, Mapping):
            for key, value in current.items():
                if key in MODEL_SCHEMA_LIMIT_KEYS:
                    found.add(key)
                elif key == "additionalProperties" and value is False:
                    found.add(key)
                elif key in _SCHEMA_MAP_KEYS and isinstance(value, Mapping):
                    for sub in value.values():
                        walk(sub)
                elif key == "items":
                    if isinstance(value, list):
                        for sub in value:
                            walk(sub)
                    else:
                        walk(value)
                elif key in _SCHEMA_LIST_KEYS and isinstance(value, list):
                    for sub in value:
                        walk(sub)
                else:
                    walk(value)
        elif isinstance(current, list):
            for sub in current:
                walk(sub)

    walk(node)
    return found
