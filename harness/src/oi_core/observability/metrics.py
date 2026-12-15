"""Read-only aggregates over the runtime event ledger.

Queries are SELECT-only. Percentiles use the nearest-rank method:
``index = ceil(percent / 100 * n) - 1`` on values sorted ascending.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any, Callable, Mapping


def _connect(db_path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(Path(db_path)))
    connection.row_factory = sqlite3.Row
    return connection


def _rows(db_path: str | Path | sqlite3.Connection) -> Iterator[sqlite3.Row]:
    database = (nullcontext(db_path) if isinstance(db_path, sqlite3.Connection)
                else closing(_connect(db_path)))
    with database as connection, closing(connection.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        yield from cursor.execute("SELECT kind, payload_json, turn_id, created_at FROM events")


def _payload(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def percentile(values: list[float], percent: float) -> float | None:
    """Nearest-rank percentile. ``percent`` is 50, 95, or 99."""
    if not values:
        return None
    ordered = sorted(float(item) for item in values)
    rank = math.ceil((float(percent) / 100.0) * len(ordered))
    index = min(len(ordered), max(1, rank)) - 1
    return ordered[index]


def tool_latency(db_path: str | Path | sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """P50/P95/P99 and sample count of ``duration_seconds`` by tool name."""
    grouped: dict[str, list[float]] = {}
    for row in _rows(db_path):
        if str(row["kind"] or "") != "tool_completed":
            continue
        payload = _payload(row["payload_json"])
        duration = payload.get("duration_seconds")
        if not isinstance(duration, (int, float)):
            continue
        name = str(payload.get("name") or "")
        grouped.setdefault(name, []).append(float(duration))
    return {
        name: {
            "p50": percentile(samples, 50),
            "p95": percentile(samples, 95),
            "p99": percentile(samples, 99),
            "count": len(samples),
        }
        for name, samples in sorted(grouped.items())
    }


def _is_failure(payload: Mapping[str, Any]) -> bool:
    status = str(payload.get("status") or "").lower()
    if status in {"failed", "error", "unknown"}:
        return True
    return bool(payload.get("error"))


def error_rates(db_path: str | Path | sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Failure ratios by event kind, using the kind total for every category."""
    totals: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    categories: Counter[tuple[str, str]] = Counter()
    for row in _rows(db_path):
        kind = str(row["kind"] or "")
        payload = _payload(row["payload_json"])
        totals[kind] += 1
        if _is_failure(payload):
            failures[kind] += 1
            category = str(payload.get("error_category") or payload.get("status") or "error")
            categories[kind, category] += 1

    def summarize(kind: str, failed: int) -> dict[str, Any]:
        return {"failed": failed, "total": totals[kind], "rate": failed / totals[kind]}

    result = {kind: summarize(kind, failures[kind]) for kind in totals}
    result.update({f"{kind}:{category}": summarize(kind, failed)
                   for (kind, category), failed in categories.items()})
    return dict(sorted(result.items()))


def cost_trend(db_path: str | Path) -> list[dict[str, Any]]:
    """Per-turn input, output, cache tokens and model-call counts."""
    turns: dict[str, dict[str, Any]] = {}
    for row in _rows(db_path):
        if str(row["kind"] or "") != "model_completed":
            continue
        payload = _payload(row["payload_json"])
        turn = str(row["turn_id"] or "")
        bucket = turns.setdefault(turn, {
            "turn_id": turn, "calls": 0, "input_tokens": 0,
            "output_tokens": 0, "cache_tokens": 0,
        })
        bucket["calls"] += 1
        for source, target in (
                ("input_tokens", "input_tokens"),
                ("output_tokens", "output_tokens"),
                ("cache_read_tokens", "cache_tokens")):
            value = payload.get(source)
            if isinstance(value, (int, float)):
                bucket[target] += value
    return [turns[key] for key in sorted(turns)]


def behavior_ratios(db_path: str | Path, *,
                    read_only: set[str] | None = None) -> list[dict[str, Any]]:
    """Tool calls per turn and the read/write split."""
    readers = set(read_only or ())
    turns: dict[str, dict[str, Any]] = {}
    for row in _rows(db_path):
        if str(row["kind"] or "") != "tool_completed":
            continue
        payload = _payload(row["payload_json"])
        turn = str(row["turn_id"] or "")
        bucket = turns.setdefault(turn, {
            "turn_id": turn, "tool_calls": 0, "read_calls": 0, "write_calls": 0,
        })
        bucket["tool_calls"] += 1
        name = str(payload.get("name") or "")
        if name in readers or payload.get("read_only") is True:
            bucket["read_calls"] += 1
        else:
            bucket["write_calls"] += 1
    rendered = []
    for key in sorted(turns):
        bucket = turns[key]
        total = bucket["tool_calls"] or 1
        bucket["read_ratio"] = bucket["read_calls"] / total
        bucket["write_ratio"] = bucket["write_calls"] / total
        rendered.append(bucket)
    return rendered


def detect_anomalies(samples: list[Mapping[str, Any]],
                     baseline: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Compare one round with a threshold baseline. This does not emit events."""
    findings: list[dict[str, Any]] = []
    checks = (
        ("tool_calls", "max_tool_calls"),
        ("tokens", "max_tokens"),
        ("error_rate", "max_error_rate"),
    )
    for sample in samples:
        for metric, limit_key in checks:
            limit = baseline.get(limit_key)
            value = sample.get(metric)
            if limit is None or not isinstance(value, (int, float)):
                continue
            if float(value) > float(limit):
                findings.append({
                    "metric": metric,
                    "value": value,
                    "baseline": limit,
                    "level": "warn",
                })
    return findings


def alerts_enabled(environ: Mapping[str, str] | None = None,
                   env_key: str = "OI_ANOMALY_ALERTS") -> bool:
    """Anomaly events stay off unless ``OI_ANOMALY_ALERTS`` is set."""
    env = os.environ if environ is None else environ
    return str(env.get(env_key) or "").strip().lower() in {"1", "true", "yes"}


def emit_anomalies(findings: list[Mapping[str, Any]],
                   emit: Callable[[Mapping[str, Any]], None] | None = None,
                   *, enabled: bool = False) -> list[dict[str, Any]]:
    """Send ``anomaly`` events through an injected callback. Default is off."""
    if not enabled or emit is None:
        return []
    sent: list[dict[str, Any]] = []
    for finding in findings:
        event = {
            "kind": "anomaly",
            "metric": finding.get("metric"),
            "value": finding.get("value"),
            "baseline": finding.get("baseline"),
            "level": finding.get("level", "warn"),
        }
        emit(event)
        sent.append(event)
    return sent
