"""声明式命令 deny 规则。精确、前缀、通配三档，平台无关，不做 shell AST。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import os
import re
import shlex


@dataclass(frozen=True)
class DenyRule:
    """一条不可被 grant 或 allow 覆盖的拒绝规则。"""

    tool_name: str
    rule_content: str
    rule_id: str
    source: str = ""

    def __post_init__(self) -> None:
        for name in ("tool_name", "rule_content", "rule_id", "source"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"{name} must be text")
        if not self.tool_name.strip() or not self.rule_id.strip():
            raise ValueError("tool_name and rule_id must not be empty")


_EXPRESSION = re.compile(r"^([A-Za-z_][\w.-]*)\((.*)\)\s*$", re.DOTALL)


def deny_rule_from_expression(expression: str, rule_id: str,
                              source: str = "") -> DenyRule:
    """解析 ``Bash(rm -rf /)``、``Bash(npm:*)``、``Bash(git commit *)``。"""
    if not isinstance(expression, str):
        raise TypeError("deny expression must be text")
    matched = _EXPRESSION.fullmatch(expression.strip())
    if matched is None:
        raise ValueError("deny rule must look like Tool(pattern)")
    return DenyRule(matched.group(1), matched.group(2), rule_id, source)


def freeze_deny_rules(rules) -> tuple[DenyRule, ...]:
    if rules is None:
        return ()
    frozen = tuple(rules)
    if any(not isinstance(item, DenyRule) for item in frozen):
        raise TypeError("deny_rules must be DenyRule values")
    return frozen


def command_text(request) -> str:
    """按 ``arguments_digest`` 的方式读取参数字典，再取出要比对的命令文本。"""
    arguments = dict(request.call.arguments)
    name = request.call.name.casefold()
    if name in {"bash", "bash_batch"} or "command" in request.spec.required:
        command = arguments.get("command")
        if isinstance(command, str):
            return command
    parts: list[str] = []
    for key in request.spec.required:
        if key not in arguments:
            continue
        value = arguments[key]
        if isinstance(value, str):
            parts.append(value)
        else:
            parts.append(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")))
    if parts:
        return " ".join(parts)
    return json.dumps(arguments, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash"})
# Wrappers that only launch another program. They change nothing about what
# the inner command does, so the inner command is what a deny rule must see.
_LAUNCHERS = frozenset({
    "nohup", "setsid", "stdbuf", "nice", "ionice", "time", "command",
    "builtin", "exec",
})
_MAX_UNWRAP_DEPTH = 4

# Long options that are equivalent to their short spelling. Only the ones a
# deny rule cares about are listed; the map is keyed by the long option name
# and holds the short spelling it implies.
_LONG_OPTION_ALIASES = {
    "--recursive": "-r",
    "--force": "-f",
    "--no-preserve-root": "",
    "--preserve-root": "",
    "--dir": "-d",
}


def _quote_aware_segments(text: str) -> list[str]:
    """Split a compound command on top-level ``;``, ``|``, ``&&``, ``||``.

    Quotes and backslash escapes are respected so ``echo "a;b"`` stays one
    segment.  This is a conservative splitter, not a shell parser.
    """
    segments: list[str] = []
    buffer: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            buffer.append(char)
            if char == "\\" and quote == '"' and index + 1 < len(text):
                buffer.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            buffer.append(char)
            index += 1
            continue
        if text.startswith("&&", index) or text.startswith("||", index):
            segments.append("".join(buffer))
            buffer = []
            index += 2
            continue
        if char in {";", "|", "\n"}:
            segments.append("".join(buffer))
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    segments.append("".join(buffer))
    return [segment.strip() for segment in segments if segment.strip()]


def _command_substitutions(text: str) -> list[str]:
    """Return the inner text of ``$(...)`` and backtick substitutions."""
    found: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "`":
            end = text.find("`", index + 1)
            if end == -1:
                break
            found.append(text[index + 1:end])
            index = end + 1
            continue
        if text.startswith("$(", index):
            depth = 1
            cursor = index + 2
            while cursor < len(text) and depth:
                if text[cursor] == "(":
                    depth += 1
                elif text[cursor] == ")":
                    depth -= 1
                cursor += 1
            if depth == 0:
                found.append(text[index + 2:cursor - 1])
            index = cursor
            continue
        index += 1
    return found


def _unwrap_shell(segment: str) -> str:
    """Strip ``sudo``/``env``/launcher wrappers and unwrap ``bash -c '<script>'``.

    Returns an empty string when there is nothing to unwrap.
    """
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        return ""
    index = 0
    stripped = False
    while index < len(tokens):
        base = os.path.basename(tokens[index])
        if base in {"sudo", "doas"}:
            stripped = True
            index += 1
            continue
        if base == "env":
            stripped = True
            index += 1
            while index < len(tokens) and (
                    "=" in tokens[index] or tokens[index].startswith("-")):
                index += 1
            continue
        if base in _LAUNCHERS:
            # A launcher only starts the next program; skip it and any
            # options of its own so the inner command becomes visible.
            stripped = True
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            continue
        if base in _SHELLS:
            rest = tokens[index + 1:]
            if "-c" in rest:
                position = rest.index("-c")
                if position + 1 < len(rest):
                    return rest[position + 1]
            return ""
        break
    if stripped and index < len(tokens):
        return " ".join(tokens[index:])
    return ""


def _short_option_form(command: str) -> str:
    """Rewrite long options to their short spelling.

    ``rm --recursive --force /`` and ``rm -rf /`` are the same request, so a
    deny rule written for one must cover the other. Only the options listed in
    ``_LONG_OPTION_ALIASES`` are rewritten; everything else is left alone.
    """
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return command
    if not tokens:
        return command
    rewritten: list[str] = []
    # Short flags that came from long options are merged into one cluster, so
    # ``--recursive --force`` becomes ``-rf`` rather than ``-r -f``.
    pending_flags: list[str] = []
    changed = False

    def flush() -> None:
        if pending_flags:
            rewritten.append("-" + "".join(pending_flags))
            pending_flags.clear()

    for token in tokens:
        name = token.split("=", 1)[0]
        if name in _LONG_OPTION_ALIASES:
            replacement = _LONG_OPTION_ALIASES[name]
            value = token.split("=", 1)[1] if "=" in token else None
            changed = True
            if not replacement:
                continue
            if replacement.startswith("-") and len(replacement) == 2:
                pending_flags.append(replacement[1])
                continue
            flush()
            rewritten.append(replacement + (("=" + value) if value else ""))
            continue
        flush()
        rewritten.append(token)
    flush()
    if not changed:
        return command
    return " ".join(rewritten)


def command_variants(command: str) -> list[str]:
    """Every string a deny rule should be tested against.

    Includes the raw command, each top-level segment, shell-wrapped scripts,
    wrapper-stripped forms and command substitutions.  The goal is to close
    the cheapest bypasses, not to model shell semantics exactly.
    """
    variants: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        normalised = " ".join(str(value).split())
        if normalised and normalised not in seen:
            seen.add(normalised)
            variants.append(normalised)

    def walk(text: str, depth: int) -> None:
        if depth > _MAX_UNWRAP_DEPTH:
            return
        add(text)
        short_form = _short_option_form(text)
        if short_form != text:
            add(short_form)
        for segment in _quote_aware_segments(text):
            add(segment)
            for inner in _command_substitutions(segment):
                walk(inner, depth + 1)
            unwrapped = _unwrap_shell(segment)
            if unwrapped:
                walk(unwrapped, depth + 1)

    walk(command, 0)
    return variants


def command_variants_for_request(request) -> list[str]:
    """Read every command a bash/bash_batch call may execute.

    ``bash_batch`` carries a list, so matching the whole JSON blob would let a
    denied command hide beside harmless siblings.
    """
    arguments = dict(request.call.arguments)
    name = request.call.name.casefold()
    commands: list[str] = []
    if name == "bash_batch":
        raw = arguments.get("commands")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError):
                raw = [raw]
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str):
                    commands.append(item)
                elif isinstance(item, Mapping):
                    value = item.get("command")
                    if isinstance(value, str):
                        commands.append(value)
    if name in {"bash", "bash_batch"} or "command" in request.spec.required:
        value = arguments.get("command")
        if isinstance(value, str):
            commands.append(value)
    if not commands:
        commands.append(command_text(request))
    variants: list[str] = []
    for command in commands:
        variants.extend(command_variants(command))
    return variants


def command_matches(rule_content: str, command: str) -> bool:
    """精确全等、``前缀:*``、通配 ``*``。尾部 `` *`` 且只有这一处通配时参数可选。"""
    if not isinstance(rule_content, str) or not isinstance(command, str):
        return False
    tokens = _scan(rule_content)
    wilds = [index for index, (kind, _) in enumerate(tokens) if kind == "wild"]
    if not wilds:
        return command == _literal(tokens)
    if (len(wilds) == 1 and wilds[0] == len(tokens) - 1 and len(tokens) >= 2
            and tokens[-2] == ("lit", ":")):
        prefix = _literal(tokens[:-2])
        if not prefix:
            return False
        return command == prefix or command.startswith(prefix + " ")
    if (len(wilds) == 1 and tokens[-1][0] == "wild" and len(tokens) >= 2
            and tokens[-2] == ("lit", " ")):
        prefix = _literal(tokens[:-2])
        return re.fullmatch(re.escape(prefix) + "(?: .*)?", command) is not None
    body = "".join(".*" if kind == "wild" else re.escape(text) for kind, text in tokens)
    return re.fullmatch(body, command) is not None


def matching_deny(request, rules) -> DenyRule | None:
    """按声明顺序返回第一条命中的 deny 规则。空表不命中。"""
    if not rules:
        return None
    variants = command_variants_for_request(request)
    tool = request.call.name.casefold()
    # A Bash(...) rule also governs bash_batch: it is the same shell surface.
    tool_names = {tool, "*"}
    if tool == "bash_batch":
        tool_names.add("bash")
    for rule in rules:
        if not isinstance(rule, DenyRule):
            continue
        if rule.tool_name.casefold() not in tool_names:
            continue
        if any(command_matches(rule.rule_content, command)
               for command in variants):
            return rule
    return None


# Baseline shell safeguards shipped with the kernel.  Domains may extend the
# list; these rules only block obviously destructive commands.
_DEFAULT_DENY_EXPRESSIONS = (
    ("Bash(rm -rf /)", "default.rm_root"),
    ("Bash(mkfs*)", "default.mkfs"),
    ("Bash(dd if=* of=/dev/*)", "default.dd_device"),
    ("Bash(shutdown*)", "default.shutdown"),
    ("Bash(reboot*)", "default.reboot"),
    ("Bash(poweroff*)", "default.poweroff"),
    ("Bash(:(){ :|:& };:)", "default.fork_bomb"),
)


def default_deny_rules() -> tuple[DenyRule, ...]:
    """Return the built-in destructive-command deny rules."""
    return tuple(deny_rule_from_expression(expression, rule_id, source="builtin")
                 for expression, rule_id in _DEFAULT_DENY_EXPRESSIONS)


def _scan(pattern: str) -> list[tuple[str, str]]:
    """``\\`` 与 ``\\*`` 是字面量，其余 ``*`` 是通配。不按路径分隔符分支。"""
    tokens: list[tuple[str, str]] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\" and index + 1 < len(pattern) and pattern[index + 1] in {"\\", "*"}:
            tokens.append(("lit", pattern[index + 1]))
            index += 2
            continue
        if char == "*":
            tokens.append(("wild", "*"))
            index += 1
            continue
        tokens.append(("lit", char))
        index += 1
    return tokens


def _literal(tokens: list[tuple[str, str]]) -> str:
    return "".join(text for kind, text in tokens if kind == "lit")
