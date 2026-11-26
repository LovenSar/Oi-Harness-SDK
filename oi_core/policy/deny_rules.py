"""声明式命令 deny 规则。精确、前缀、通配三档，平台无关，不做 shell AST。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re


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
    command = command_text(request)
    tool = request.call.name.casefold()
    for rule in rules:
        if not isinstance(rule, DenyRule):
            continue
        if rule.tool_name.casefold() not in {tool, "*"}:
            continue
        if command_matches(rule.rule_content, command):
            return rule
    return None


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
