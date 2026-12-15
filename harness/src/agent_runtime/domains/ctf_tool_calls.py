"""模型回复中的工具调用解析族：DSML / JSON / 嵌入块 / 转义修复。

解析器只依赖输入文本与本模块显式常量，不读取任何外层模块全局状态；
唯一的跨调用状态是 ``last_parse_report``（最近一次解析分支报告），
供可观测性探针读取。champion 入口保留同签名薄包装供 core 装配与既有测试。
"""
from __future__ import annotations

import html
import json
import re
import shlex
from typing import Any, Mapping

# 候选 flag 抽取（与提交/收割侧共用同一形状约定）。
FLAG_RE = re.compile(r'(?:FLAG|flag|CTF|ctf|HTB|htb)\{[^}\s{}"\']{4,200}\}')

KNOWN_TOOL_NAMES = frozenset({
    "bash", "read_file", "write_file", "submit_flag", "record_answer",
    "kb_search", "read_case_dossier", "browser", "oob", "mcp",
})

_JSON_SIMPLE_ESCAPES = frozenset('"\\/bfnrt')

# DeepSeek V4 在不开 tools 时仍会输出原生调用标记：
# <｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="bash"> ...
DSML_INVOKE_RE = re.compile(
    r'<[^>\n]*?invoke\s+name="([^"]+)"[^>]*>(.*?)</[^>\n]*?invoke>', re.S)
# Some replies omit the closing invoke tag. The opening tag still names the
# tool, so use it instead of inferring a different tool from parameter names.
DSML_INVOKE_OPEN_RE = re.compile(
    r'<[^>\n]*?invoke\s+name="([^"]+)"[^>]*>', re.I)
DSML_MARKER_RE = re.compile(r'<[^>\n]*?DSML[^>\n]*>', re.I)
# Some replies lose the ``name=`` inside the parameter tag. Accept both spellings.
DSML_PARAM_NAME_RE = re.compile(
    r'parameter\s*(?:name\s*=\s*|=\s*)?["\']([^"\']+)["\']', re.I)
DSML_PARAM_RE = re.compile(
    r'<[^>\n]*?parameter\s*(?:name\s*=\s*|=\s*)?["\']([^"\']+)["\'][^>]*>(.*?)'
    # The next-parameter lookahead must require the full start tag. A bare
    # `<...parameter` also matches shell redirects such as `wc -c < $f)` and
    # then swallows the rest of the command up to the closing marker.
    r'(?=</[^>\n]*?parameter>|<[^>\n]*?parameter\s*(?:name\s*=\s*|=\s*)?["\']|'
    r'</[^>\n]*?invoke>|$)', re.S)

_MARKDOWN_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S)

_DSML_REQUIRED_ARGUMENTS = {
    "bash": ("command",),
    "read_file": ("path",),
    "write_file": ("path", "content", "expected_sha256"),
    "kb_search": ("query",),
    "read_case_dossier": ("challenge_id",),
    "mcp": ("name",),
}

# 纯文本兜底：回复以常见安全工具名开头时，按 bash 命令处理。
_PLAIN_COMMAND_PREFIXES = (
    "nmap", "curl", "sqlmap", "ffuf", "gobuster", "nuclei", "python3",
    "r2", "gdb", "strings", "cat", "ls", "nc", "openssl", "binwalk",
)


class _ParseReport:
    """最近一次解析报告的可变容器（原地更新，保持 dict 引用稳定）。"""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}


_report = _ParseReport()
last_parse_report: dict[str, Any] = _report.data


def native_tool_call(message: Mapping[str, Any]) -> str | None:
    """Normalize a provider native ``tool_calls`` batch into the text protocol."""
    calls = message.get("tool_calls") if isinstance(message, dict) else None
    if not isinstance(calls, list) or not calls:
        return None
    normalized = []
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        arguments = function.get("arguments") if isinstance(function, dict) else None
        malformed = False
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except (TypeError, ValueError):
                malformed = True
        if not isinstance(arguments, dict):
            malformed = True
            arguments = {}
        item = dict(arguments)
        item["tool"] = name if isinstance(name, str) and name else "__invalid_native_tool_call__"
        if malformed:
            item["__malformed_arguments__"] = True
        if isinstance(call, dict) and isinstance(call.get("id"), str) and call["id"].strip():
            item["tool_call_id"] = call["id"]
        normalized.append(item)
    value = normalized[0] if len(normalized) == 1 else normalized
    return json.dumps(value, ensure_ascii=False)


def repair_json_newlines(s: str) -> str:
    out, in_str, esc = [], False, False
    for ch in s:
        if esc:
            out.append(ch); esc = False; continue
        if ch == "\\":
            out.append(ch); esc = True; continue
        if ch == '"':
            in_str = not in_str; out.append(ch); continue
        if in_str and ch == "\n":
            out.append("\\n"); continue
        if in_str and ch == "\t":
            out.append("\\t"); continue
        if in_str and ch == "\r":
            continue
        out.append(ch)
    return "".join(out)


def repair_json_escapes(s: str) -> str:
    """Drop one excess backslash from LLM over-escaped JSON strings.

    Models often write ``\\\\\\$NAME`` when they mean the JSON text ``\\\\$``.
    JSON has no ``\\$`` escape, so the whole call is discarded and a healthy
    tool round turns into a plain answer. Collapsing odd backslash runs
    before non-escape characters preserves the intended shell text.
    """
    out = []
    in_str = False
    i = 0
    while i < len(s):
        ch = s[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue
        if ch == '"':
            out.append(ch)
            in_str = False
            i += 1
            continue
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        start = i
        while i < len(s) and s[i] == "\\":
            i += 1
        run = i - start
        nxt = s[i] if i < len(s) else ""
        out.append("\\" * run)
        if nxt == "u":
            continue
        if run % 2 and nxt and nxt not in _JSON_SIMPLE_ESCAPES:
            out.pop()
            run -= 1
            out.append("\\" * run)
        if nxt and run % 2 == 0 and nxt in _JSON_SIMPLE_ESCAPES:
            continue
        if nxt and run % 2 == 1 and nxt in _JSON_SIMPLE_ESCAPES:
            out.append(nxt)
            i += 1
    return "".join(out)


def infer_tool_call(obj: Any) -> dict[str, Any] | None:
    """Accept the compact JSON shapes models emit without a tool field."""
    if not isinstance(obj, dict):
        return None
    if "tool" in obj:
        return obj
    if "command" in obj:
        return {"tool": "bash", **obj}
    if "path" in obj and "content" in obj:
        return {"tool": "write_file", **obj}
    if "path" in obj:
        return {"tool": "read_file", **obj}
    if "query" in obj:
        return {"tool": "kb_search", **obj}
    if "challenge_id" in obj and "flag" not in obj and "answer" not in obj:
        return {"tool": "read_case_dossier", **obj}
    if "name" in obj and "arguments" in obj:
        return {"tool": "mcp", **obj}
    action = str(obj.get("action") or "")
    if action in {"domain", "poll"}:
        return {"tool": "oob", **obj}
    if action in {"navigate", "text", "click", "fill", "eval"}:
        return {"tool": "browser", **obj}
    if "url" in obj:
        return {"tool": "browser", **obj}
    if "flag" in obj or "answer" in obj:
        return {"tool": "submit_flag", **obj}
    return None


def scan_tool_json(text: str) -> dict[str, Any] | None:
    dec = json.JSONDecoder()
    variants = [text, repair_json_newlines(text)]
    for repaired in (repair_json_escapes(text),
                     repair_json_escapes(repair_json_newlines(text))):
        if repaired not in variants:
            variants.append(repaired)
    for variant in variants:
        for i, ch in enumerate(variant):
            if ch != "{":
                continue
            try:
                obj, _ = dec.raw_decode(variant, i)
            except ValueError:
                continue
            inferred = infer_tool_call(obj)
            if inferred is not None:
                return inferred
    return None


def _parse_dsml_tool_call(text: str) -> dict[str, Any] | None:
    match = DSML_INVOKE_RE.search(text)
    if match:
        name = html.unescape(match.group(1)).strip()
        body = match.group(2)
    else:
        opened = DSML_INVOKE_OPEN_RE.search(text)
        if opened:
            name = html.unescape(opened.group(1)).strip()
            body = text[opened.end():]
        else:
            body = text
            parameters = {match.group(1).strip()
                          for match in DSML_PARAM_NAME_RE.finditer(text)}
            if "command" in parameters:
                name = "bash"
            elif "flag" in parameters:
                name = "submit_flag"
            elif "content" in parameters:
                name = "write_file"
            elif "path" in parameters:
                name = "read_file"
            elif "query" in parameters:
                name = "kb_search"
            elif "challenge_id" in parameters:
                name = "read_case_dossier"
            else:
                return None
    if not name:
        return None
    arguments: dict[str, Any] = {}
    for param in DSML_PARAM_RE.finditer(body):
        key = html.unescape(param.group(1)).strip()
        value = html.unescape(param.group(2))
        # Some replies close the call without closing the parameter, so the
        # captured value carries the trailing invoke/calls markers.
        value = re.sub(
            r'(?:\s*</[^>\n]*(?:DSML|parameter|invoke|calls)[^>\n]*>)+$', '',
            value, flags=re.I).strip("\n")
        if key:
            arguments[key] = value
    if name == "bash" and "timeout" in arguments:
        try:
            arguments["timeout"] = int(float(arguments["timeout"]))
        except (TypeError, ValueError):
            pass
    required = _DSML_REQUIRED_ARGUMENTS.get(name)
    if required and not any(key in arguments for key in required):
        # A truncated invoke can leave only the open tag. Treat it as an
        # incomplete tool response so the provider retry path runs instead of
        # executing an empty call and feeding the same error back.
        return None
    return {"tool": name, **arguments}


def parse_tool_call(response: str) -> dict[str, Any] | None:
    text = strip_reasoning_blocks(response).strip()
    if not text and isinstance(response, str):
        text = response.strip()
    # A DSML block may contain JSON arguments of its own, e.g. a curl body.
    # Scan the wrapper first so the inner JSON is not mistaken for the call.
    marker = DSML_MARKER_RE.search(text)
    if marker and not text[:marker.start()].strip():
        obj = _parse_dsml_tool_call(text)
        if obj:
            return obj
    obj = scan_tool_json(text)
    if not obj:
        m = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
        if m:
            obj = scan_tool_json(m.group(1))
    if obj:
        return obj
    obj = _parse_dsml_tool_call(text)
    if obj:
        return obj
    for cmd in _PLAIN_COMMAND_PREFIXES:
        if text.startswith(cmd):
            return {"tool": "bash", "command": text, "timeout": 60}
    m = FLAG_RE.search(text)
    if m:
        return {"tool": "submit_flag", "flag": m.group(0)}
    if "import " in text[:100]:
        return {"tool": "bash", "command": f"python3 -c {shlex.quote(text)}", "timeout": 60}
    return None


def _parse_dsml_parameter_calls(text: str) -> list[dict[str, Any]]:
    """Recover calls when the model emits parameter blocks without invoke wrappers.

    DeepSeek sometimes drops the invoke tags and emits several top-level
    parameter blocks. Parsing only the last one silently discards the earlier
    commands, so the solver never sees their results and repeats them.
    """
    calls = []
    for param in DSML_PARAM_RE.finditer(text):
        name = html.unescape(param.group(1)).strip()
        value = html.unescape(param.group(2)).strip()
        if not name or not value or name == "timeout":
            continue
        call = _parse_dsml_tool_call(param.group(0))
        if call:
            calls.append(call)
    return calls


def _json_tool_calls(text: str) -> list[dict[str, Any]] | None:
    """Return calls when text is directly valid JSON, else None."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, list):
        inferred = [infer_tool_call(item) for item in value if isinstance(item, dict)]
        return inferred if inferred and len(inferred) == len(value) else None
    inferred = infer_tool_call(value)
    return [inferred] if inferred else None


def _embedded_tool_call(text: str) -> dict[str, Any] | None:
    """Return the first inferable JSON object embedded in text."""
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, index)
        except ValueError:
            continue
        inferred = infer_tool_call(obj)
        if inferred is not None:
            return inferred
    return None


def _dsml_calls(text: str) -> list[dict[str, Any]]:
    """Return the calls that the DSML branches recover from text."""
    blocks = list(DSML_INVOKE_RE.finditer(text))
    if len(blocks) > 1:
        calls = [call for call in (_parse_dsml_tool_call(block.group(0))
                                   for block in blocks) if call]
        if calls:
            return calls
    if not blocks and not DSML_INVOKE_OPEN_RE.search(text):
        calls = _parse_dsml_parameter_calls(text)
        if len(calls) > 1:
            return calls
    call = _parse_dsml_tool_call(text)
    return [call] if call else []


def _parse_mode(text: str, calls: list[dict[str, Any]]) -> str:
    """Classify which parser branch produced the returned calls."""
    if not calls:
        return "none"
    stripped = text.strip()
    candidates = [stripped]
    match = _MARKDOWN_FENCE_RE.search(stripped)
    if match:
        candidates.append(match.group(1).strip())
    for candidate in candidates:
        if _json_tool_calls(candidate) is not None:
            return "json"
    for candidate in candidates:
        if _json_tool_calls(repair_json_escapes(candidate)) is not None:
            return "json_repair"
    if _dsml_calls(stripped) == calls:
        return "dsml"
    for candidate in candidates:
        if _embedded_tool_call(candidate) is not None:
            return "json"
    for candidate in candidates:
        if _embedded_tool_call(repair_json_escapes(candidate)) is not None:
            return "json_repair"
    for candidate in candidates:
        if _embedded_tool_call(repair_json_newlines(candidate)) is not None:
            return "json_repair"
    return "text"


# 推理模型会把思考过程直接写进 content：<think>…</think> 或未闭合的 <think>。
# 这些块不是工具调用，先剥掉再解析，否则整轮回复被判 unparsed 白烧一次请求。
_THINK_BLOCK_RE = re.compile(r"(?is)<(?:think|reasoning)>.*?</(?:think|reasoning)>")
_THINK_OPEN_RE = re.compile(r"(?is)<(?:think|reasoning)>")
_INTERNAL_NOTE_RE = re.compile(r"(?is)<internal[_ ]note>.*?</internal[_ ]note>")


def strip_reasoning_blocks(text: str) -> str:
    """Drop reasoning wrappers while keeping any tool call that follows them."""
    if not isinstance(text, str) or "<" not in text:
        return text
    cleaned = _THINK_BLOCK_RE.sub("", text)
    cleaned = _INTERNAL_NOTE_RE.sub("", cleaned)
    cleaned = _THINK_OPEN_RE.sub("", cleaned)
    return cleaned.strip()


# DeepSeek 另一原生方言：tool▁call 块内用 parameter▁name 段依次给出工具名与参数。
DS_NATIVE_CALL_RE = re.compile(
    r"<[^>\n]*tool▁call[^>\n]*>(.*?)</[^>\n]*tool▁call[^>\n]*>", re.S)
DS_NATIVE_PARAM_OPEN_RE = re.compile(r"<[^>\n]*parameter▁name[^>\n]*>")


def _parse_deepseek_native(text: str) -> list[dict[str, Any]]:
    """Recover tool calls emitted as DeepSeek tool▁call markup in plain content."""
    if "tool▁call" not in text:
        return []
    calls: list[dict[str, Any]] = []
    for block in DS_NATIVE_CALL_RE.finditer(text):
        parts = [html.unescape(p).strip()
                 for p in DS_NATIVE_PARAM_OPEN_RE.split(block.group(1))]
        parts = [p for p in parts if p]
        if not parts:
            continue
        name = parts[0]
        raw = parts[1] if len(parts) > 1 else ""
        raw = re.sub(r"</[^>\n]*(?:tool▁call|parameter▁name)[^>\n]*>.*$",
                     "", raw, flags=re.S).strip()
        args: dict[str, Any] | None = None
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                args = parsed
        except ValueError:
            pass
        if args is None:
            required = _DSML_REQUIRED_ARGUMENTS.get(name)
            if required and raw:
                args = {required[0]: raw}
        if args is not None:
            calls.append({"tool": name, **args})
    return calls


def _parse_tool_calls_inner(response: str) -> list[dict[str, Any]]:
    """Parse one call, a JSON array, or several DSML invoke blocks."""
    raw = response.strip() if isinstance(response, str) else ""
    text = strip_reasoning_blocks(raw).strip()
    candidates = [text]
    match = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    if match:
        candidates.append(match.group(1).strip())
    if raw and raw != text:
        # 少数模型把调用写在 think 块里；清理版失败时仍按原文再试一次。
        candidates.append(raw)
    for candidate in candidates:
        value = None
        for variant in (candidate, repair_json_escapes(candidate)):
            try:
                value = json.loads(variant)
                break
            except ValueError:
                continue
        if not isinstance(value, list):
            continue
        calls = [infer_tool_call(item) for item in value if isinstance(item, dict)]
        if calls and len(calls) == len(value):
            return calls
    native = _parse_deepseek_native(text)
    if native:
        return native
    # DeepSeek emits one invoke block per call. Parsing only the first silently
    # drops the rest, so the solver never sees those results and repeats them.
    blocks = list(DSML_INVOKE_RE.finditer(text))
    if len(blocks) > 1:
        calls = []
        for block in blocks:
            call = _parse_dsml_tool_call(block.group(0))
            if call:
                calls.append(call)
        if calls:
            return calls
    if not blocks and not DSML_INVOKE_OPEN_RE.search(text):
        calls = _parse_dsml_parameter_calls(text)
        if len(calls) > 1:
            return calls
    call = parse_tool_call(text) or (parse_tool_call(raw) if raw != text else None)
    return [call] if call else []


def parse_tool_calls(response: str) -> list[dict[str, Any]]:
    """Parse one call or several blocks and record how the reply was read."""
    calls = _parse_tool_calls_inner(response)
    text = response if isinstance(response, str) else ""
    _report.data.clear()
    _report.data.update({
        "source_chars": len(text),
        "tool_calls": len(calls),
        "mode": _parse_mode(text, calls),
        "repaired": repair_json_escapes(text) != text,
        "has_markdown_fence": bool(_MARKDOWN_FENCE_RE.search(text)),
        "has_dsml": bool(DSML_MARKER_RE.search(text) or DSML_INVOKE_RE.search(text)
                         or DSML_INVOKE_OPEN_RE.search(text)),
        "unknown_tool": any(not isinstance(call, dict)
                            or call.get("tool") not in KNOWN_TOOL_NAMES
                            for call in calls),
    })
    return calls


def incomplete_tool_response(text: Any) -> bool:
    """A DSML marker with no parseable call is a truncated tool call, not an answer."""
    if not isinstance(text, str) or not text.strip():
        return False
    if not DSML_MARKER_RE.search(text):
        return False
    return not parse_tool_calls(text)
