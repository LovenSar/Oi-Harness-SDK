"""Measure CPU-side work on fixed, in-memory fixtures."""
from __future__ import annotations

import tracemalloc
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from time import perf_counter
from unittest.mock import patch

from agent_runtime import note_memory
from agent_runtime.observability.metrics import error_rates, percentile

from .manual_cases import sample_manual
from .manuals import ManualSnapshot
from .runtime_checks import event_ledger
from .scenarios import Case, blue_report


def measure(operation: Callable[[], object], samples: int, input_records: int) -> dict:
    operation()
    elapsed = []
    for _ in range(samples):
        start = perf_counter()
        operation()
        elapsed.append((perf_counter() - start) * 1000)
    peak = None
    if not tracemalloc.is_tracing():
        tracemalloc.start()
        try:
            operation()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    return {"samples": samples, "input_records": input_records, "model_tokens": None,
            "p50_ms": percentile(elapsed, 50), "p95_ms": percentile(elapsed, 95),
            "python_peak_bytes": peak}


@dataclass(frozen=True)
class _Note:
    name: str
    payload: bytes

    def read_text(self, *, encoding: str, errors: str) -> str:
        return self.payload.decode(encoding, errors)


def _measure_notes(samples: int) -> dict:
    notes = tuple(
        _Note(f"note-{number}.md", "\n".join(
            f"Report entry {number}.{line} marked for review." for line in range(600)
        ).encode())
        for number in range(3)
    )
    with (patch.object(note_memory, "note_files", new=lambda _workspace: notes),
          patch.object(note_memory, "load_memory_index", new=lambda _workspace: {})):
        result = measure(
            lambda: note_memory.read_note_summary("fixture", today=date(2026, 1, 1)),
            samples, 1800,
        )
    return {**result, "input_files": len(notes), "input_bytes": sum(len(note.payload) for note in notes)}


def benchmark(fixtures: tuple[Case, ...], samples: int) -> dict:
    records = sum(len(case.snapshot.records) for case in fixtures)
    event_count = 10_000
    fixture_events = (
        ("tool_completed", {"status": "failed", "error_category": "fixture"}
         if index % 4 == 0 else {"status": "completed"})
        for index in range(event_count)
    )
    with closing(event_ledger(fixture_events)) as database:
        event_scan = measure(lambda: error_rates(database), samples, event_count)
        plan = [row[3] for row in database.execute(
            "EXPLAIN QUERY PLAN SELECT kind, payload_json, turn_id, created_at FROM events",
        )]
    manuals = tuple(sample_manual(document=f"viewer-{index}") for index in range(64))
    return {
        "event_scan": {**event_scan, "sqlite_plan": plan},
        "note_summary": _measure_notes(samples),
        "index_rebuild": measure(lambda: ManualSnapshot.build(manuals), samples, 192),
        "blue_serial": measure(lambda: blue_report(fixtures), samples, records),
        "blue_partitioned": measure(lambda: blue_report(fixtures, by_source=True), samples, records),
    }
