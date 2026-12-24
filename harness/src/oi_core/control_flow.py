"""TypeScript/JavaScript 中可直接判定的顺序守卫。复杂嵌套不扁平化。"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class GuardChain:
    path: str
    start: int
    end: int
    parameter: str
    branches: tuple[tuple[str, str], ...]

    def hint(self):
        order = " → ".join(f"{condition} ⇒ {action}" for condition, action in self.branches)
        return f"{self.path}:{self.start}-{self.end} catch({self.parameter}) {order}"

    def relevant(self, answer, refs, unique):
        named = unique and len(self.parameter) > 2 and re.search(
            r"(?<![a-zA-Z0-9_$])" + re.escape(self.parameter) + r"(?![a-zA-Z0-9_$])", answer)
        return bool(named or any(label == self.path and len(a) <= 10 and len(b) <= 10
                                 and int(a) <= self.end and int(b) >= self.start
                                 for label, a, b in refs))

    def covered(self, answer):
        # 优先要求同一段按序解释，不能用其他段落中碰巧出现的词凑齐。
        for paragraph in re.split(r"\n\s*\n", answer):
            if self.parameter not in paragraph:
                continue
            rest = re.sub(r"\s+|[`]", "", paragraph)
            for condition, action in self.branches:
                marker = re.escape(re.sub(r"\s+", "", action))
                ending = r"(?![a-zA-Z0-9_$.?(+*/\[\-])"
                if condition != "else":
                    expected = re.escape(re.sub(r"\s+", "", condition[1:-1]))
                    guard = rf"(?<![a-zA-Z0-9_$!.])(?:if\({expected}\)|\({expected}\)|{expected})"
                    pattern = guard + r"(?:⇒|=>|→|->|则|时|[:：]|\{…?)" + marker + ending
                else:
                    pattern = r"(?<![a-zA-Z0-9_$])" + marker + ending
                match = re.search(pattern, rest)
                if not match:
                    break
                rest = rest[match.end():]
            else:
                return True
        return False


def _exit(node):
    if node.type == "statement_block":
        nodes = [s for s in node.named_children if s.type != "comment"]
        if not nodes or any(s.type not in ("expression_statement", "lexical_declaration")
                            for s in nodes[:-1]):
            return None
        node = nodes[-1]
    if node.type not in ("continue_statement", "break_statement", "throw_statement", "return_statement"):
        return None
    text = node.text.decode().strip().rstrip(";")
    return text if re.fullmatch(r"(?:continue|break|return|throw)(?:\s+[\w$]+)?", text) else None


def _chain(path, node):
    param = node.child_by_field_name("parameter")
    body = node.child_by_field_name("body")
    if node.has_error or not param or param.type != "identifier" or not body:
        return
    branches = []
    for stmt in body.named_children:
        if stmt.type in ("expression_statement", "lexical_declaration", "comment"):
            continue
        if stmt.type == "if_statement" and not stmt.child_by_field_name("alternative"):
            condition = " ".join(stmt.child_by_field_name("condition").text.decode().split())
            action = _exit(stmt.child_by_field_name("consequence"))
        else:
            condition, action = "else", _exit(stmt)
        if not action or len(condition) > 220:
            return
        branches.append((condition, action))
        if condition == "else":
            if 3 <= len(branches) <= 6:
                return GuardChain(path, node.start_point.row + 1, node.end_point.row + 1,
                                  param.text.decode(), tuple(branches))
            return


def guard_chains(files):
    from tree_sitter import Language, Parser, Query, QueryCursor
    import tree_sitter_typescript as grammar

    for path, lines in files.items():
        ext = path.lower().rsplit(".", 1)[-1]
        if ext not in {"ts", "tsx", "js", "jsx", "mjs", "cjs"}:
            continue
        lang = Language(grammar.language_tsx() if ext in {"tsx", "jsx"} else grammar.language_typescript())
        tree = Parser(lang).parse("\n".join(lines).encode())
        query = Query(lang, "(catch_clause) @handler")
        nodes = QueryCursor(query).captures(tree.root_node).get("handler", ())
        for node in sorted(nodes, key=lambda item: item.start_byte):
            chain = _chain(path, node)
            if chain:
                yield chain
