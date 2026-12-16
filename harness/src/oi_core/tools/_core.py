"""Tool metadata and argument validation for the local runtime.

The executor still owns the actual side effects.  This module answers three
questions before dispatch: is the tool known, are its required fields present,
and may independent calls run concurrently?
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping


class ToolEffect(str, Enum):
    """Side-effect class used for scheduling and retry decisions."""

    READ = "read"
    WRITE = "write"
    IRREVERSIBLE = "irreversible"
    UNKNOWN = "unknown"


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

    def __post_init__(self) -> None:
        if type(self.max_output_chars) is not int or self.max_output_chars < 1:
            raise ValueError("max_output_chars must be a positive integer")
        if (not isinstance(self.array_fields, tuple)
                or any(not isinstance(k, str) or k not in (*self.required, *self.optional)
                       for k in self.array_fields)
                or len(set(self.array_fields)) != len(self.array_fields)):
            raise ValueError("array_fields must be a tuple of unique registered argument names")


TOOL_SPECS = {
    "bash": ToolSpec("bash", ("command",), ("timeout", "label", "description"),
                      network=True, capabilities=("shell.exec",),
                      micro_compactable=True),
    "bash_batch": ToolSpec("bash_batch", ("commands",), ("timeout", "max_parallel"),
                           network=True, capabilities=("shell.exec",),
                           max_output_chars=16000, micro_compactable=True),
    "read_file": ToolSpec("read_file", ("path",), ("max_chars",),
                          read_only=True, parallel_safe=True,
                          effect=ToolEffect.READ, retry_safe=True,
                          capabilities=("filesystem.read",),
                          micro_compactable=True),
    "read_files": ToolSpec("read_files", ("paths",), ("max_chars",),
                           read_only=True, parallel_safe=True,
                           effect=ToolEffect.READ, retry_safe=True,
                           capabilities=("filesystem.read",),
                           max_output_chars=16000, micro_compactable=True),
    "write_file": ToolSpec("write_file", ("path", "content", "expected_sha256"),
                           effect=ToolEffect.WRITE,
                           capabilities=("filesystem.write",)),
    "browser": ToolSpec("browser", (), ("action", "url", "selector", "value", "script"),
                        network=True, capabilities=("browser.control", "network.outbound")),
    "oob": ToolSpec("oob", (), ("action",), read_only=True, parallel_safe=True,
                    network=True, effect=ToolEffect.READ, retry_safe=True,
                    capabilities=("network.oob",),
                    micro_compactable=True),
    "mcp": ToolSpec("mcp", ("name",), ("arguments",), network=True,
                    capabilities=("mcp.invoke",)),
    "send_message": ToolSpec("send_message", ("to", "text"), ("kind",),
                             effect=ToolEffect.WRITE,
                             capabilities=("mailbox.send",)),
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
    return value if isinstance(value, list) else []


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
    return value if isinstance(value, list) else []


def _check_unexpected_arguments(
        call: dict, spec: ToolSpec, tool: str) -> str | None:
    allowed = {"tool", *spec.required, *spec.optional}
    unexpected = sorted(set(call) - allowed)
    if unexpected:
        return f"Error: unexpected argument(s) for {tool}: {', '.join(unexpected)}"
    return None


def _normalize_required(call: dict, tool: str, key: str
                        ) -> tuple[Any, str] | None:
    """Normalize a special required field; return (value, empty_message).

    The normalized value replaces the raw argument, and the list rules below
    consume it.  None means the field needs no normalization.
    """
    if tool == "bash_batch" and key == "commands":
        return (normalized_commands(call.get(key)),
                "Error: bash_batch needs a non-empty commands list")
    if tool == "read_files" and key == "paths":
        return (normalized_paths(call.get(key)),
                "Error: read_files needs a non-empty paths list")
    return None


def _required_type_error(call: dict, tool: str, key: str) -> str:
    if tool == "write_file" and key == "expected_sha256" and call.get(key) is None:
        return ("Error: expected_sha256 is required; use 'missing' for a new "
                "file or the SHA-256 from the read_file version marker")
    return f"Error: {key} must be text"


def _check_required_field(call: dict, tool: str, key: str) -> str | None:
    normalization = _normalize_required(call, tool, key)
    if normalization is not None:
        value, empty_message = normalization
        if not value:
            return empty_message
        call[key] = value
        return None
    if not isinstance(call.get(key), str):
        return _required_type_error(call, tool, key)
    return None


def _check_required_fields(
        call: dict, spec: ToolSpec, tool: str) -> str | None:
    for key in spec.required:
        error = _check_required_field(call, tool, key)
        if error is not None:
            return error
    return None


def _check_write_file_expected_sha256(
        call: dict, spec: ToolSpec, tool: str) -> str | None:
    if tool != "write_file" or "expected_sha256" not in call:
        return None
    expected = call["expected_sha256"]
    if (not isinstance(expected, str) or
            (expected != "missing" and
             (len(expected) != 64 or
              any(char not in "0123456789abcdef" for char in expected)))):
        return "Error: expected_sha256 must be 'missing' or a lowercase SHA-256"
    return None


def _check_bash_timeout(call: dict, spec: ToolSpec, tool: str) -> str | None:
    if tool != "bash":
        return None
    timeout = call.get("timeout", 60)
    if type(timeout) not in {int, float} or not 1 <= timeout <= 300:
        return "Error: timeout must be a finite number from 1 to 300"
    return None


def _check_batch_command_item(item: Any, index: int, call: dict) -> str | None:
    if isinstance(item, str):
        if not item.strip():
            return f"Error: commands[{index}] must not be empty"
        return None
    if not isinstance(item, dict):
        return f"Error: commands[{index}] must be text or an object"
    if not isinstance(item.get("command"), str) or not item["command"].strip():
        return f"Error: commands[{index}].command must be text"
    timeout = item.get("timeout", call.get("timeout", 60))
    if type(timeout) not in {int, float} or not 1 <= timeout <= 300:
        return f"Error: commands[{index}].timeout must be 1-300 seconds"
    return None


def _check_bash_batch_commands(
        call: dict, spec: ToolSpec, tool: str) -> str | None:
    if tool != "bash_batch":
        return None
    commands = call.get("commands")
    if len(commands) > 8:
        return "Error: bash_batch accepts at most 8 commands"
    for index, item in enumerate(commands):
        error = _check_batch_command_item(item, index, call)
        if error is not None:
            return error
    parallel = call.get("max_parallel", 4)
    if type(parallel) is not int or not 1 <= parallel <= 8:
        return "Error: max_parallel must be an integer from 1 to 8"
    return None


def _check_read_files_path_item(item: Any, index: int) -> str | None:
    path = item.get("path") if isinstance(item, dict) else item
    if not isinstance(path, str) or not path.strip():
        return f"Error: paths[{index}] must be text"
    return None


def _check_read_files_paths(
        call: dict, spec: ToolSpec, tool: str) -> str | None:
    if tool != "read_files":
        return None
    paths = call.get("paths")
    if len(paths) > 20:
        return "Error: read_files accepts at most 20 paths"
    for index, item in enumerate(paths):
        error = _check_read_files_path_item(item, index)
        if error is not None:
            return error
    max_chars = call.get("max_chars", 12000)
    if type(max_chars) is not int or not 1 <= max_chars <= 100000:
        return "Error: max_chars must be an integer from 1 to 100000"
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


# Ordered validation rules.  The order is part of the contract: the
# required-field pass normalizes bash_batch commands and read_files paths in
# place, and the later per-tool rules validate those normalized lists.  Each
# rule returns the first error message or None.
_TOOL_CALL_RULES: tuple[Callable[[dict, ToolSpec, str], str | None], ...] = (
    _check_unexpected_arguments,
    _check_required_fields,
    _check_write_file_expected_sha256,
    _check_bash_timeout,
    _check_bash_batch_commands,
    _check_read_files_paths,
    _check_browser_action,
    _check_mcp_arguments,
)


def validate_tool_call(call: dict) -> str | None:
    if not isinstance(call, dict):
        return "Error: tool call must be an object"
    tool = call.get("tool")
    if not isinstance(tool, str):
        return "Error: tool must be text"
    spec = TOOL_SPECS.get(tool)
    if spec is None:
        return f"Error: unknown tool {tool!r}"
    for rule in _TOOL_CALL_RULES:
        error = rule(call, spec, tool)
        if error is not None:
            return error
    return None


def validate_spec_call(spec: ToolSpec, call: Mapping[str, Any]) -> str | None:
    """对任意注册的 ToolSpec 做与工具名无关的通用形状校验。

    内置工具的专属语义（超时范围、枚举取值、列表长度等）由
    :func:`validate_tool_call` 按工具名分支处理；领域注入的自定义规格没有
    专属分支，preflight 在这里就把必填缺失、多余字段与必填类型不符拦下，
    避免非法形状流入执行层。显式声明的数组只检查外层类型，元素结构和
    其余 optional 字段由工具自身解释。
    """
    if not isinstance(call, Mapping):
        return "Error: tool call must be an object"
    missing = [key for key in spec.required if key not in call]
    if missing:
        return "Error: missing required fields: " + ", ".join(missing)
    allowed = {"tool", *spec.required, *spec.optional}
    unexpected = sorted(set(call) - allowed)
    if unexpected:
        return f"Error: unexpected argument(s) for {spec.name}: {', '.join(unexpected)}"
    for key in spec.array_fields:
        if key in call and not isinstance(call[key], list):
            return f"Error: {key} must be an array"
    for key in spec.required:
        if key not in spec.array_fields and not isinstance(call.get(key), str):
            return f"Error: {key} must be text"
    return None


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
