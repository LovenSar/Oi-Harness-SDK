#!/usr/bin/env python3
"""Inject the generated offline-package section into each category README.

The section is delimited by OFFLINE-TOOLKIT markers, so rerunning this
script updates the block in place instead of appending duplicates.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BEGIN = "<!-- OFFLINE-TOOLKIT:BEGIN -->"
END = "<!-- OFFLINE-TOOLKIT:END -->"


def human(size: int) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.1f} GB"
    if size >= 1024**2:
        return f"{size / 1024**2:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def artifact_table(entries: list[dict], manifest: dict[str, dict]) -> str:
    rows = [
        "| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for entry in entries:
        record = manifest.get(entry["file"], {})
        size = human(record.get("size", 0)) if record else "未下载"
        name = entry["name"]
        version = entry["version"]
        file_name = Path(entry["file"]).name
        rows.append(
            f"| {name} | `{version}` | `{file_name}` | {size} | {entry['install']} | {entry['note']} |"
        )
    return "\n".join(rows)


def requirements_block(category: str) -> str:
    path = ROOT / "requirements" / f"{category}.txt"
    if not path.exists():
        return ""
    lines = [
        line.rstrip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    body = "\n".join(lines)
    return f"""## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/{category}.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/{category}.txt
```

```text
{body}
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。
"""


def build_block(category: str, entries: list[dict], manifest: dict[str, dict]) -> str:
    packages = [e for e in entries if e["file"].startswith("packages/")]
    wordlists = [e for e in entries if e["file"].startswith("wordlists/")]
    parts = [BEGIN, "## 离线包（已随目录提供）", ""]
    if packages:
        parts.append(
            "目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，"
            "校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。"
        )
        parts.append("")
        parts.append(artifact_table(packages, manifest))
        parts.append("")
    else:
        parts.append(
            "本方向没有需要单独打包的上游二进制；工具通过 apt 和 "
            f"`requirements/{category}.txt` 在镜像构建阶段安装。"
        )
        parts.append("")
    if wordlists:
        parts.append("字典文件位于 `wordlists/`，镜像内安装到 `/opt/wordlists/`：")
        parts.append("")
        parts.append(artifact_table(wordlists, manifest))
        parts.append("")
    req = requirements_block(category)
    if req:
        parts.append(req.rstrip())
        parts.append("")
    notes = ROOT / "_build" / "notes" / f"{category}.md"
    if notes.exists():
        parts.append(notes.read_text(encoding="utf-8").strip())
        parts.append("")
    parts.append("## 安装到镜像")
    parts.append("")
    parts.append(
        "在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、"
        "安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。"
        "也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。"
    )
    parts.append(END)
    return "\n".join(parts)


def main() -> None:
    toolkit = json.loads((ROOT / "toolkit.json").read_text(encoding="utf-8"))["entries"]
    manifest_data = json.loads((ROOT / "MANIFEST.json").read_text(encoding="utf-8"))["entries"]
    categories = sorted(
        path.name
        for path in ROOT.iterdir()
        if path.is_dir() and path.name[:2].isdigit() and (path / "README.md").exists()
    )
    for category in categories:
        readme = ROOT / category / "README.md"
        if not readme.exists():
            print("skip (no README)", category)
            continue
        entries = [e for e in toolkit if e["category"] == category]
        block = build_block(category, entries, manifest_data)
        text = readme.read_text(encoding="utf-8")
        if BEGIN in text and END in text:
            head, rest = text.split(BEGIN, 1)
            _, tail = rest.split(END, 1)
            text = head.rstrip() + "\n\n" + block + tail
        else:
            text = text.rstrip() + "\n\n" + block + "\n"
        readme.write_text(text, encoding="utf-8")
        print("updated", readme, f"({len(entries)} artifacts)")


if __name__ == "__main__":
    main()
