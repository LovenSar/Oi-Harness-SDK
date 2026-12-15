"""Verify defensive findings against a frozen, synthetic evidence snapshot."""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Iterable


EventKey = tuple[str, str, str]
Edge = tuple[EventKey, EventKey]
_SUCCESSOR = {"requested": "recorded", "recorded": "completed"}
_SOURCES = frozenset({"agent", "network", "host"})
_CLOCK_TOLERANCE = 3
_MAX_STAGE_GAP = 60


@dataclass(frozen=True)
class Record:
    ref: str
    source: str
    origin: str
    origin_id: str
    time: int
    offset: int
    subject: str
    operation: str
    event: str
    display_name: str = "document viewer"

    @property
    def key(self) -> EventKey:
        return self.subject, self.operation, self.event

    @property
    def corrected_time(self) -> int:
        return self.time - self.offset


@dataclass(frozen=True)
class Snapshot:
    records: tuple[Record, ...]
    id: str

    @classmethod
    def freeze(cls, records: Iterable[Record]) -> Snapshot:
        ordered = tuple(sorted(records, key=lambda row: row.ref))
        if len({row.ref for row in ordered}) != len(ordered):
            raise ValueError("duplicate evidence locator")
        for row in ordered:
            if row.source not in _SOURCES or row.origin not in _SOURCES:
                raise ValueError("unknown fixture collector")
            if not all((row.ref, row.origin_id, row.subject, row.operation)):
                raise ValueError("missing evidence identity")
            if row.event not in {*_SUCCESSOR, "completed"}:
                raise ValueError("unknown fixture event")
        encoded = json.dumps([asdict(row) for row in ordered], sort_keys=True).encode()
        return cls(ordered, hashlib.sha256(encoded).hexdigest())


@dataclass(frozen=True)
class Review:
    reason: str
    refs: tuple[str, ...]
    edge: Edge | None = None


@dataclass
class Replay:
    snapshot: Snapshot
    events: dict[EventKey, tuple[Record, ...]]
    edges: dict[Edge, tuple[Record, ...]]
    review: list[Review]

    def report(self) -> dict:
        def cite(row: Record) -> dict:
            return {"snapshot_id": self.snapshot.id, "ref": row.ref,
                    "origin": row.origin, "observed_at": row.time,
                    "corrected_at": row.corrected_time}

        return {
            "snapshot_id": self.snapshot.id,
            "source_records": [asdict(row) for row in self.snapshot.records],
            "confirmed_events": [
                {"key": key, "evidence": [cite(row) for row in proof]}
                for key, proof in self.events.items()
            ],
            "confirmed_edges": [
                {"from": start, "to": end, "basis": "shared_operation_and_order",
                 "evidence": [cite(row) for row in proof]}
                for (start, end), proof in self.edges.items()
            ],
            "needs_review": [asdict(item) for item in self.review],
        }


def _collect(records: Iterable[Record]) -> dict[tuple[str, str], list[Record]]:
    groups = defaultdict(list)
    for row in records:
        groups[row.origin, row.origin_id].append(row)
    return groups


def _origin_groups(snapshot: Snapshot, by_source: bool) -> dict[tuple[str, str], list[Record]]:
    if not by_source or not snapshot.records:
        return _collect(snapshot.records)
    partitions = defaultdict(list)
    for row in snapshot.records:
        partitions[row.source].append(row)
    merged = defaultdict(list)
    with ThreadPoolExecutor(max_workers=len(partitions)) as workers:
        for groups in workers.map(_collect, partitions.values()):
            for key, rows in groups.items():
                merged[key].extend(rows)
    return merged


def _independent_records(groups) -> tuple[list[Record], list[Review]]:
    selected, review = [], []
    for _, rows in sorted(groups.items()):
        originals = [row for row in rows if row.source == row.origin]
        claims = {(row.key, row.corrected_time) for row in rows}
        if len(claims) != 1 or not originals:
            reason = "conflicting_origin" if len(claims) != 1 else "original_missing"
            review.append(Review(reason, tuple(sorted(row.ref for row in rows))))
        else:
            selected.append(min(originals, key=lambda row: row.ref))
    return selected, review


def _confirmed_events(records: list[Record], review: list[Review]) -> dict:
    subjects, grouped = defaultdict(set), defaultdict(list)
    for row in records:
        subjects[row.operation].add(row.subject)
        grouped[row.key].append(row)
    confirmed = {}
    for key, rows in sorted(grouped.items()):
        origins = {row.origin for row in rows}
        timestamps = [row.corrected_time for row in rows]
        reason = ""
        if len(subjects[key[1]]) > 1:
            reason = "conflicting_subject"
        elif len(origins) < 2:
            reason = "insufficient_sources"
        elif max(timestamps) - min(timestamps) > _CLOCK_TOLERANCE:
            reason = "conflicting_timestamps"
        if reason:
            review.append(Review(reason, tuple(sorted(row.ref for row in rows))))
        else:
            confirmed[key] = tuple(sorted(rows, key=lambda row: row.ref))
    return confirmed


def _ordered_pairs(first: tuple[Record, ...],
                   last: tuple[Record, ...]) -> dict[str, tuple[Record, Record]]:
    pairs = {}
    for left in first:
        for right in last:
            if left.origin != right.origin:
                continue
            gap = right.corrected_time - left.corrected_time
            if gap <= 0:
                return {}
            if gap <= _MAX_STAGE_GAP:
                pairs.setdefault(left.origin, (left, right))
    return pairs


def replay(snapshot: Snapshot, candidates: Iterable[Edge], *, by_source: bool = False) -> Replay:
    originals, review = _independent_records(_origin_groups(snapshot, by_source))
    events = _confirmed_events(originals, review)
    refs = defaultdict(list)
    for row in snapshot.records:
        refs[row.key].append(row.ref)
    edges = {}
    for start, end in sorted(set(candidates)):
        first, last = events.get(start, ()), events.get(end, ())
        reason = ""
        if start[:2] != end[:2] or _SUCCESSOR.get(start[2]) != end[2]:
            reason = "unrelated_events"
        elif not first or not last:
            reason = "unconfirmed_endpoint"
        else:
            pairs = _ordered_pairs(first, last)
            if len(pairs) >= 2:
                edges[start, end] = tuple(row for pair in pairs.values() for row in pair)
                continue
            reason = "unconfirmed_order"
        review.append(Review(reason, tuple(sorted(set(refs[start] + refs[end]))), (start, end)))
    return Replay(snapshot, events, edges, review)


def _supported_claims(result: Replay) -> tuple[int, int]:
    original = {row.ref: row for row in result.snapshot.records}
    independent, _ = _independent_records(_collect(result.snapshot.records))
    events_in_snapshot = _confirmed_events(independent, [])

    def resolves(rows: tuple[Record, ...]) -> bool:
        return bool(rows) and all(original.get(row.ref) == row and row.source == row.origin
                                  for row in rows)

    supported = 0
    for key, rows in result.events.items():
        times = [row.corrected_time for row in rows]
        supported += (key in events_in_snapshot and resolves(rows)
                      and all(row in events_in_snapshot[key] for row in rows)
                      and len({row.origin for row in rows}) >= 2
                      and max(times) - min(times) <= _CLOCK_TOLERANCE)
    for (start, end), rows in result.edges.items():
        first = tuple(row for row in rows if row.key == start)
        last = tuple(row for row in rows if row.key == end)
        supported += (resolves(rows) and start in result.events and end in result.events
                      and start[:2] == end[:2] and _SUCCESSOR.get(start[2]) == end[2]
                      and len(first) + len(last) == len(rows)
                      and all(row in events_in_snapshot.get(row.key, ()) for row in rows)
                      and len(_ordered_pairs(events_in_snapshot.get(start, ()),
                                             events_in_snapshot.get(end, ()))) >= 2
                      and len(_ordered_pairs(first, last)) >= 2)
    return supported, len(result.events) + len(result.edges)


def score(result: Replay, expected_events: frozenset[EventKey],
          expected_edges: frozenset[Edge]) -> dict:
    events, edges = set(result.events), set(result.edges)
    right_events, right_edges = len(events & expected_events), len(edges & expected_edges)
    supported, claims = _supported_claims(result)

    def count(numerator: int, denominator: int) -> dict:
        return {"matched": numerator, "total": denominator,
                "score": numerator / denominator if denominator else None}

    return {
        "accuracy": count(right_events, len(events)),
        "completeness": count(right_events, len(expected_events)),
        "connectivity": count(right_edges, len(expected_edges | edges)),
        "evidence": count(supported, claims),
        "false_events": sorted(events - expected_events),
        "missing_events": sorted(expected_events - events),
        "false_edges": sorted(edges - expected_edges),
        "missing_edges": sorted(expected_edges - edges),
    }
