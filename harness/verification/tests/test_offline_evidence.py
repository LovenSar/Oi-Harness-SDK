from __future__ import annotations

import unittest
from dataclasses import replace

from harness.tools.offline_acceptance.evidence import Snapshot, replay, score
from harness.tools.offline_acceptance.scenarios import blue_report, cases


class EvidenceReplayTests(unittest.TestCase):
    def test_all_fixture_gold_sets_and_review_reasons(self):
        report = blue_report(cases())
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["scores"]["accuracy"], {"matched": 10, "total": 10, "score": 1})
        self.assertEqual(report["scores"]["completeness"]["score"], 1)
        self.assertEqual(report["scores"]["connectivity"], {"matched": 2, "total": 2, "score": 1})
        self.assertEqual(report["scores"]["evidence"]["score"], 1)
        for fixture in report["cases"]:
            by_ref = {row["ref"]: row for row in fixture["source_records"]}
            claims = fixture["confirmed_events"] + fixture["confirmed_edges"]
            for claim in claims:
                for ref in claim["evidence"]:
                    self.assertEqual(ref["snapshot_id"], fixture["snapshot_id"])
                    self.assertEqual(ref["observed_at"], by_ref[ref["ref"]]["time"])
                    self.assertNotIn("forwarded", ref["ref"])

    def test_forwarded_and_conflicting_rows_remain_visible_to_review(self):
        report = {case["case"]: case for case in blue_report(cases())["cases"]}
        for name in ("missing", "conflict"):
            self.assertEqual(report[name]["confirmed_events"], [])
        conflict = report["conflict"]["needs_review"]
        self.assertTrue(any(item["reason"] == "conflicting_origin" and len(item["refs"]) == 2
                            for item in conflict))

    def test_partitioning_preserves_exact_report_and_deduplication(self):
        fixtures = cases()
        self.assertEqual(blue_report(fixtures, by_source=True), blue_report(fixtures))

    def test_third_source_order_conflict_requires_review_even_if_omitted_from_claim(self):
        case = next(item for item in cases() if item.name == "disputed_order")
        result = replay(case.snapshot, case.proposed_edges)
        edge = case.proposed_edges[0]
        self.assertEqual(result.edges, {})
        self.assertTrue(any(item.reason == "unconfirmed_order" and item.edge == edge
                            and len(item.refs) == 6 for item in result.review))
        result.edges[edge] = tuple(row for key in edge for row in result.events[key]
                                   if row.origin != "network")
        self.assertEqual(score(result, case.expected_events, case.expected_edges)
                         ["evidence"]["matched"], 2)

    def test_score_flags_forged_reference_and_wrong_subject(self):
        case = cases()[0]
        result = replay(case.snapshot, case.proposed_edges)
        key = next(iter(result.events))
        rows = result.events[key]
        result.events[key] = (replace(rows[0], ref="fixtures/absent"), *rows[1:])
        scores = score(result, case.expected_events, case.expected_edges)
        self.assertEqual(scores["evidence"]["score"], 0.8)
        result.events[key] = rows
        result.events[("another-host", *key[1:])] = rows
        scores = score(result, case.expected_events, case.expected_edges)
        self.assertEqual(scores["accuracy"]["score"], 0.75)
        self.assertEqual(scores["evidence"]["matched"], 5)

    def test_snapshot_identity_is_order_independent_and_binds_records(self):
        source = cases()[0].snapshot
        self.assertEqual(source, Snapshot.freeze(reversed(source.records)))
        changed = (replace(source.records[0], time=200), *source.records[1:])
        self.assertNotEqual(source.id, Snapshot.freeze(changed).id)
        with self.assertRaisesRegex(ValueError, "duplicate evidence locator"):
            Snapshot.freeze((*source.records, source.records[0]))
