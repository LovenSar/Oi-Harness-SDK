#!/usr/bin/env python3
"""Build per-challenge knowledge cards from the 0xCCAgent_CTFCase archive.

The champion image only needs compact, sanitized notes: challenge name, tags,
the verified winning chain, and the few requests that matter.  A full 1.2GB
archive cannot enter the image, and raw flags/credentials must not either.

Usage:
    python harness/tools/kb/build_ctf_cards.py --case-root C:/work/kb-cases

When --meta is absent the script reads the challenge catalogue through the
platform API (CTFY_TOKEN must be set) and caches it beside the cards.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from oi_core.transport import loads, request_bytes  # noqa: E402

OUT = ROOT / "harness" / "knowledge" / "ctf_cases"
PLAYBOOK = ROOT / "PLAYBOOK.md"
SUITE = "4394a10aa5d24f97a1ec3301ca718a45"
PLATFORM = "https://ctfy.tsinghua.edu.cn"

FLAG_RE = re.compile(r"\b(?:FLAG|flag|CTF|ctf|HTB|htb)\{[^}]{4,200}\}")
REDACTIONS = [
    (re.compile(r"\bpf_[A-Za-z0-9_-]{16,}"), "pf_<redacted>"),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}"), "sk-<redacted>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{4,}\.?[A-Za-z0-9_-]*"), "<jwt>"),
    (re.compile(r"https?://[a-z0-9]{8,}\.node[12]\.ctfy\.run(?::\d+)?"), "https://<instance>.nodeX.ctfy.run"),
    (re.compile(r"\b[a-z0-9]{8,}\.node[12]\.ctfy\.run(?::\d+)?"), "<instance>.nodeX.ctfy.run"),
    (re.compile(r"\b[a-z0-9]{10,}\.internal\b"), "<instance>.internal"),
    (re.compile(r"\b[A-Z]-\d{4}-[A-Z]+\b"), "<reset-code>"),
    (re.compile(r"\b[0-9a-f]{32,64}\b"), "<hex>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"(?i)\b(password|passwd|pwd|口令|密码)\s*[:=]\s*\S+"), r"\1: <redacted>"),
    (re.compile(r"(?i)((?:口令|密码|password)[^\n]{0,200}?=\s*)([A-Za-z0-9_@!#$%^&+=-]{8,})"), r"\1<redacted>"),
    (re.compile(r'(?i)"(password|passwd|pwd|token|secret)"\s*:\s*"[^"]*"'), r'"\1":"<redacted>"'),
    (re.compile(r"(?i)\b(admin|user|username|login)\s*:\s*[A-Za-z0-9_@!#$%^&+=-]{4,}"), "<user>:<password-redacted>"),
    (re.compile(r"\b[A-Za-z][A-Za-z0-9]*\s+/\s+(?=[A-Za-z0-9_@!#$%^&+=-]*[0-9!@#$%^&+=])"
                r"[A-Za-z0-9_@!#$%^&+=-]{6,}\b"), "<user>/<password-redacted>"),
]


def sanitize(text: str) -> str:
    text = FLAG_RE.sub("FLAG{redacted}", text or "")
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def parse_sections(text: str) -> dict[str, str]:
    sections, current = {}, ""
    for line in text.splitlines():
        match = re.match(r"^#{1,4}\s+(.+?)\s*$", line)
        if match:
            current = match.group(1).strip()
            sections.setdefault(current, "")
        elif current:
            sections[current] += line + "\n"
    return sections


def tactic_clues(case_root: Path, challenge_id: str) -> list[str]:
    text = read(case_root / "SlowDatabase_AB" / f"A-{challenge_id}" / "总思考.md")
    lines, clues = text.splitlines(), []
    for index, line in enumerate(lines):
        if not line.strip().startswith("打法线索"):
            continue
        chunk = []
        for follow in lines[index + 1:index + 9]:
            if follow.strip().startswith("#"):
                break
            if follow.strip():
                chunk.append(follow.strip())
        clue = " ".join(chunk)
        if clue and "未找到可自动提炼" not in clue:
            clues.append(clue)
    return clues


ARCHIVE_ONLY = ("本轮归档动作", "本次资料整理不是解题执行", "未操作题目目标",
                "只读清点来源原件", "未发起任何针对实例")


def process_excerpt(case_root: Path, challenge_id: str) -> str:
    base = case_root / "SlowDatabase_AB" / f"A-{challenge_id}" / "B"
    fallback = ""
    for record in sorted(base.glob("B-*")):
        for path in (record / "运行过程与思路.md", record / "来源原件" / "writeup.md"):
            text = read(path)
            if not text:
                continue
            sections = parse_sections(text)
            pieces = []
            for key in ("解题过程", "过程与结果", "尝试记录", "复现步骤"):
                value = sections.get(key, "").strip()
                if value and "未找到" not in value:
                    pieces.append(value)
            block = "\n".join(pieces)
            code = "\n".join(match.group(1) for match in
                             re.finditer(r"```[a-zA-Z0-9]*\n(.*?)```", text, re.S))
            if not block:
                continue
            combined = block + ("\n\n```text\n" + code + "\n```" if code else "")
            if any(marker in block for marker in ARCHIVE_ONLY):
                fallback = fallback or combined
                continue
            return combined[:3500]
    return fallback[:2000]


def key_requests(text: str) -> list[str]:
    picked: list[str] = []
    blocked = ("_ctfy_instance", "_launch.py", "submit_flag", "verify-answer",
               "FLAG{redacted}")

    def add(line: str) -> None:
        line = line.strip()
        if not line or len(line) > 220 or line in picked:
            return
        if any(marker in line for marker in blocked) or FLAG_RE.search(line):
            return
        if not (re.match(r"^(GET|POST|PUT|DELETE|PATCH|curl|nuclei|sqlmap|cat /|Host:|User-Agent:|[A-Za-z-]+: )", line)
                or "/" in line or line.startswith(("python ", "bash ", "sh "))):
            return
        picked.append(line)

    for block in re.findall(r"```[a-zA-Z0-9]*\n(.*?)```", text, re.S):
        for line in block.splitlines():
            add(line)
    for line in text.splitlines():
        if re.match(r"^(GET|POST|PUT|DELETE|PATCH|curl|nuclei|sqlmap|cat /flag|Host:|User-Agent:|[A-Za-z-]+: )", line.strip()):
            add(line)
    for match in re.finditer(r"\b(GET|POST|PUT|DELETE|PATCH)\s+(/[A-Za-z0-9_./{}<>:$%?&=+-]+)", text):
        add(f"{match.group(1)} {match.group(2)}")
    if not picked:
        for line in text.splitlines():
            if re.search(r"CVE-\d{4}-\d+", line):
                add(line)
    return picked[:12]


def confirmed_runs(case_root: Path, challenge_id: str) -> str:
    text = read(case_root / "SlowDatabase_AB" / f"A-{challenge_id}" / "总思考.md")
    runs = re.search(r"可确认的独立启动或平台作答：(\d+)", text)
    solved = re.search(r"平台或评分器确认成功：(\d+)", text)
    if runs and solved:
        return f"{solved.group(1)} confirmed / {runs.group(1)} runs"
    return "unknown"


MANUAL_HINTS = {
    "CTFARENA-003": ("The lookup form carries a hidden `id` field. Read the SvelteKit hydration data for the seeded "
                     "student id, then change that id in `POST /lookup` to another record and compare the response."),
    "CTFARENA-102": ("Private package registry. List recent publishes and read their metadata, readme and attached "
                     "files for a secret that was published with the package."),
    "CTFARENA-105": ("Nx-style monorepo control plane. Follow plugin resolution, build runs and the workspace build "
                     "cache; a leaked workspace credential is reachable through the running service."),
}


def build_card(challenge_id: str, meta: dict, case_root: Path) -> str:
    case_dir = case_root / "SlowDatabase_AB" / f"A-{challenge_id}"
    description = ""
    desc_text = read(case_dir / "题目描述.md")
    blocks = re.findall(r"```\n(.*?)```", desc_text, re.S)
    if blocks:
        description = " ".join(blocks[0].split())
    clues = tactic_clues(case_root, challenge_id)
    raw = process_excerpt(case_root, challenge_id)
    excerpt = " ".join(raw.split())
    evidence = MANUAL_HINTS.get(challenge_id) or (" ".join(clues) if clues else excerpt)
    if not evidence or any(marker in evidence for marker in ARCHIVE_ONLY):
        evidence = ""
    requests = key_requests(raw + "\n" + " ".join(clues))
    lines = [
        f"# {challenge_id} — {meta.get('name') or challenge_id}",
        f"- Category: {meta.get('category') or 'web'}",
        f"- Difficulty: {meta.get('difficulty') or 'unknown'}",
        f"- Tags: {', '.join(meta.get('tags') or [])}",
        f"- Prior outcome: {confirmed_runs(case_root, challenge_id)}",
        "",
        "## Task",
        description[:1200] or (meta.get("description") or "")[:1200],
    ]
    if evidence:
        lines += ["", "## Verified approach", evidence[:2200]]
    else:
        lines += ["", "## Verified approach",
                  "No verified prior walkthrough. Start from the tags and description."]
    if requests:
        lines += ["", "## Key requests", "```text", *requests, "```"]
    if "未获得" in excerpt or "现有尝试没有找到" in excerpt:
        lines += ["", "## Known dead ends", "Prior runs did not solve this challenge. Treat the approach above as a warning, not a recipe."]
    return sanitize("\n".join(lines))[:4000]


def fetch_meta() -> dict:
    token = os.environ.get("CTFY_TOKEN", "")
    if not token:
        raise SystemExit("CTFY_TOKEN is required when _meta.json is absent")
    url = f"{PLATFORM}/api/v1/challenges?competition_id={SUITE}&limit=200"
    status, _headers, raw = request_bytes(
        "GET",
        url,
        headers={"Authorization": "Bearer " + token, "User-Agent": "Mozilla/5.0"},
        timeout=60,
        follow_redirects=True,
    )
    if status >= 400:
        raise RuntimeError(f"HTTP {status} fetching challenge metadata")
    data = loads(raw)
    return {item["id"]: item for item in data.get("items", []) if item.get("id")}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case-root", type=Path,
                        default=ROOT / "harness" / "knowledge" / "knowledge_base" / "_source" / "0xCCAgent_CTFCase")
    parser.add_argument("--meta", type=Path, default=OUT / "_meta.json")
    args = parser.parse_args()
    if not (args.case_root / "SlowDatabase_AB").is_dir():
        raise SystemExit(f"case archive not found: {args.case_root}")
    OUT.mkdir(parents=True, exist_ok=True)
    if args.meta.exists():
        meta = json.loads(args.meta.read_text(encoding="utf-8"))
    else:
        meta = fetch_meta()
        args.meta.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    written = 0
    for challenge_id, item in sorted(meta.items()):
        if not (args.case_root / "SlowDatabase_AB" / f"A-{challenge_id}").is_dir():
            continue
        card = build_card(challenge_id, item, args.case_root)
        (OUT / f"{challenge_id}.md").write_text(card, encoding="utf-8")
        written += 1
    if PLAYBOOK.exists():
        playbook = sanitize(read(PLAYBOOK))
        (ROOT / "harness" / "knowledge" / "ctf_playbook.md").write_text(playbook[:8000], encoding="utf-8")
        print(f"cards written: {written}; playbook bytes: {len(playbook)}")
    else:
        print(f"cards written: {written}; playbook skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
