"""敏感信息检测与脱敏。

知识引擎在索引任何文本之前都必须先经过这里：命中敏感模式的内容会被替换为
``[REDACTED:<kind>]``，私钥文件则由调用方整体拒绝。

本模块不依赖 knowledge_engine 的其他模块，可独立使用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

#: 路径中任意一段命中即拒绝读取的目录名。
BLOCKED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        "runs-native",
        "logs",
        "data",
        "__pycache__",
        ".venv",
        ".venv-rag",
    }
)

#: 命中即拒绝读取的扩展名。
BLOCKED_EXTENSIONS: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx"})

_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")

#: (kind, pattern)。顺序只影响同一位置重叠时的优先级。
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", _PRIVATE_KEY_RE),
    # 收尾 } 可选：实战笔记里常见被截断的 flag 前缀（如 FLAG{5775…），
    # 若要求闭合括号会把真实 flag 的前半段留在索引里。
    ("flag", re.compile(r"(?i)\b(?:flag|ctf)\{[^}\r\n]{4,}\}?")),
    # 文档里的占位符（FLAG{...}、FLAG{[^}]*}）不是真实 flag，但也不能留在索引里。
    (
        "flag_placeholder",
        re.compile(
            r"(?i)\b(?:flag|ctf)\{(?:\.{2,}|\[[^\r\n]{0,80}\]|X{2,}|<[^>\r\n]{0,80}>)\}?"
        ),
    ),
    (
        "jwt",
        re.compile(
            r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
        ),
    ),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("url_userinfo", re.compile(r"https?://[^/\s:@]+:[^/\s@]+@")),
)

REDACTED_TEMPLATE = "[REDACTED:{kind}]"


@dataclass(frozen=True)
class SecurityFinding:
    """一次敏感信息命中。``preview`` 只保留足以定位的前缀，不泄露完整秘密。"""

    kind: str
    start: int
    end: int
    preview: str


def _preview(kind: str, value: str) -> str:
    """返回脱敏后的片段预览。"""
    if kind == "private_key":
        return "-----BEGIN … PRIVATE KEY-----"
    if kind == "bearer":
        return "Bearer …"
    if kind == "url_userinfo":
        scheme_end = value.find("://")
        prefix = value[: scheme_end + 3] if scheme_end >= 0 else ""
        return f"{prefix}…@"
    keep = {"jwt": 6, "flag": 5, "aws_access_key": 4}.get(kind, 4)
    if len(value) <= keep:
        return value[:keep] + "…"
    return value[:keep] + "…"


def scan(text: str) -> list[SecurityFinding]:
    """扫描文本，返回按位置排序、互不重叠的敏感信息命中。"""
    if not text:
        return []

    candidates: list[SecurityFinding] = []
    for kind, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            start, end = match.span()
            if start == end:
                continue
            candidates.append(
                SecurityFinding(
                    kind=kind,
                    start=start,
                    end=end,
                    preview=_preview(kind, match.group(0)),
                )
            )

    # 先按起点，再按长度（长的优先），最后按模式优先级稳定排序。
    order = {kind: index for index, (kind, _) in enumerate(_PATTERNS)}
    candidates.sort(key=lambda f: (f.start, -(f.end - f.start), order[f.kind]))

    findings: list[SecurityFinding] = []
    cursor = -1
    for finding in candidates:
        if finding.start < cursor:
            continue
        findings.append(finding)
        cursor = finding.end
    return findings


def redact(text: str) -> tuple[str, list[SecurityFinding]]:
    """把命中的敏感内容替换为 ``[REDACTED:<kind>]``，返回替换后的文本与命中列表。"""
    if not text:
        return text, []

    findings = scan(text)
    if not findings:
        return text, []

    parts: list[str] = []
    cursor = 0
    for finding in findings:
        parts.append(text[cursor : finding.start])
        parts.append(REDACTED_TEMPLATE.format(kind=finding.kind))
        cursor = finding.end
    parts.append(text[cursor:])
    return "".join(parts), findings


def scan_file(path: Path) -> list[SecurityFinding]:
    """读取 UTF-8 文件并扫描；读取失败或非 UTF-8 时返回空列表。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return scan(text)


def is_blocked_path(path: Path) -> bool:
    """路径包含禁止目录段或敏感扩展名时返回 True。"""
    candidate = Path(path)
    if candidate.suffix.lower() in BLOCKED_EXTENSIONS:
        return True
    return any(part.lower() in BLOCKED_DIR_NAMES for part in candidate.parts)


def contains_private_key(text: str) -> bool:
    """文本中出现私钥块标记时返回 True；调用方应整体拒绝该文件。"""
    return bool(text) and _PRIVATE_KEY_RE.search(text) is not None
