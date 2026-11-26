"""shell 与文件工具共用的工作目录解析小工具。

这两个模块各自持有命令守卫、解码与读写逻辑；只有“工作目录回退到哪里”
是共同规则，单独放这里避免循环导入。本模块不 import ``champion_agent``。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def resolve_work_dir(work_dir: Any, default_dir: Any) -> Path:
    """返回一个工具可以运行/读写的目录。

    显式传入的 ``work_dir`` 优先；缺省时用运行上下文给出的 ``default_dir``。
    默认目录不可创建（macOS 系统卷、无 root 的 Linux 主机）时回退当前目录，
    而不是让每条命令都以“not started”失败。
    """
    if work_dir is not None:
        return Path(work_dir)
    if default_dir is None:
        return Path.cwd()
    root = Path(default_dir)
    if root.is_dir():
        return root
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        return Path.cwd()
    return root


def write_tool_artifact(work_root: Path, name: str, text: str) -> Path:
    """Write a full tool batch log; the model only sees a bounded preview."""
    artifacts = Path(work_root) / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / name
    path.write_text(text, encoding="utf-8")
    return path


def state_work_dir(work_dir: Any, default_dir: Any) -> Path:
    """返回保存状态文件的工作区目录。

    状态属于配置好的工作区；默认目录不可用时保持原样，由各写入点自己的
    错误处理跳过落盘，避免落到无关目录。
    """
    if work_dir is not None:
        return Path(work_dir)
    root = Path(default_dir) if default_dir is not None else Path.cwd()
    if not root.is_dir():
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return root
