"""Synthetic record generators and independently specified replay expectations."""
from __future__ import annotations

from dataclasses import dataclass, replace

from .evidence import Edge, EventKey, Record, Snapshot, replay, score


@dataclass(frozen=True)
class Case:
    name: str
    snapshot: Snapshot
    proposed_edges: tuple[Edge, ...]
    expected_events: frozenset[EventKey]
    expected_edges: frozenset[Edge] = frozenset()
    expected_reviews: frozenset[str] = frozenset()


def _observe(case: str, key: EventKey, when: int,
             sources: tuple[str, ...] = ("agent", "network", "host")) -> tuple[Record, ...]:
    subject, operation, event = key
    return tuple(
        Record(f"fixtures/{case}/{source}.jsonl:{operation}-{event}", source, source,
               f"{operation}-{event}", when + (12 if source == "network" else 0),
               12 if source == "network" else 0, subject, operation, event)
        for source in sources
    )


def _forward(case: str, row: Record) -> Record:
    return replace(row, ref=f"fixtures/{case}/forwarded.jsonl:1", source="network")


def cases() -> tuple[Case, ...]:
    request = ("host-a", "review-1", "requested")
    recorded = ("host-a", "review-1", "recorded")
    completed = ("host-a", "review-1", "completed")
    other = ("host-b", "review-2", "recorded")
    first, second = (request, recorded), (recorded, completed)

    complete = (_observe("complete", request, 100) + _observe("complete", recorded, 110)
                + _observe("complete", completed, 120))
    missing = _observe("missing", request, 100, ("agent",))
    same_name = _observe("same_name", request, 100) + _observe("same_name", other, 101)
    conflict = _observe("conflict", request, 100, ("agent", "host"))
    bad_clock = _observe("bad_clock", request, 100) + _observe("bad_clock", recorded, 105)
    reversed_order = (_observe("reversed_order", request, 102)
                      + _observe("reversed_order", recorded, 100))
    disputed_order = (
        _observe("disputed_order", request, 100, ("agent", "host"))
        + _observe("disputed_order", request, 103, ("network",))
        + _observe("disputed_order", recorded, 103, ("agent", "host"))
        + _observe("disputed_order", recorded, 102, ("network",))
    )
    return (
        Case("complete", Snapshot.freeze((*complete, _forward("complete", complete[0]))),
             (first, second, (request, completed), first),
             frozenset((request, recorded, completed)), frozenset((first, second)),
             frozenset({"unrelated_events"})),
        Case("missing", Snapshot.freeze((*missing, _forward("missing", missing[0]))),
             (first,), frozenset(), expected_reviews=frozenset(
                 {"insufficient_sources", "unconfirmed_endpoint"})),
        Case("same_name", Snapshot.freeze(same_name), ((request, other),),
             frozenset((request, other)), expected_reviews=frozenset({"unrelated_events"})),
        Case("conflict", Snapshot.freeze((
            *conflict, replace(_forward("conflict", conflict[0]), subject="host-b"))),
            (), frozenset(), expected_reviews=frozenset(
                {"conflicting_origin", "insufficient_sources"})),
        Case("bad_clock", Snapshot.freeze((
            *bad_clock[:4], replace(bad_clock[4], offset=0), bad_clock[5])),
            (first,), frozenset((request,)), expected_reviews=frozenset(
                {"conflicting_timestamps", "unconfirmed_endpoint"})),
        Case("reversed_order", Snapshot.freeze(reversed_order),
             (first,), frozenset((request, recorded)),
             expected_reviews=frozenset({"unconfirmed_order"})),
        Case("disputed_order", Snapshot.freeze(disputed_order),
             (first,), frozenset((request, recorded)),
             expected_reviews=frozenset({"unconfirmed_order"})),
    )


def blue_report(fixtures: tuple[Case, ...], *, by_source: bool = False) -> dict:
    reports = []
    for case in fixtures:
        result = replay(case.snapshot, case.proposed_edges, by_source=by_source)
        scores = score(result, case.expected_events, case.expected_edges)
        found_reviews = {item.reason for item in result.review}
        review_gaps = sorted(case.expected_reviews - found_reviews)
        handled = set(result.edges) | {item.edge for item in result.review}
        candidate_gaps = sorted(set(case.proposed_edges) - handled)
        passed = not review_gaps and not candidate_gaps and all(
            scores[name]["matched"] == scores[name]["total"]
            for name in ("accuracy", "completeness", "connectivity", "evidence")
        )
        reports.append({"case": case.name, "passed": int(passed), "scores": scores,
                        "missing_review_reasons": review_gaps,
                        "unhandled_candidates": candidate_gaps, **result.report()})

    aggregate = {}
    for dimension in ("accuracy", "completeness", "connectivity", "evidence"):
        matched = sum(report["scores"][dimension]["matched"] for report in reports)
        total = sum(report["scores"][dimension]["total"] for report in reports)
        aggregate[dimension] = {
            "matched": matched, "total": total, "score": matched / total if total else None,
        }
    return {"scores": aggregate, "passed": int(bool(reports) and all(
        report["passed"] for report in reports)), "cases": reports}
