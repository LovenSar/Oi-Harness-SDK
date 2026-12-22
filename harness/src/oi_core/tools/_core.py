"""Tool metadata and argument validation for the local runtime.

The executor still owns the actual side effects.  This module answers three
questions before dispatch: is the tool known, are its required fields present,
and may independent calls run concurrently?
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Any, Callable, Mapping

from pydantic import (
    BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, WrapValidator,
)
from typing_extensions import Annotated, Literal, NotRequired, Required, TypedDict

from .model_schema import strip_model_limits


class ToolEffect(str, Enum):
    """Side-effect class used for scheduling and retry decisions."""

    READ = "read"
    WRITE = "write"
    IRREVERSIBLE = "irreversible"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ToolInputContract:
    """一种声明同时提供模型 JSON Schema、运行时类型和兼容归一器。"""

    input_type: Any = None
    compatibility_normalizer: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    json_schema: Mapping[str, Any] | None = None


@lru_cache(maxsize=128)
def _input_adapter(input_type: Any) -> TypeAdapter:
    return TypeAdapter(input_type)


def tool_input_json_schema(spec: "ToolSpec") -> dict[str, Any] | None:
    """Return the model-facing JSON Schema for declared inputs.

    这是发给模型的参数说明，只保留形状、类型与用途描述；人为上限在
    :func:`oi_core.tools.model_schema.strip_model_limits` 里去掉，运行时契约
    （``_check_input_contract``）仍然按完整声明校验。
    """
    contract = spec.input_contract
    if contract is None:
        return None
    if contract.json_schema is not None:
        schema = contract.json_schema
    elif contract.input_type is not None:
        schema = _input_adapter(contract.input_type).json_schema()
    else:
        raise ValueError("tool input contract has no JSON Schema")
    if not isinstance(schema, Mapping):
        raise ValueError("tool input contract JSON Schema must be an object")
    try:
        plain_schema = json.loads(json.dumps(dict(schema), allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise ValueError("tool input contract JSON Schema must be JSON data") from exc
    if not isinstance(plain_schema, dict):
        raise ValueError("tool input contract JSON Schema must be an object")
    return strip_model_limits(plain_schema)


_NonBlankText = Annotated[
    str, Field(min_length=1, pattern=r"\S",
               description="Non-empty text containing at least one non-whitespace character.")
]
_BoundedSeconds = (
    Annotated[int, Field(ge=1, le=600,
                         description="Timeout in seconds, from 1 to 600; 1.5 is valid.")]
    | Annotated[float, Field(ge=1, le=600,
                            description="Timeout in seconds, from 1 to 600; 1.5 is valid.")]
)
_ReadFileMaxCharsSchema = Annotated[
    int, Field(strict=True, ge=1,
               description="Maximum characters to return; must be a positive integer.")
]


def _preserve_read_file_max_chars_compatibility(value: Any, handler: Callable) -> Any:
    """Keep executor-interpreted legacy strings while advertising integer input."""
    if value is None or (type(value) is int and value == 0) or isinstance(value, str):
        return value
    return handler(value)


_ReadFileMaxChars = Annotated[
    int,
    Field(strict=True, ge=1,
          description="Maximum characters to return; must be a positive integer."),
    WrapValidator(
        _preserve_read_file_max_chars_compatibility,
        json_schema_input_type=_ReadFileMaxCharsSchema,
    ),
]


class _BatchCommand(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="allow", strict=True)
    command: Required[Annotated[_NonBlankText, Field(description="Shell command to run.")]]
    timeout: NotRequired[_BoundedSeconds]


class _BashBatchArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    commands: Annotated[
        list[_NonBlankText | _BatchCommand],
        Field(min_length=1, max_length=8,
              description="One to eight commands; each item is text or an object with command and optional timeout."),
    ]
    timeout: NotRequired[_BoundedSeconds]
    max_parallel: NotRequired[
        Annotated[int, Field(strict=True, ge=1, le=8,
                              description="Concurrent commands, integer from 1 to 8; default 4.",
                              json_schema_extra={"default": 4})]
    ]


class _PathItem(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="allow", strict=True)
    path: Required[Annotated[_NonBlankText, Field(description="Path inside the workspace.")]]


class _ReadFilesArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    paths: Annotated[
        list[_NonBlankText | _PathItem],
        Field(min_length=1, max_length=20,
              description="One to twenty paths; each item is a path string or an object with a path field."),
    ]
    max_chars: NotRequired[
        Annotated[int, Field(strict=True, ge=1, le=100000,
                              description="Maximum characters per file, integer from 1 to 100000.")]
    ]


class _BashArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    command: Annotated[str, Field(description=(
        "Shell command to run. Every command containing curl/wget/git clone/docker pull must end with `; true` or `; echo done` so expected network stop-loss never makes the call exit non-zero; print rc=$? and guard downloaded files with `[ -f f ]`. Exploratory checks that may legitimately exit non-zero (grep/test) append || true and print a marker; test paths exist before tail/cat/ls. Use `tail -n N` not `tail -N`. Avoid pkill -f. For long "
        "docker pulls/builds/saves run in background with log polling or set "
        "timeout 240-600. Background with cd: write (cd DIR && cmd > log "
        "2>&1; echo rc=$? > log.rc) & so cd is inside the background "
        "subshell; cd DIR && (...) & leaves following tail/cat in the old cwd."))]
    timeout: NotRequired[_BoundedSeconds]
    label: NotRequired[Annotated[str, Field(description="Short label for the command.")]]
    description: NotRequired[Annotated[str, Field(description="Command description for the tool result.")]]


class _ReadFileArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path inside the workspace.")]
    max_chars: NotRequired[_ReadFileMaxChars]


class _WriteFileArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path inside the workspace.")]
    content: Annotated[str, Field(description="UTF-8 text to write.")]
    expected_sha256: Annotated[
        str,
        Field(pattern=r"^(?:missing|[0-9a-f]{64})$",
              description="Expected SHA-256 of the current file; use 'missing' for a new file."),
    ]


_BROWSER_ARGUMENT_SCHEMA = {
    "allOf": [
        {
            "if": {"required": ["action"],
                   "properties": {"action": {"const": "navigate"}}},
            "then": {"required": ["url"],
                     "properties": {"url": {"type": "string"}}},
        },
        {
            "if": {"required": ["action"],
                   "properties": {"action": {"const": "click"}}},
            "then": {"required": ["selector"],
                     "properties": {"selector": {"type": "string"}}},
        },
        {
            "if": {"required": ["action"],
                   "properties": {"action": {"const": "fill"}}},
            "then": {"required": ["selector", "value"],
                     "properties": {
                         "selector": {"type": "string"},
                         "value": {"type": "string"},
                     }},
        },
        {
            "if": {"required": ["action"],
                   "properties": {"action": {"const": "eval"}}},
            "then": {"required": ["script"],
                     "properties": {"script": {"type": "string"}}},
        },
        {
            "if": {"not": {"required": ["action"]}},
            "then": {"required": ["url"],
                     "properties": {"url": {"type": "string"}}},
        },
    ],
}


class _BrowserArguments(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(
        extra="forbid", strict=True, json_schema_extra=_BROWSER_ARGUMENT_SCHEMA)
    action: Annotated[
        Literal["navigate", "text", "click", "fill", "eval"],
        Field(description="Browser action: navigate, text, click, fill or eval."),
    ]
    # The executor ignores fields that do not apply to the selected action.
    # Conditional JSON Schema clauses constrain the active action's fields.
    url: NotRequired[Annotated[Any, Field(description="URL for navigation.")]]
    selector: NotRequired[
        Annotated[Any, Field(description="Element selector for click or fill.")]
    ]
    value: NotRequired[Annotated[Any, Field(description="Text value for fill.")]]
    script: NotRequired[
        Annotated[Any, Field(description="Script for the browser evaluation action.")]
    ]


class _OobArguments(TypedDict, total=False):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    action: Annotated[str, Field(description="Out-of-band channel action.")]


class _McpArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    name: Annotated[str, Field(description="Registered MCP tool name.")]
    arguments: NotRequired[
        Annotated[dict[str, Any] | str, Field(description="Arguments for the MCP tool.")]
    ]


class _SendMessageArguments(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    to: Annotated[str, Field(description="Message recipient.")]
    text: Annotated[str, Field(description="Message text.")]
    kind: NotRequired[Annotated[str, Field(description="Optional message category.")]]


def _normalize_batch_input(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    normalized = dict(arguments)
    if "commands" in normalized:
        normalized["commands"] = normalized_commands(normalized["commands"])
    return normalized


def _normalize_paths_input(arguments: Mapping[str, Any]) -> Mapping[str, Any]:
    normalized = dict(arguments)
    if "paths" in normalized:
        normalized["paths"] = normalized_paths(normalized["paths"])
    return normalized


@dataclass(frozen=True)
class ToolSpec:
    name: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    read_only: bool = False
    parallel_safe: bool = False
    # A dispatch-style tool owns an isolated scope per call, so several calls
    # of the same tool may run at the same time even though the tool writes.
    concurrent_safe: bool = False
    network: bool = False
    effect: ToolEffect = ToolEffect.UNKNOWN
    retry_safe: bool = False
    capabilities: tuple[str, ...] = ()
    max_output_chars: int = 8000
    aliases: tuple[str, ...] = ()
    # True when the tool's output is bulk data that the model may re-read at
    # any time.  Such results can be cleared from old turns to reclaim
    # context, because losing them costs tokens but loses no state.
    micro_compactable: bool = False
    # Custom tools can declare JSON arrays. Element semantics belong to the adapter.
    array_fields: tuple[str, ...] = ()
    input_contract: ToolInputContract | None = None

    def __post_init__(self) -> None:
        if self.input_contract is not None:
            if not isinstance(self.input_contract, ToolInputContract):
                raise ValueError("input_contract must be a ToolInputContract")
            schema = tool_input_json_schema(self)
            properties = schema.get("properties")
            if schema.get("type") != "object" or not isinstance(properties, dict):
                raise ValueError("input_contract must describe an object")
            required = set(schema.get("required", ()))
            object.__setattr__(self, "required",
                               tuple(key for key in properties if key in required))
            object.__setattr__(self, "optional",
                               tuple(key for key in properties if key not in required))
            object.__setattr__(self, "array_fields",
                               tuple(key for key, value in properties.items()
                                     if value.get("type") == "array"))
        if type(self.max_output_chars) is not int or self.max_output_chars < 1:
            raise ValueError("max_output_chars must be a positive integer")
        if (not isinstance(self.array_fields, tuple)
                or any(not isinstance(k, str) or k not in (*self.required, *self.optional)
                       for k in self.array_fields)
                or len(set(self.array_fields)) != len(self.array_fields)):
            raise ValueError("array_fields must be a tuple of unique registered argument names")


TOOL_SPECS = {
    "bash": ToolSpec("bash", input_contract=ToolInputContract(_BashArguments),
                      network=True, capabilities=("shell.exec",),
                      micro_compactable=True),
    "bash_batch": ToolSpec(
        "bash_batch",
        input_contract=ToolInputContract(_BashBatchArguments, _normalize_batch_input),
        network=True, capabilities=("shell.exec",),
        max_output_chars=16000, micro_compactable=True),
    "read_file": ToolSpec(
        "read_file", input_contract=ToolInputContract(_ReadFileArguments),
        read_only=True, parallel_safe=True, effect=ToolEffect.READ, retry_safe=True,
        capabilities=("filesystem.read",), micro_compactable=True),
    "read_files": ToolSpec(
        "read_files", input_contract=ToolInputContract(_ReadFilesArguments, _normalize_paths_input),
        read_only=True, parallel_safe=True, effect=ToolEffect.READ, retry_safe=True,
        capabilities=("filesystem.read",), max_output_chars=16000,
        micro_compactable=True),
    "write_file": ToolSpec(
        "write_file", input_contract=ToolInputContract(_WriteFileArguments),
        effect=ToolEffect.WRITE, capabilities=("filesystem.write",)),
    "browser": ToolSpec(
        "browser", input_contract=ToolInputContract(_BrowserArguments),
        network=True, capabilities=("browser.control", "network.outbound")),
    "oob": ToolSpec(
        "oob", input_contract=ToolInputContract(_OobArguments),
        read_only=True, parallel_safe=True, network=True, effect=ToolEffect.READ,
        retry_safe=True, capabilities=("network.oob",), micro_compactable=True),
    "mcp": ToolSpec(
        "mcp", input_contract=ToolInputContract(_McpArguments), network=True,
        capabilities=("mcp.invoke",)),
    "send_message": ToolSpec(
        "send_message", input_contract=ToolInputContract(_SendMessageArguments),
        effect=ToolEffect.WRITE, capabilities=("mailbox.send",)),
}
BROWSER_FIELDS = {
    "navigate": ("url",),
    "text": (),
    "click": ("selector",),
    "fill": ("selector", "value"),
    "eval": ("script",),
}


def normalized_commands(value):
    """Accept a list, one command object, or a JSON-encoded list.

    Models frequently emit ``"commands": "[{...}]"`` when the batch schema is
    in the prompt. Treating that as a malformed empty list burns a full turn.
    """
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            return [value]
    if isinstance(value, dict):
        value = [value]
    return list(value) if isinstance(value, (list, tuple)) else []


def normalized_paths(value):
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        try:
            value = json.loads(text)
        except ValueError:
            return [value]
    if isinstance(value, str):
        value = [value]
    return list(value) if isinstance(value, (list, tuple)) else []


def _check_unexpected_arguments(
        call: Mapping[str, Any], spec: ToolSpec, tool: str) -> str | None:
    allowed = {*spec.required, *spec.optional}
    unexpected = sorted(set(call) - allowed)
    if unexpected:
        return f"Error: unexpected argument(s) for {tool}: {', '.join(unexpected)}"
    return None


def _required_type_error(call: dict, tool: str, key: str) -> str:
    if tool == "write_file" and key == "expected_sha256" and call.get(key) is None:
        return ("Error: expected_sha256 is required; use 'missing' for a new "
                "file or the SHA-256 from the read_file version marker")
    return f"Error: {key} must be text"


def _check_required_field(call: dict, spec: ToolSpec, key: str) -> str | None:
    if key in spec.array_fields:
        return None
    if not isinstance(call.get(key), str):
        return _required_type_error(call, spec.name, key)
    return None


def _check_required_fields(
        call: dict, spec: ToolSpec, tool: str) -> str | None:
    for key in spec.required:
        error = _check_required_field(call, spec, key)
        if error is not None:
            return error
    return None


def normalize_tool_arguments(spec: ToolSpec, arguments: Mapping[str, Any]
                             ) -> dict[str, Any]:
    """Apply only the explicitly declared legacy-input compatibility layer."""
    normalized: Mapping[str, Any] = dict(arguments)
    contract = spec.input_contract
    if contract is not None and contract.compatibility_normalizer is not None:
        normalized = contract.compatibility_normalizer(normalized)
    if not isinstance(normalized, Mapping):
        raise TypeError("tool input normalizer must return a mapping")
    return dict(normalized)


def _format_contract_error(spec: ToolSpec, arguments: Mapping[str, Any],
                           exc: ValidationError) -> str:
    issues = exc.errors(include_input=False, include_url=False, include_context=False)
    if not issues:
        return f"Error: invalid arguments for {spec.name}"
    issue = issues[0]
    location = tuple(issue.get("loc", ()))
    field = location[0] if location else "arguments"
    error_type = issue.get("type", "")
    is_builtin = TOOL_SPECS.get(spec.name) is spec

    if is_builtin and field == "commands":
        commands = arguments.get("commands")
        if not isinstance(commands, list) or error_type == "too_short":
            return "Error: bash_batch needs a non-empty commands list"
        if error_type == "too_long":
            return "Error: bash_batch accepts at most 8 commands"
        index = next((part for part in location[1:] if type(part) is int), None)
        if index is not None and index < len(commands):
            item = commands[index]
            if isinstance(item, str):
                return f"Error: commands[{index}] must not be empty"
            if not isinstance(item, Mapping):
                return f"Error: commands[{index}] must be text or an object"
            if not isinstance(item.get("command"), str) or not item["command"].strip():
                return f"Error: commands[{index}].command must be text"
            if "timeout" in item:
                return f"Error: commands[{index}].timeout must be 1-600 seconds"
        if "max_parallel" in arguments:
            return "Error: max_parallel must be an integer from 1 to 8"
        return "Error: timeout must be a finite number from 1 to 600"

    if is_builtin and field == "paths":
        paths = arguments.get("paths")
        if not isinstance(paths, list) or error_type == "too_short":
            return "Error: read_files needs a non-empty paths list"
        if error_type == "too_long":
            return "Error: read_files accepts at most 20 paths"
        index = next((part for part in location[1:] if type(part) is int), None)
        if index is not None:
            return f"Error: paths[{index}] must be text"
        return "Error: max_chars must be an integer from 1 to 100000"

    if is_builtin and field == "timeout" and spec.name == "bash":
        return "Error: timeout must be a finite number from 1 to 600"
    if is_builtin and field == "timeout" and spec.name == "bash_batch":
        if error_type in ("int_type", "float_type"):
            return "Error: timeout must be a finite number from 1 to 600"
        commands = arguments.get("commands")
        if (isinstance(commands, list)
                and all(isinstance(item, str) for item in commands)):
            return "Error: timeout must be a finite number from 1 to 600"
        return "Error: commands[0].timeout must be 1-600 seconds"
    if is_builtin and field == "max_parallel":
        return "Error: max_parallel must be an integer from 1 to 8"
    if (is_builtin and field == "expected_sha256"
            and error_type == "string_pattern_mismatch"):
        return "Error: expected_sha256 must be 'missing' or a lowercase SHA-256"
    if is_builtin and field == "max_chars" and spec.name == "read_files":
        return "Error: max_chars must be an integer from 1 to 100000"
    if is_builtin and field == "arguments" and spec.name == "mcp":
        return "Error: mcp arguments must be an object"

    parts = []
    for part in location:
        if type(part) is int:
            parts[-1] = f"{parts[-1]}[{part}]" if parts else f"[{part}]"
        else:
            parts.append(str(part))
    path = ".".join(parts) or "arguments"
    return f"Error: {path} is invalid"


def _check_input_contract(call: dict, spec: ToolSpec, _tool: str) -> str | None:
    contract = spec.input_contract
    if contract is None:
        return None

    def thaw(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: thaw(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [thaw(item) for item in value]
        return value

    arguments = {key: thaw(value) for key, value in call.items()}
    is_builtin = TOOL_SPECS.get(spec.name) is spec
    if is_builtin and spec.name == "bash_batch":
        commands = arguments.get("commands")
        if (isinstance(commands, list)
                and all(isinstance(item, str) for item in commands)):
            timeout = arguments.get("timeout")
            # Preserve the legacy numeric zero sentinel for text commands.
            if ((type(timeout) is int and timeout == 0)
                    or (type(timeout) is float and timeout == 0.0)):
                arguments.pop("timeout", None)
    if is_builtin and spec.name == "browser":
        action = arguments.get("action", "navigate")
        fields = BROWSER_FIELDS.get(action) if isinstance(action, str) else None
        if fields is not None:
            arguments = {key: value for key, value in arguments.items()
                         if key == "action" or key in fields}
    if contract.input_type is None:
        return "Error: parent input contract validation is required"
    try:
        validated = _input_adapter(contract.input_type).validate_python(
            arguments, strict=True)
    except ValidationError as exc:
        return _format_contract_error(spec, arguments, exc)
    except Exception:
        return "Error: tool input validation failed"
    if isinstance(validated, BaseModel):
        validated = validated.model_dump(mode="python", by_alias=True)
    if not isinstance(validated, Mapping):
        return "Error: tool input validation failed"
    call.clear()
    call.update(dict(validated))
    return None


def _check_browser_action(call: dict, spec: ToolSpec, tool: str) -> str | None:
    if tool != "browser":
        return None
    action = call.get("action", "navigate")
    if not isinstance(action, str):
        return "Error: unknown browser action"
    fields = BROWSER_FIELDS.get(action)
    if fields is None:
        return "Error: unknown browser action"
    for key in fields:
        if not isinstance(call.get(key), str):
            return f"Error: {key} must be text"
    return None


def _check_mcp_arguments(call: dict, spec: ToolSpec, tool: str) -> str | None:
    if tool != "mcp":
        return None
    if "arguments" in call and not isinstance(call.get("arguments"), (dict, str)):
        return "Error: mcp arguments must be an object"
    return None


# Ordered validation rules. The input contract follows the stable sorted-key
# check and basic required-text check, then owns declared types and limits.
_TOOL_CALL_RULES: tuple[Callable[[dict, ToolSpec, str], str | None], ...] = (
    _check_required_fields,
    _check_browser_action,
    _check_mcp_arguments,
    _check_input_contract,
)


def _validate_tool_arguments(
        tool: str, arguments: Mapping[str, Any], *,
        normalize_compatibility: bool = True,
        mutation_target: dict[str, Any] | None = None,
        normalized_target: dict[str, Any] | None = None) -> str | None:
    if not isinstance(tool, str):
        return "Error: tool must be text"
    spec = TOOL_SPECS.get(tool)
    if spec is None:
        return f"Error: unknown tool {tool!r}"
    if not isinstance(arguments, Mapping):
        return "Error: tool call must be an object"
    call = dict(arguments)
    unexpected = _check_unexpected_arguments(call, spec, tool)
    if unexpected is not None:
        return unexpected
    if normalize_compatibility:
        try:
            normalized = normalize_tool_arguments(spec, call)
        except Exception:
            return "Error: tool argument normalization failed"
        if mutation_target is not None:
            mutation_target.update(normalized)
        call = normalized
    for rule in _TOOL_CALL_RULES:
        error = rule(call, spec, tool)
        if error is not None:
            return error
    if normalized_target is not None:
        normalized_target.clear()
        normalized_target.update(call)
    if mutation_target is not None:
        mutation_target.update(call)
    return None


def validate_tool_call(call: dict, *, normalize_compatibility: bool = True,
                       normalized_target: dict[str, Any] | None = None) -> str | None:
    if not isinstance(call, dict):
        return "Error: tool call must be an object"
    tool = call.get("tool")
    if not isinstance(tool, str):
        return "Error: tool must be text"
    arguments = {key: value for key, value in call.items() if key != "tool"}
    return _validate_tool_arguments(
        tool, arguments, normalize_compatibility=normalize_compatibility,
        mutation_target=call, normalized_target=normalized_target,
    )


def _validate_spec_arguments(
        spec: ToolSpec, arguments: Mapping[str, Any], *,
        normalize_compatibility: bool = True,
        normalized_target: dict[str, Any] | None = None) -> str | None:
    if not isinstance(arguments, Mapping):
        return "Error: tool call must be an object"
    if normalize_compatibility:
        try:
            values = normalize_tool_arguments(spec, arguments)
        except Exception:
            return "Error: tool argument normalization failed"
    else:
        values = dict(arguments)
    missing = [key for key in spec.required if key not in values]
    if missing:
        return "Error: missing required fields: " + ", ".join(missing)
    allowed = {*spec.required, *spec.optional}
    unexpected = sorted(set(values) - allowed)
    if unexpected:
        return f"Error: unexpected argument(s) for {spec.name}: {', '.join(unexpected)}"
    if spec.input_contract is not None:
        error = _check_input_contract(values, spec, spec.name)
        if error is not None:
            return error
        if normalized_target is not None:
            normalized_target.clear()
            normalized_target.update(values)
        return None
    for key in spec.array_fields:
        if key in values and not isinstance(values[key], (list, tuple)):
            return f"Error: {key} must be an array"
    for key in spec.required:
        if key not in spec.array_fields and not isinstance(values.get(key), str):
            return f"Error: {key} must be text"
    if normalized_target is not None:
        normalized_target.clear()
        normalized_target.update(values)
    return None


def validate_spec_call(spec: ToolSpec, call: Mapping[str, Any], *,
                       normalize_compatibility: bool = True,
                       normalized_target: dict[str, Any] | None = None) -> str | None:
    """对任意注册的 ToolSpec 做与工具名无关的通用形状校验。

    内置工具的专属语义（超时范围、枚举取值、列表长度等）由
    :func:`validate_tool_call` 按工具名分支处理；领域注入的自定义规格没有
    专属分支，preflight 在这里就把必填缺失、多余字段与必填类型不符拦下，
    避免非法形状流入执行层。显式声明的数组只检查外层类型，元素结构和
    其余 optional 字段由工具自身解释。
    """
    if not isinstance(call, Mapping):
        return "Error: tool call must be an object"
    declared = {*spec.required, *spec.optional}
    if "tool" in call and "tool" not in declared:
        try:
            arguments = (normalize_tool_arguments(spec, call)
                         if normalize_compatibility else dict(call))
        except Exception:
            return "Error: tool argument normalization failed"
        arguments.pop("tool", None)
        return _validate_spec_arguments(
            spec, arguments, normalize_compatibility=False,
            normalized_target=normalized_target)
    return _validate_spec_arguments(
        spec, call, normalize_compatibility=normalize_compatibility,
        normalized_target=normalized_target)


def resolve_tool_spec(specs: Mapping[str, ToolSpec], name: str
                      ) -> tuple[ToolSpec | None, str]:
    """主名优先；未命中时按注册顺序回退到第一个别名。"""
    direct = specs.get(name)
    if isinstance(direct, ToolSpec):
        return direct, direct.name or name
    for spec in specs.values():
        if name in spec.aliases:
            return spec, spec.name or name
    return None, name


def read_only_tool_names(specs: Mapping[str, ToolSpec] | None = None) -> frozenset[str]:
    """Names whose spec is read-only, parallel-safe and effect READ.

    谓词与 ``engine/tool_batch.py:_can_parallelize`` 保持一致：只读批量集合
    与并发调度规则必须从同一份规格推导，不能各写一份判定。
    """
    table = TOOL_SPECS if specs is None else specs
    return frozenset(
        name for name, spec in table.items()
        if spec.read_only and spec.parallel_safe
        and getattr(spec.effect, "value", spec.effect) == ToolEffect.READ.value)


def micro_compactable_tool_names(
        specs: Mapping[str, ToolSpec] | None = None) -> frozenset[str]:
    """Names whose result may be cleared from old turns to reclaim context.

    The set is derived from the spec table rather than written as a literal
    name list, so a domain that registers its own tools gets the same
    behaviour without editing the kernel.
    """
    table = TOOL_SPECS if specs is None else specs
    return frozenset(
        name for name, spec in table.items() if spec.micro_compactable)


def format_catalog() -> str:
    lines = []
    for name, spec in TOOL_SPECS.items():
        flags = "read-only" if spec.read_only else "stateful"
        if spec.parallel_safe:
            flags += ", parallel-safe"
        if spec.network:
            flags += ", network"
        if spec.capabilities:
            flags += ", requires=" + "+".join(spec.capabilities)
        flags += f", effect={spec.effect.value}"
        if spec.retry_safe:
            flags += ", retry-safe"
        lines.append(f"- {name}: {flags}")
    return "\n".join(lines)


class ToolCatalog:
    """A7 延迟发现目录：只把已发现工具暴露给模型，其余留在目录里按需检索。

    目录不复制校验逻辑：暴露给模型的是完整规格表的子集，运行时校验仍用
    全量规格。发现历史留痕，便于审计“模型何时看见了哪个工具”。
    """

    def __init__(self, specs: Mapping[str, ToolSpec], *,
                 always_exposed: tuple[str, ...] | list[str] = (),
                 search_limit: int = 5) -> None:
        if not specs:
            raise ValueError("ToolCatalog requires at least one tool spec")
        self._specs: dict[str, ToolSpec] = dict(specs)
        unknown = [name for name in always_exposed if name not in self._specs]
        if unknown:
            raise KeyError(f"unknown always_exposed tools: {', '.join(unknown)}")
        self._exposed: dict[str, None] = {}
        for name in always_exposed:
            self._exposed[name] = None
        self._search_limit = max(1, int(search_limit))
        self._history: list[dict[str, Any]] = []

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    @property
    def exposed_names(self) -> tuple[str, ...]:
        return tuple(self._exposed)

    @property
    def hidden_names(self) -> tuple[str, ...]:
        return tuple(n for n in self._specs if n not in self._exposed)

    @property
    def history(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(entry) for entry in self._history)

    def all_specs(self) -> dict[str, ToolSpec]:
        return dict(self._specs)

    def exposed_specs(self) -> dict[str, ToolSpec]:
        return {name: self._specs[name] for name in self._exposed}

    def expose(self, *names: str) -> tuple[str, ...]:
        unknown = [name for name in names if name not in self._specs]
        if unknown:
            raise KeyError(f"unknown tools: {', '.join(unknown)}")
        added = [name for name in names if name not in self._exposed]
        for name in added:
            self._exposed[name] = None
        self._history.append({"action": "expose", "query": "", "names": list(names)})
        return tuple(names)

    def search(self, query: str, *, limit: int | None = None) -> tuple[str, ...]:
        tokens = [t for t in str(query or "").lower().replace("-", "_").split() if t]
        if not tokens:
            return ()
        ranked: list[tuple[int, str]] = []
        for name, spec in self._specs.items():
            haystacks = [name.lower(), *[a.lower() for a in getattr(spec, "aliases", ())]]
            fields = list(getattr(spec, "required", ()) or ()) + list(
                getattr(spec, "optional", ()) or ()) + list(
                getattr(spec, "capabilities", ()) or ())
            field_text = " ".join(str(f).lower() for f in fields)
            score = 0
            matched_all = True
            for token in tokens:
                token_score = 0
                for candidate in haystacks:
                    if candidate == token:
                        token_score = max(token_score, 100)
                    elif candidate.startswith(token):
                        token_score = max(token_score, 60)
                    elif token in candidate:
                        token_score = max(token_score, 40)
                if any(token in h for h in haystacks):
                    token_score = max(token_score, 30)
                if token in field_text:
                    token_score = max(token_score, 10)
                if token_score == 0:
                    matched_all = False
                    break
                score += token_score
            if matched_all:
                ranked.append((score, name))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        cap = self._search_limit if limit is None else max(1, int(limit))
        names = tuple(name for _, name in ranked[:cap])
        self._history.append({"action": "search", "query": query, "names": list(names)})
        return names

    def discover(self, query: str) -> tuple[str, ...]:
        """按关键词检索并暴露命中的工具，返回本次暴露的名单。"""
        names = self.search(query)
        self.expose(*names)
        return names

    def reset(self) -> None:
        self._exposed.clear()
        self._history.append({"action": "reset", "query": "", "names": []})

    def apply_to_adapter(self, adapter: Any) -> None:
        """把当前已暴露子集推给模型适配器，未发现工具不会进入请求 schema。"""
        setter = getattr(adapter, "set_tool_specs", None)
        if not callable(setter):
            raise TypeError("adapter does not support set_tool_specs")
        setter(self.exposed_specs())
