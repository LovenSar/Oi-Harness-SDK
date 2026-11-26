"""Tool metadata and argument validation for the local runtime.

The executor still owns the actual side effects.  This module answers three
questions before dispatch: is the tool known, are its required fields present,
and may independent calls run concurrently?
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Mapping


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

    def __post_init__(self) -> None:
        if type(self.max_output_chars) is not int or self.max_output_chars < 1:
            raise ValueError("max_output_chars must be a positive integer")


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
    "kb_search": ToolSpec("kb_search", ("query",), ("category", "limit"),
                          read_only=True, parallel_safe=True, effect=ToolEffect.READ,
                          retry_safe=True, capabilities=("knowledge.read",),
                          micro_compactable=True),
    "read_case_dossier": ToolSpec("read_case_dossier", ("challenge_id",),
                                  read_only=True, parallel_safe=True,
                                  effect=ToolEffect.READ, retry_safe=True,
                                  capabilities=("knowledge.read",),
                                  micro_compactable=True),
    "submit_flag": ToolSpec("submit_flag", (), ("question_id", "unique_code",
                                                "flag", "answer", "value", "text"),
                           network=True, effect=ToolEffect.IRREVERSIBLE,
                           capabilities=("platform.submit",)),
    "record_answer": ToolSpec("record_answer", (), ("question_id", "unique_code",
                                                    "flag", "answer", "value", "text"),
                              effect=ToolEffect.WRITE, retry_safe=True,
                              capabilities=("answer.record",)),
    "mcp": ToolSpec("mcp", ("name",), ("arguments",), network=True,
                    capabilities=("mcp.invoke",)),
    "send_message": ToolSpec("send_message", ("to", "text"), ("kind",),
                             effect=ToolEffect.WRITE,
                             capabilities=("mailbox.send",)),
    "fleet_status": ToolSpec("fleet_status", (), read_only=True,
                             parallel_safe=True, effect=ToolEffect.READ,
                             retry_safe=True, capabilities=("fleet.read",)),
    # Points the local console at a competition and starts the router. The
    # credential stays out of the model context: only the competition and
    # the platform base travel through this call.
    "configure_platform": ToolSpec("configure_platform", ("competition",),
                                   effect=ToolEffect.WRITE,
                                   capabilities=("filesystem.write",)),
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


def answer_text(call: dict):
    for key in ("flag", "answer", "answers", "value", "text"):
        value = call.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)) and any(
                isinstance(item, str) and item.strip() for item in value):
            return [item.strip() for item in value
                    if isinstance(item, str) and item.strip()]
    return ""


def validate_tool_call(call: dict) -> str | None:
    if not isinstance(call, dict):
        return "Error: tool call must be an object"
    tool = call.get("tool")
    if not isinstance(tool, str):
        return "Error: tool must be text"
    spec = TOOL_SPECS.get(tool)
    if spec is None:
        return f"Error: unknown tool {tool!r}"
    allowed = {"tool", *spec.required, *spec.optional}
    unexpected = sorted(set(call) - allowed)
    if unexpected:
        return f"Error: unexpected argument(s) for {tool}: {', '.join(unexpected)}"
    for key in spec.required:
        if tool == "bash_batch" and key == "commands":
            commands = normalized_commands(call.get(key))
            if not commands:
                return "Error: bash_batch needs a non-empty commands list"
            call[key] = commands
            continue
        if tool == "read_files" and key == "paths":
            paths = normalized_paths(call.get(key))
            if not paths:
                return "Error: read_files needs a non-empty paths list"
            call[key] = paths
            continue
        if not isinstance(call.get(key), str):
            if tool == "write_file" and key == "expected_sha256" and call.get(key) is None:
                return ("Error: expected_sha256 is required; use 'missing' for a new "
                        "file or the SHA-256 from the read_file version marker")
            return f"Error: {key} must be text"
    if tool in ("submit_flag", "record_answer"):
        if not answer_text(call):
            return f"Error: {tool} needs flag/answer text"
        if "question_id" in call and not isinstance(call.get("question_id"), str):
            return "Error: question_id must be text"
    if tool == "write_file" and "expected_sha256" in call:
        expected = call["expected_sha256"]
        if (not isinstance(expected, str) or
                (expected != "missing" and
                 (len(expected) != 64 or
                  any(char not in "0123456789abcdef" for char in expected)))):
            return "Error: expected_sha256 must be 'missing' or a lowercase SHA-256"
    if tool == "bash":
        timeout = call.get("timeout", 60)
        if type(timeout) not in {int, float} or not 1 <= timeout <= 300:
            return "Error: timeout must be a finite number from 1 to 300"
    if tool == "bash_batch":
        commands = call.get("commands")
        if len(commands) > 8:
            return "Error: bash_batch accepts at most 8 commands"
        for index, item in enumerate(commands):
            if isinstance(item, str):
                if not item.strip():
                    return f"Error: commands[{index}] must not be empty"
                continue
            if not isinstance(item, dict):
                return f"Error: commands[{index}] must be text or an object"
            if not isinstance(item.get("command"), str) or not item["command"].strip():
                return f"Error: commands[{index}].command must be text"
            timeout = item.get("timeout", call.get("timeout", 60))
            if type(timeout) not in {int, float} or not 1 <= timeout <= 300:
                return f"Error: commands[{index}].timeout must be 1-300 seconds"
        parallel = call.get("max_parallel", 4)
        if type(parallel) is not int or not 1 <= parallel <= 8:
            return "Error: max_parallel must be an integer from 1 to 8"
    if tool == "read_files":
        paths = call.get("paths")
        if len(paths) > 20:
            return "Error: read_files accepts at most 20 paths"
        for index, item in enumerate(paths):
            path = item.get("path") if isinstance(item, dict) else item
            if not isinstance(path, str) or not path.strip():
                return f"Error: paths[{index}] must be text"
        max_chars = call.get("max_chars", 12000)
        if type(max_chars) is not int or not 1 <= max_chars <= 100000:
            return "Error: max_chars must be an integer from 1 to 100000"
    if tool == "kb_search":
        query = call.get("query")
        if not isinstance(query, str) or not query.strip():
            return "Error: kb_search needs a non-empty query"
        category = call.get("category", "auto")
        if category not in ("auto", "solve", "authoring", "awd", "binary", ""):
            return "Error: category must be solve, authoring, awd, binary or auto"
        limit = call.get("limit")
        if "limit" in call and not (
                (isinstance(limit, int) and not isinstance(limit, bool))
                or (isinstance(limit, str) and limit.strip().isdigit())):
            return "Error: limit must be an integer"
    if tool == "read_case_dossier":
        challenge_id = call.get("challenge_id")
        if not isinstance(challenge_id, str) or not challenge_id.strip():
            return "Error: challenge_id must be text"
    if tool == "browser":
        action = call.get("action", "navigate")
        if not isinstance(action, str):
            return "Error: unknown browser action"
        fields = BROWSER_FIELDS.get(action)
        if fields is None:
            return "Error: unknown browser action"
        for key in fields:
            if not isinstance(call.get(key), str):
                return f"Error: {key} must be text"
    if tool == "mcp" and "arguments" in call and not isinstance(
            call.get("arguments"), (dict, str)):
        return "Error: mcp arguments must be an object"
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
