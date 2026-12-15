"""CTF platform probes: classify one benchmark API command and its response.

The kernel owns the probe payload contract (``safe_metrics``,
``message_shape``).  Everything that only makes sense for a capture-the-flag
platform lives here: the challenge id shape, the workspace helper script that
wraps the platform API, and the flag fields the response may carry.

The probe is descriptive.  It never treats a command as successful unless the
response itself carries a non-error code or an explicit correct flag.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from .verifier import iter_flag_candidates

BENCHMARK_PATH_RE = re.compile(
    r"/openapi/v1/challenges(?:/([A-Za-z0-9_-]{1,64}))?(?:/(start|submit|close))?"
    r"(?:[/?\s\"']|$)")
BENCHMARK_CLI_RE = re.compile(
    r"\b(?:ba|z)?sh\s+[^\s;|&]*\btb\.sh\s+"
    r"(ls|start|sub|submit|close|hint)\b(?:\s+([A-Za-z0-9_-]{1,64}))?", re.I)
BENCHMARK_CLI_ACTIONS = {
    "ls": "list", "start": "start", "sub": "submit",
    "submit": "submit", "close": "close", "hint": "hint",
}
CHALLENGE_ID_RE = re.compile(r"\b([a-zA-Z]\d?-\d{2})\b")
JSON_START_RE = re.compile(r"[\[{]")
_SCORE_KEYS = ("score", "points", "value", "awarded", "cumulative_score")


def benchmark_command_action(command: str) -> dict[str, str] | None:
    """Classify a platform call hidden behind the workspace helper script."""
    match = BENCHMARK_CLI_RE.search(str(command or ""))
    if match is None:
        return None
    return {"action": BENCHMARK_CLI_ACTIONS[match.group(1).lower()],
            "challenge": match.group(2) or ""}


def _json_object(text: str) -> dict[str, Any] | None:
    """Return the first JSON object in a tool result, if one exists."""
    value = str(text or "").strip()
    if not value:
        return None
    for match in JSON_START_RE.finditer(value):
        try:
            parsed, _end = json.JSONDecoder().raw_decode(value[match.start():])
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            first = next((item for item in parsed if isinstance(item, dict)), None)
            if first is not None:
                return first
    return None


def _score_of(data: Mapping[str, Any]) -> int | float | None:
    for key in _SCORE_KEYS:
        value = data.get(key)
        if type(value) in (int, float) and value >= 0:
            return value
    nested = data.get("data")
    if isinstance(nested, Mapping):
        for key in _SCORE_KEYS:
            value = nested.get(key)
            if type(value) in (int, float) and value >= 0:
                return value
    return None


def ctf_action_probe(command: str, output: str) -> dict[str, Any] | None:
    """Classify one benchmark API command and its response."""
    text = str(command or "")
    cli = benchmark_command_action(text)
    if cli is not None:
        action, challenge = cli["action"], cli["challenge"]
    else:
        match = next((item for item in BENCHMARK_PATH_RE.finditer(text)
                      if item.group(2)), None)
        if match is None:
            match = BENCHMARK_PATH_RE.search(text)
        if match is None:
            return None
        challenge, action = match.group(1) or "", match.group(2) or "list"
        if challenge.lower() in {"start", "submit", "close"}:
            action, challenge = challenge.lower(), ""
    if not challenge:
        id_match = CHALLENGE_ID_RE.search(text)
        challenge = id_match.group(1).lower() if id_match else ""
    body = _json_object(output) or {}
    code = body.get("code")
    correct = body.get("correct")
    message = body.get("message") or body.get("detail") or body.get("error") or ""
    rendered = json.dumps(body, ensure_ascii=False) if body else str(output or "")
    flags = list(iter_flag_candidates(str(output or "")))
    submitted = list(iter_flag_candidates(text))
    if isinstance(correct, bool):
        ok = correct
    elif code is not None:
        ok = code in (0, "0", "ok", "success", 200)
    else:
        ok = None
    return {
        "action": action,
        "challenge": challenge,
        "ok": ok,
        "response_code": code if isinstance(code, (str, int)) else None,
        "message": str(message)[:300],
        "duplicate": bool(re.search(r"\bduplicate\b", rendered, re.I)),
        "invalid_state": bool(re.search(r"\binvalid_state\b", rendered, re.I)),
        "flag_candidates": flags[:8],
        "submitted_flag": submitted[0] if submitted else "",
        "score": _score_of(body),
        "response_chars": len(str(output or "")),
    }


__all__ = [
    "BENCHMARK_CLI_ACTIONS",
    "BENCHMARK_CLI_RE",
    "BENCHMARK_PATH_RE",
    "CHALLENGE_ID_RE",
    "JSON_START_RE",
    "benchmark_command_action",
    "ctf_action_probe",
]
