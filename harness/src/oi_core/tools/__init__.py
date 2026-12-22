"""tools 功能包：工具注册表、参数校验和结果规范化的公开入口。"""
from __future__ import annotations

from ._core import (
    TOOL_SPECS,
    ToolEffect,
    ToolInputContract,
    ToolCatalog,
    ToolSpec,
    format_catalog,
    micro_compactable_tool_names,
    normalized_commands,
    read_only_tool_names,
    tool_input_json_schema,
    validate_tool_call,
)
from .model_schema import (
    MODEL_SCHEMA_LIMIT_KEYS,
    model_schema_limit_keys,
    strip_model_limits,
)
from .presentation import (
    ModifierOutcome,
    ToolContextPatch,
    ToolPresentation,
    default_presentation,
)
from .shell_status import (
    is_abnormal_termination,
    parse_exit_code,
    shell_exit_code,
    split_status_marker,
)

__all__ = [
    "TOOL_SPECS", "ToolCatalog", "ToolEffect", "ToolInputContract", "ToolSpec",
    "ToolPresentation", "ToolContextPatch", "ModifierOutcome",
    "default_presentation",
    "format_catalog", "micro_compactable_tool_names", "normalized_commands",
    "read_only_tool_names",
    "tool_input_json_schema",
    "MODEL_SCHEMA_LIMIT_KEYS", "model_schema_limit_keys", "strip_model_limits",
    "is_abnormal_termination", "parse_exit_code", "shell_exit_code",
    "split_status_marker", "validate_tool_call",
]
