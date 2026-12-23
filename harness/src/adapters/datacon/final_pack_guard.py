"""DataCon 决赛封装完整性守卫（adapter 层）。

模型在时间紧张时容易跳过 selfcheck、交出缺依赖镜像、占位 PoC 或陈旧 ZIP。
本模块通过内核已有的 RuntimeHooks.before_tool / before_stop 槽位（不改
oi_core）在领域侧强制两条约束：

1. ``final_pack.py pack`` 只有提交目录存在与当前内容指纹匹配的 selfcheck
   通过回执时才放行。
2. 模型试图以 normal completed 结束时，若工作区存在提交目录但缺少最新
   selfcheck 回执或最终 ZIP 与回执不匹配，则阻止结束并回注可执行的修复步骤。

回执与指纹的唯一实现位于 competition/datacon2026-final/final_pack.py，
本模块按路径加载它，避免两份哈希口径漂移。守卫由装配层经 datacon adapter
的钩子工厂取用，控制台本身不嗅探环境变量、也不直接构造守卫；工厂失败
回落 None，普通会话照常启动。
"""
from __future__ import annotations

import functools
import importlib.util
import os
import re
import shlex
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping

from oi_core import ToolHookDecision

FOLDER_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)-(CVE-\d{4}-\d{4,})$")
FEEDBACK_LIMIT = 950
_SHELL_CONTROL_CHARS = ";&|()"
_SHELL_WRAPPERS = {"bash", "sh", "zsh", "dash"}


def _heredoc_delimiters(line: str) -> list[tuple[str, bool]]:
    """提取一行中未处于引号内的 heredoc 结束符，返回（结束符，是否剥制表符）。"""
    try:
        tokens = shlex.split(line, posix=True)
    except ValueError:
        return []
    specs: list[tuple[str, bool]] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if not token.startswith("<<") or token.startswith("<<<"):
            i += 1
            continue
        if token in {"<<", "<<-"}:
            if i + 1 >= len(tokens):
                break
            delimiter = tokens[i + 1]
            strip_tabs = token == "<<-"
            i += 2
        else:
            raw = token[2:]
            strip_tabs = raw.startswith("-")
            delimiter = raw[1:] if strip_tabs else raw
            i += 1
        if delimiter:
            specs.append((delimiter, strip_tabs))
    return specs


def _strip_heredoc_bodies(command: str) -> str:
    """移除 heredoc 正文，避免文档里的 ``final_pack.py pack`` 字样被误判为执行。"""
    lines = command.splitlines(keepends=True)
    kept: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        idx += 1
        kept.append(line)
        for delimiter, strip_tabs in _heredoc_delimiters(line):
            while idx < len(lines):
                candidate = lines[idx].rstrip("\r\n")
                idx += 1
                if strip_tabs:
                    candidate = candidate.lstrip("\t")
                if candidate == delimiter:
                    break
    return "".join(kept)


def _strip_shell_comment(line: str) -> str:
    """截断未加引号且位于词首的 ``#`` 注释，保留 URL 中的 ``#``。"""
    quote: str | None = None
    escaped = False
    for idx, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
            continue
        if char == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _shell_tokens(line: str) -> list[str]:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=_SHELL_CONTROL_CHARS)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return line.split()


def _segment_invokes_pack(tokens: list[str]) -> bool:
    """判断单个简单命令是否真的把 ``pack`` 传给 final_pack.py。"""
    if not tokens:
        return False
    command_name = os.path.basename(tokens[0]).lstrip("`")
    if command_name in _SHELL_WRAPPERS:
        for idx, token in enumerate(tokens[1:], 1):
            if (token.startswith("-") and not token.startswith("--")
                    and "c" in token and idx + 1 < len(tokens)):
                if _has_pack_invocation(tokens[idx + 1]):
                    return True
    for idx, token in enumerate(tokens):
        if os.path.basename(token) != "final_pack.py":
            continue
        if idx + 1 >= len(tokens) or tokens[idx + 1] != "pack":
            continue
        if idx == 0 or any(
                os.path.basename(prev).lstrip("`(").startswith("python")
                for prev in tokens[:idx]):
            return True
    return False


def _has_pack_invocation(command: str) -> bool:
    """只在命令的真实执行位置识别 pack，忽略 heredoc、注释和普通参数文本。"""
    cleaned = _strip_heredoc_bodies(command)
    cleaned = cleaned.replace("\\\r\n", " ").replace("\\\n", " ")
    for raw_line in cleaned.splitlines():
        line = _strip_shell_comment(raw_line)
        segment: list[str] = []
        for token in _shell_tokens(line) + [";"]:
            if token and all(char in _SHELL_CONTROL_CHARS for char in token):
                if _segment_invokes_pack(segment):
                    return True
                segment = []
            else:
                segment.append(token)
    return False


@functools.lru_cache(maxsize=1)
def load_final_pack_module() -> ModuleType | None:
    """按仓库/镜像目录布局加载 final_pack.py；测试可用环境变量覆盖路径。"""
    candidates: list[Path] = []
    override = os.environ.get("OI_FINAL_PACK_SCRIPT")
    if override:
        candidates.append(Path(override))
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "competition" / "datacon2026-final" / "final_pack.py"
        if candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location(
                "_datacon_final_pack_for_guard", candidate
            )
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            # Python 3.14 的 dataclass 解析注解时会查 sys.modules，必须先登记。
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
        except Exception:
            continue
    return None


def _submission_dirs(workspace: Path) -> list[Path]:
    if not workspace.is_dir():
        return []
    found: list[Path] = []
    for child in sorted(workspace.iterdir()):
        if child.is_dir() and not child.is_symlink() and FOLDER_RE.match(child.name):
            found.append(child)
    return found


class FinalPackGuard:
    """adapter 层强制守卫；before_tool 拦截未自检的 pack，before_stop 阻止未交付收尾。"""

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self._final_pack: ModuleType | None = load_final_pack_module()

    # ---- 核心校验 -----------------------------------------------------
    def _submission_problems(
        self, require_dirs: bool = False, require_zip: bool = True
    ) -> list[str]:
        fp = self._final_pack
        ws = str(self.workspace)
        dirs = _submission_dirs(self.workspace)
        if not dirs:
            if not require_dirs:
                return []
            return [
                "工作区没有发现 <战队ID>-<CVE-ID> 提交目录。必须构建 "
                f"{ws}/<战队ID>-<CVE-ID>/（image.tar.gz、README.md、poc/run.sh、"
                "非空 trace/），前台 selfcheck 退出码 0 后再 pack 和 verify"
            ]
        if fp is None:
            # 找不到校验脚本时不能伪称通过，也不能卡死普通会话；给出明确问题。
            return ["找不到 final_pack.py，无法校验 selfcheck 回执"]
        problems: list[str] = []
        for sub in dirs:
            folder = sub.name
            match = FOLDER_RE.match(folder)
            if not match:
                continue
            team, cve = match.group(1), match.group(2)
            payload, issues = fp.check_selfcheck_receipt(sub, team, cve)
            if issues:
                problems.extend(issues)
                continue
            assert payload is not None
            if not require_zip:
                continue
            zip_path = self.workspace / f"{folder}.zip"
            if not zip_path.is_file() or zip_path.stat().st_size == 0:
                problems.append(
                    f"最终 ZIP 缺失或为空：{ws}/{folder}.zip；"
                    f"selfcheck 通过后必须立即运行 final_pack.py pack ... --out-dir {ws}"
                )
                continue
            recorded_path = str(payload.get("zip_path") or "")
            sha_fn = getattr(fp, "sha256_file", getattr(fp, "_sha256_file"))
            if (not recorded_path
                    or Path(recorded_path).resolve() != zip_path.resolve()
                    or payload.get("zip_sha256") != sha_fn(zip_path)):
                problems.append(
                    f"最终 ZIP 与最后一次 selfcheck/pack 不同源：{ws}/{folder}.zip "
                    "缺失、被改动或为手工打包；请重新运行 final_pack.py pack "
                    f"{ws}/{folder} --team-id {team} --cve {cve} --out-dir {ws} "
                    "并 verify"
                )
        return problems

    def _feedback(self, problems: list[str]) -> str:
        head = "封装完整性检查未通过，不能结束本轮：\n- " + "\n- ".join(problems[:3])
        tail = (
            "\n定稿顺序：check -> 前台同步 selfcheck（确认退出码 0）-> pack -> verify；"
            "失败就修依赖/启动/PoC 后重新 selfcheck。"
            "不得跳过 selfcheck，不得手工 zip，不要删除或改写 "
            f"{self.workspace}/.final_pack_receipts/ 下的回执。"
        )
        text = head + tail
        return text if len(text) <= FEEDBACK_LIMIT else text[: FEEDBACK_LIMIT - 1] + "…"

    # ---- 内核钩子 -----------------------------------------------------
    def before_tool(self, context: Any) -> ToolHookDecision:
        tool_name = getattr(context, "tool_name", "")
        if tool_name not in {"bash", "job"}:
            return ToolHookDecision(True)
        arguments: Mapping[str, Any] = getattr(context, "arguments", {}) or {}
        if tool_name == "job" and str(arguments.get("action") or "") != "start":
            return ToolHookDecision(True)
        command = str(arguments.get("command") or "")
        if not _has_pack_invocation(command):
            return ToolHookDecision(True)
        problems = self._submission_problems(require_dirs=True, require_zip=False)
        if problems:
            return ToolHookDecision(False, reason=self._feedback(problems))
        return ToolHookDecision(True)

    def before_stop(self, context: Any) -> ToolHookDecision | None:
        if getattr(context, "status", "") != "completed":
            return None
        problems = self._submission_problems(require_dirs=True)
        if not problems:
            return None
        # 没有有效交付时不允许以 completed 结束，重复拦截也不放行；预算由
        # 运行截止时间收口，避免把"多次尝试失败"伪装成正常完成。
        feedback = self._feedback(problems)
        return ToolHookDecision(False, reason=feedback, stop_reason=feedback)


def build_final_pack_hooks(workspace: Path) -> dict[str, Callable[..., Any]] | None:
    """装配层注入口：构造决赛封装守卫并返回其内核钩子。

    返回 ``before_tool`` / ``before_stop`` 两个可注册钩子；守卫构造或校验
    脚本加载失败时返回 None（沿用原 fail-soft 语义），会话照常启动，不抛错。
    """
    try:
        guard = FinalPackGuard(workspace)
    except Exception:
        return None
    return {"before_tool": guard.before_tool, "before_stop": guard.before_stop}
