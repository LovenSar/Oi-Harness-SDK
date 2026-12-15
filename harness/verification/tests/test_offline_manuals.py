from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from harness.tools.offline_acceptance.manual_cases import manual_report, sample_manual
from harness.tools.offline_acceptance.manuals import Manual, ManualSnapshot, PublishedManuals, sections


class OfflineManualTests(unittest.TestCase):
    def test_manual_report_checks_version_structure_and_searches(self):
        report = manual_report()
        self.assertEqual(report["passed"], 1)
        self.assertEqual(report["index_update"]["stale_hits"], 0)
        self.assertEqual({item["method"] for item in report["retrieval"]},
                         {"exact", "alias", "bm25", "fixed_vectors"})
        for result in report["retrieval"]:
            self.assertEqual(result["scores"]["recall_at_k"], 1)
            for ref in result["matches"]:
                self.assertEqual(ref["build_id"], report["index_update"]["repeat_build_id"])
                self.assertEqual(ref["version"], "v2")

    def test_unclosed_code_and_oversized_section_are_explicit_failures(self):
        with self.assertRaisesRegex(ValueError, "open fence"):
            sections(Manual("invalid", "v2", "## Heading\n```python\n## Still code"))
        with self.assertRaisesRegex(ValueError, "exceeds budget"):
            sections(Manual("oversized", "v2", "## Heading\n" + "a" * 1200))

    def test_concurrent_writer_cannot_overwrite_newer_snapshot(self):
        slot = PublishedManuals(ManualSnapshot.build((sample_manual("v1"),)))
        waiting, release = Event(), Event()

        def pause() -> None:
            waiting.set()
            if not release.wait(10):
                raise TimeoutError("writer was not released")

        with ThreadPoolExecutor(max_workers=1) as pool:
            stale = pool.submit(slot.update, (sample_manual("stale"),), after_first=pause)
            try:
                self.assertTrue(waiting.wait(10))
                current = slot.update((sample_manual("v2"),))
            finally:
                release.set()
            with self.assertRaisesRegex(RuntimeError, "another snapshot was published"):
                stale.result(timeout=10)
        self.assertIs(slot.read(), current)
        self.assertEqual(slot.read().exact("viewer.open_preview", "stale", 2), ())

    def test_token_like_name_does_not_substitute_for_exact_symbol(self):
        index = ManualSnapshot.build((sample_manual(),))
        expected, = index.exact("viewer.open_preview", "v2", 2)
        other, = index.exact("viewer.open_previewX", "v2", 2)
        self.assertNotEqual(expected.key, other.key)
        self.assertEqual(index.exact("viewer.open_preview", "v1", 2), ())
        self.assertEqual(index.lexical("readonly) OR", "v1", 2), ())

    def test_unsupported_answer_and_foreign_section_are_rejected(self):
        bad = manual_report("wrong_argument")
        self.assertEqual(bad["passed"], 0)
        self.assertEqual((bad["fixed_answer"]["relevance"], bad["fixed_answer"]["faithfulness"]), (0, 0))
        older = ManualSnapshot.build((sample_manual("v1"),))
        newer = ManualSnapshot.build((sample_manual("v2"),))
        with self.assertRaisesRegex(ValueError, "does not belong"):
            newer.references(older.fragments)

    def test_missing_fts_section_fails_snapshot_acceptance(self):
        lexical = ManualSnapshot.lexical

        def missing_section(snapshot, query, version, limit):
            return () if query == "Mode" else lexical(snapshot, query, version, limit)

        with patch.object(ManualSnapshot, "lexical", missing_section):
            report = manual_report()
        self.assertEqual(report["checks"]["document_version"], 0)
        self.assertEqual(report["passed"], 0)
