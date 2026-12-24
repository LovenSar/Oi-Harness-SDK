"""只读快照的声明索引。位置用于定位，不代表已读取的正文。"""
from __future__ import annotations

import ast
import re

_FALLBACK = re.compile(
    r"^\s*(?:(?:public|private|protected|export|static|async|function|def|class)\s+)+"
    r"([\w$]+)\s*[(<{:]|^\s*(?:export )?const\s+([\w$]+)\s*=\s*(?:async\s*)?\(")


def _declarations(ext, source):
    if ext == "py":
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node.lineno, node.end_lineno, node.name
        return

    from tree_sitter import Language, Parser, Query, QueryCursor

    if ext == "go":
        import tree_sitter_go as grammar
        types = ("method_declaration", "function_declaration")
    else:
        import tree_sitter_java as grammar
        types = ("constructor_declaration", "method_declaration")
    language = Language(grammar.language())
    tree = Parser(language).parse(source.encode())
    query = Query(language, " ".join(f"({kind}) @decl" for kind in types))
    for node in QueryCursor(query).captures(tree.root_node).get("decl", ()):
        name = node.child_by_field_name("name")
        if not name or name.is_missing:
            continue
        start = node.start_point.row + 1
        # 只把紧贴声明的文档注释标出来，不把注释等同于实现。
        previous = node.prev_named_sibling
        if ext == "java" and previous and previous.type == "block_comment":
            if previous.end_point.row + 1 == node.start_point.row and previous.text.startswith(b"/**"):
                start = previous.start_point.row + 1
        yield start, node.end_point.row + 1, name.text.decode()


def symbols(path, lines):
    ext = path.rsplit(".", 1)[-1].lower()
    if ext in {"py", "go", "java"}:
        rows = sorted(_declarations(ext, "\n".join(lines)))
        if rows:
            return [f"{start}-{end}:{name[:60]}" for start, end, name in rows[:100]]
    out = []
    for i, line in enumerate(lines, 1):
        match = _FALLBACK.match(line)
        if match:
            out.append(f"{i}:{(match[1] or match[2])[:60]}")
        if len(out) == 100:
            break
    return out


def decision_notes(path, rows, inputs):
    """只对本次读出的行生成提示，不把派生文本当成新的引用依据。"""
    if path.lower().endswith(".py"):
        changes = {}
        for n, text in rows.items():
            if not text.lstrip().startswith("if ") or n + 1 not in rows:
                continue
            try:
                branch = ast.parse(text.lstrip() + "\n    " + rows[n+1].strip()).body[0]
            except (SyntaxError, ValueError, RecursionError, IndexError):
                continue
            if not isinstance(branch, ast.If) or len(branch.body) != 1:
                continue
            assign = branch.body[0]
            if (not isinstance(assign, ast.Assign) or len(assign.targets) != 1
                    or not isinstance(assign.targets[0], ast.Name)):
                continue
            key = assign.targets[0].id
            changes.setdefault(key, []).append((n, text.strip(), rows[n+1].strip()))
        for group in changes.values():
            if len(group) >= 2 and group[-1][0] - group[0][0] <= 40:
                yield "逐项核对同一变量的条件赋值，未命中该条件时不执行对应赋值：" + "；".join(
                    f"{n} {test} {assignment}" for n, test, assignment in group)
                yield from case_notes(group, inputs)
    elif path.lower().endswith(".go"):
        yield from go_exits(rows)
        for n, text in rows.items():
            if (text.strip().startswith("if ") and "&&" in text and text.rstrip().endswith("{")):
                yield f"第 {n} 行合取条件 {text.strip()}，核对全部前提及未命中后的路径。"
    elif path.lower().endswith(".java"):
        for n, exception in callback_exceptions(rows):
            yield f"第 {n} 行 @throws {exception}，区分调用时异常和回调交付的错误。"


def callback_exceptions(rows):
    """定位同一段 Javadoc 中并存的回调和异常声明。"""
    block = []
    previous = 0
    for n, line in sorted(rows.items()):
        if previous + 1 != n or "/**" in line:
            block = []
        previous = n
        if not line.strip().startswith(("*", "/**")):
            block = []
            continue
        block.append(line)
        match = re.search(r"@(?:throws|exception)\s+([\w.]+)", line)
        if match and any(re.search(r"\bcallback\b", part, re.I) for part in block):
            yield n, match[1].rsplit(".", 1)[-1]
        if "*/" in line:
            block = []


def case_notes(group, inputs):
    """对合取式中的字符串相等或不等条件做局部代入，不执行项目代码。"""
    rules = []
    for n, test, assignment in group:
        branch = ast.parse(test + "\n    " + assignment).body[0]
        assign = branch.body[0]
        if not (isinstance(branch.test, ast.BoolOp) and isinstance(branch.test.op, ast.And)
                and isinstance(assign.value, ast.Constant) and isinstance(assign.value.value, str)):
            continue
        for term in branch.test.values:
            if (isinstance(term, ast.Compare) and isinstance(term.left, ast.Name)
                    and term.left.id == assign.targets[0].id and len(term.ops) == 1
                    and isinstance(term.ops[0], (ast.Eq, ast.NotEq))
                    and isinstance(term.comparators[0], ast.Constant)
                    and isinstance(term.comparators[0].value, str)):
                rules.append((n, term.comparators[0].value, isinstance(term.ops[0], ast.Eq),
                              assign.value.value))
    if not rules or not inputs.intersection(value for _, value, _, _ in rules):
        return
    for n, value, equal, result in rules:
        row = "，".join(f"{arg}→{result if (arg == value) == equal else '该项不赋值'}"
                       for arg in sorted(inputs))
        yield f"行 {n} 的其他合取条件均成立时：{row}"


def go_exits(rows):
    """识别无 else 且最后一条语句为 return 的 Go if，限制为完整可见区间。"""
    if not rows:
        return
    import tree_sitter_go
    from tree_sitter import Language, Parser, Query, QueryCursor

    first, last = min(rows), max(rows)
    source = "\n".join(rows.get(i, "") for i in range(first, last + 1))
    language = Language(tree_sitter_go.language())
    tree = Parser(language).parse(source.encode())
    query = Query(language, "(if_statement) @guard")
    nodes = QueryCursor(query).captures(tree.root_node).get("guard", ())
    for node in sorted(nodes, key=lambda item: item.start_byte):
        start, end = node.start_point.row + first, node.end_point.row + first
        if (node.has_error or node.child_by_field_name("alternative")
                or not all(n in rows for n in range(start, end + 1))):
            continue
        block = node.child_by_field_name("consequence")
        statements = [n for n in block.named_children if n.type != "comment"]
        if len(statements) == 1 and statements[0].type == "statement_list":
            statements = [n for n in statements[0].named_children if n.type != "comment"]
        if not statements or statements[-1].type != "return_statement":
            continue
        if not any(n.type == "if_statement" for n in statements):
            continue
        condition = " ".join(node.child_by_field_name("condition").text.decode().split())
        yield (f"行 {start}-{end}：外层 {condition} 成立时，即使内层 if 未命中，走到块尾也"
               f"在第 {statements[-1].start_point.row + first} 行 return，不进入块后逻辑。"
               "分别说明内层命中、未命中及外层未命中三条路径。")
