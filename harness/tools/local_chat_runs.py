#!/usr/bin/env python3
"""Read-only dashboard for live CTF run directories."""
from __future__ import annotations

import html
import json
import os
import time
from pathlib import Path

TAIL_LINES = 40
ACTIVE_WINDOW_SECONDS = 120


def runs_root() -> Path:
    configured = os.environ.get("LOCAL_CHAT_RUNS_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path.cwd() / "_temp" / "live").resolve()


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _tail(path: Path, lines: int = TAIL_LINES) -> str:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 64_000))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _run_snapshot(work: Path, now: float) -> dict:
    task = _read_json(work / "task.json")
    result = _read_json(work / "result.json")
    state = _read_json(work / "runtime_state.json")
    log = work / "run.log"
    try:
        updated = log.stat().st_mtime
    except OSError:
        updated = work.stat().st_mtime
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    if result:
        status = "done"
    elif state.get("stop_reason"):
        status = "stopped"
    elif now - updated <= ACTIVE_WINDOW_SECONDS:
        status = "running"
    else:
        status = "idle"
    return {
        "id": work.name,
        "challenge_id": challenge.get("id") or task.get("challenge_id") or work.name,
        "name": challenge.get("name") or task.get("name") or work.name,
        "difficulty": challenge.get("difficulty") or "",
        "category": challenge.get("category") or "",
        "run_mode": task.get("run_mode") or "",
        "status": status,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(updated)),
        "age_seconds": max(0, int(now - updated)),
        "stop_reason": result.get("stop_reason") or state.get("stop_reason") or "",
        "fully_solved": result.get("fully_solved"),
        "solved": result.get("solved") or [],
        "answers": result.get("answers") or {},
        "turns": result.get("turns"),
        "model_calls": result.get("model_calls"),
        "elapsed_seconds": result.get("elapsed_seconds"),
        "state_turn": state.get("turn"),
        "state_model_calls": state.get("model_calls"),
        "replans": state.get("replan_count"),
        "log_tail": _tail(log),
    }


def snapshot(root: Path | None = None) -> dict:
    base = (root or runs_root()).resolve()
    now = time.time()
    runs = []
    if base.is_dir():
        for work in sorted(base.iterdir()):
            if not work.is_dir() or work.name in {"old"}:
                continue
            if not (work / "task.json").is_file() and not (work / "run.log").is_file():
                continue
            runs.append(_run_snapshot(work, now))
    runs.sort(key=lambda item: item["updated_at"], reverse=True)
    return {"root": str(base), "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "runs": runs}


STATUS_COLORS = {
    "running": "#1f6feb",
    "done": "#1a7f37",
    "stopped": "#9a6700",
    "idle": "#57606a",
}


def _card(run: dict) -> str:
    color = STATUS_COLORS.get(run["status"], "#57606a")
    outcome = ""
    if run["status"] == "done":
        outcome = "solved" if run.get("fully_solved") else f"stopped: {run['stop_reason']}"
    elif run["status"] == "stopped":
        outcome = f"stopped: {run['stop_reason']}"
    else:
        outcome = f"turn {run.get('state_turn')} / model calls {run.get('state_model_calls')}"
    answers = "".join(
        f"<div class='answer'><b>{html.escape(str(key))}</b> "
        f"<code>{html.escape(str(value))}</code></div>"
        for key, value in run["answers"].items())
    return (
        "<section class='run'>"
        f"<header><span class='dot' style='background:{color}'></span>"
        f"<b>{html.escape(run['challenge_id'])}</b> "
        f"<span class='name'>{html.escape(run['name'])}</span>"
        f"<span class='meta'>{html.escape(run['status'])} · {html.escape(outcome)} · "
        f"{html.escape(run['updated_at'])}</span></header>"
        f"<div class='summary'>{html.escape(run['category'])} {html.escape(run['difficulty'])} "
        f"· turns {run.get('turns') if run.get('turns') is not None else '-'} "
        f"· elapsed {run.get('elapsed_seconds') if run.get('elapsed_seconds') is not None else '-'}s</div>"
        f"{answers}"
        f"<pre>{html.escape(run['log_tail'])}</pre>"
        "</section>")


def render_html(root: Path | None = None) -> str:
    data = snapshot(root)
    cards = "".join(_card(run) for run in data["runs"]) or "<p class='empty'>no runs yet</p>"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="5">
<title>CTF Runs</title>
<style>
body {{ font: 13px/1.45 ui-monospace, SFMono-Regular, Menlo, monospace;
       margin: 0; padding: 16px; background: #0d1117; color: #c9d1d9; }}
h1 {{ font-size: 16px; margin: 0 0 4px; }}
.root {{ color: #8b949e; margin-bottom: 14px; }}
.run {{ border: 1px solid #30363d; border-radius: 6px; padding: 10px 12px; margin-bottom: 12px;
        background: #161b22; }}
header {{ display: flex; gap: 8px; align-items: baseline; flex-wrap: wrap; }}
.dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; }}
.name {{ color: #8b949e; }}
.meta {{ margin-left: auto; color: #8b949e; }}
.summary {{ color: #8b949e; margin: 4px 0; }}
.answer {{ margin: 2px 0; }}
code {{ color: #7ee787; }}
pre {{ background: #0d1117; border: 1px solid #21262d; border-radius: 4px; padding: 8px;
       overflow-x: auto; max-height: 320px; white-space: pre-wrap; }}
.empty {{ color: #8b949e; }}
</style></head><body>
<h1>CTF Runs</h1>
<div class="root">{html.escape(data['root'])} · refreshed {html.escape(data['generated_at'])}</div>
{cards}
</body></html>"""
