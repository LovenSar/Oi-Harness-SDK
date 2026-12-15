"""Durable and session-scoped schedule definitions.

Durable jobs are stored with ``atomic_json``. Session jobs stay in memory.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..storage.atomic import atomic_json


@dataclass(frozen=True)
class CronJob:
    job_id: str
    kind: str
    schedule: str = ""
    interval_seconds: float | None = None
    delay_seconds: float | None = None
    durable: bool = False
    payload: dict | None = None
    expire_at: float | None = None
    next_run_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "schedule": self.schedule,
            "interval_seconds": self.interval_seconds,
            "delay_seconds": self.delay_seconds,
            "durable": self.durable is True,
            "payload": dict(self.payload or {}),
            "expire_at": self.expire_at,
            "next_run_at": self.next_run_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CronJob":
        payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
        return cls(
            job_id=str(data["job_id"]),
            kind=str(data["kind"]),
            schedule=str(data.get("schedule") or ""),
            interval_seconds=data.get("interval_seconds"),
            delay_seconds=data.get("delay_seconds"),
            durable=data.get("durable") is True,
            payload=dict(payload),
            expire_at=data.get("expire_at"),
            next_run_at=data.get("next_run_at"),
        )


def save_jobs(path: str | Path, jobs: list[CronJob]) -> None:
    durable = [job.to_dict() for job in jobs if job.durable]
    atomic_json(path, {"jobs": durable})


def load_jobs(path: str | Path) -> list[CronJob]:
    file_path = Path(path)
    if not file_path.is_file():
        return []
    data = json.loads(file_path.read_text(encoding="utf-8"))
    rows = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return [CronJob.from_dict(row) for row in rows if isinstance(row, dict)]
