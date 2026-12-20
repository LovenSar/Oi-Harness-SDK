"""DataCon 决赛封装完整性守卫（adapter 层）。

模型在时间紧张时容易跳过 selfcheck、交出缺依赖镜像、占位 PoC 或陈旧 ZIP。
本模块通过内核已有的 RuntimeHooks.before_tool / before_stop 槽位（不改
oi_core）在领域侧强制两条约束：

1. ``final_pack.py pack`` 只有提交目录存在与当前内容指纹匹配的 selfcheck
   通过回执时才放行。
2. 模型试图以 normal completed 结束时，若工作区存在提交目录但缺少最新
   selfcheck 回执或最终 ZIP 与回执不匹配，则阻止结束并回注可执行的修复步骤。

回执与指纹的唯一实现位于 competition/datacon2026-final/final_pack.py，
本模块按路径加载它，避免两份哈希口径漂移。守卫仅在环境变量
``OI_FINAL_SUBMIT_GUARD=1`` 时由 ChatSession 启用，默认不影响普通会话。
"""
from __future__ import annotations

import functools
import hashlib
import importlib.util
import os
import re
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping

from oi_core import ToolHookDecision

FOLDER_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)-(CVE-\d{4}-\d{4,})$")
PACK_COMMAND_RE = re.compile(r"final_pack\.py\s+pack\b")
MAX_SAME_BLOCK = 3
MAX_TOTAL_BLOCKS = 9
FEEDBACK_LIMIT = 950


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
        self._lock = threading.Lock()
        self._block_counts: dict[str, int] = {}
        self._total_blocks = 0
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
        if getattr(context, "tool_name", "") != "bash":
            return ToolHookDecision(True)
        arguments: Mapping[str, Any] = getattr(context, "arguments", {}) or {}
        command = str(arguments.get("command") or "")
        if not PACK_COMMAND_RE.search(command):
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
        key = hashlib.sha256("\n".join(problems).encode("utf-8")).hexdigest()
        with self._lock:
            same = self._block_counts.get(key, 0)
            if same >= MAX_SAME_BLOCK or self._total_blocks >= MAX_TOTAL_BLOCKS:
                return None
            self._block_counts[key] = same + 1
            self._total_blocks += 1
        feedback = self._feedback(problems)
        return ToolHookDecision(False, reason=feedback, stop_reason=feedback)
