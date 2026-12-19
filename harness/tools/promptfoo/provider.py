"""Promptfoo Python provider that runs one prompt through ``python main.py``.

Promptfoo calls ``call_api(prompt, options, context)``. Every call starts a
fresh ``main.py`` subprocess so the evaluated behavior is the same one-shot
headless CLI path documented in the repository README. Overrides are optional:
by default the CLI's local gateway, model, and per-run workspace are used.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TIMEOUT_SECONDS = 300.0
STDERR_TAIL_CHARS = 2_000
USAGE_PATTERN = re.compile(r"input_tokens=(\d+)\s+output_tokens=(\d+)")


def _provider_config(options: Any) -> dict[str, Any]:
    if not isinstance(options, dict):
        return {}
    nested = options.get("config")
    merged = dict(nested) if isinstance(nested, dict) else {}
    for key in ("workdir", "baseUrl", "model", "timeoutSeconds"):
        if key in options and key not in merged:
            merged[key] = options[key]
    return merged


def _timeout_seconds(config: dict[str, Any]) -> float:
    raw = config.get("timeoutSeconds")
    try:
        value = float(raw) if raw is not None else DEFAULT_TIMEOUT_SECONDS
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_SECONDS
    return max(1.0, value)


def build_command(prompt: str, config: dict[str, Any]) -> list[str]:
    """Build the ``main.py`` command line from provider config overrides."""
    command = [sys.executable, str(ROOT / "main.py"), prompt, "--no-browser"]
    workdir = str(config.get("workdir") or os.environ.get("OI_PROMPTFOO_WORKDIR") or "").strip()
    if workdir:
        command += ["--workdir", workdir]
    base_url = str(config.get("baseUrl") or os.environ.get("OI_PROMPTFOO_BASE_URL") or "").strip()
    if base_url:
        command += ["--base-url", base_url]
    model = str(config.get("model") or os.environ.get("OI_PROMPTFOO_MODEL") or "").strip()
    if model:
        command += ["--model", model]
    return command


def parse_usage(stderr: str) -> dict[str, int] | None:
    """Read token totals printed by the CLI ``[done]`` line when present."""
    match = USAGE_PATTERN.search(stderr or "")
    if not match:
        return None
    prompt_tokens, completion_tokens = int(match.group(1)), int(match.group(2))
    return {
        "prompt": prompt_tokens,
        "completion": completion_tokens,
        "total": prompt_tokens + completion_tokens,
    }


def call_api(prompt: str, options: Any = None, context: Any = None) -> dict[str, Any]:
    """Execute one OI CLI run and return the Promptfoo provider result."""
    del context  # The CLIs own workspace and session IDs provide the context.
    config = _provider_config(options)
    command = build_command(prompt, config)
    started = time.monotonic()
    try:
        finished = subprocess.run(
            command, cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=_timeout_seconds(config))
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return {
            "output": output.strip(),
            "error": f"oi-cli timed out after {_timeout_seconds(config):.0f}s",
            "metadata": {"stderr_tail": stderr[-STDERR_TAIL_CHARS:]},
        }

    output = (finished.stdout or "").strip()
    stderr = finished.stderr or ""
    result: dict[str, Any] = {
        "output": output,
        "metadata": {
            "exit_code": finished.returncode,
            "seconds": round(time.monotonic() - started, 2),
            "stderr_tail": stderr[-STDERR_TAIL_CHARS:],
        },
    }
    usage = parse_usage(stderr)
    if usage:
        result["tokenUsage"] = usage
    if finished.returncode != 0:
        detail = stderr.strip().splitlines()[-1] if stderr.strip() else "no stderr"
        result["error"] = f"oi-cli exited {finished.returncode}: {detail}"
    return result
