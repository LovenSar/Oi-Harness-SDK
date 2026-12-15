"""Search retains lexical ranking and bounded memory as archived evidence grows."""
import gc
from pathlib import Path
import tempfile
import tracemalloc
import unittest

from aovs.store import Store


class SearchResourceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / 'research.sqlite3')
        self.pid = self.store.create_project('Search fixture')['id']

    def source(self, title, text, **kwargs):
        return self.store.add_source(self.pid, title, text, **kwargs)

    def legacy_results(self, query, limit):
        terms = self.store.terms(query)
        with self.store.connect() as connection:
            rows = connection.execute('''SELECT ch.*,s.title FROM chunks ch JOIN sources s ON s.id=ch.source_id
                WHERE s.project_id=? AND s.active=1 ORDER BY ch.id DESC''', (self.pid,)).fetchall()
        scored = []
        for row in rows:
            body, title = row['text'].lower(), row['title'].lower()
            score = sum(min(body.count(term), 4) + 3 * int(term in title) for term in terms)
            if score or not terms:
                scored.append((score, row))
        scored.sort(key=lambda value: value[0], reverse=True)
        results = []
        for score, row in scored[:max(1, min(limit, 12))]:
            if len(row['text']) > 16000:
                continue
            result = self.store.read_source(self.pid, row['source_id'], row['start_line'],
                                            row['end_line'] - row['start_line'] + 1)
            result['score'] = score
            results.append(result)
        return results

    def test_lexical_scores_order_limits_and_fallback_match_existing_search(self):
        self.source('Alpha title', 'ALPHA beta alpha alpha alpha alpha')
        self.source('Different title', 'alpha beta beta beta beta')
        self.source('上下文', '上下文与上下文的中文资料')
        for index in range(16):
            self.source('Tie ' + str(index), 'alpha\n' + ('line\n' * 180))
        self.source('Old alpha title', 'alpha alpha alpha alpha', logical_key='replace')
        self.source('New unrelated title', 'unrelated', logical_key='replace')
        other = self.store.create_project('Other project')['id']
        self.store.add_source(other, 'Alpha beta', 'alpha alpha beta beta')
        for query in ('ALPHA beta', '上下文', 'missing-term', '!?'):
            for limit in (0, 1, 6, 12, 100):
                with self.subTest(query=query, limit=limit):
                    self.assertEqual(self.store.search(self.pid, query, limit), self.legacy_results(query, limit))

    def test_equal_scores_prefer_newest_chunk(self):
        first = self.source('First', 'needle')
        second = self.source('Second', 'needle')
        third = self.source('Third', 'needle')
        found = self.store.search(self.pid, 'needle', 2)
        self.assertEqual([item['source_id'] for item in found], [third['id'], second['id']])
        self.assertNotIn(first['id'], [item['source_id'] for item in found])

    def test_oversized_winner_is_skipped_without_backfilling(self):
        ordinary = self.source('Ordinary', 'needle')
        oversized = self.source('Needle title', 'needle ' * 2400)
        self.assertEqual(self.store.search(self.pid, 'needle', 1), [])
        results = self.store.search(self.pid, 'needle', 2)
        self.assertEqual([item['source_id'] for item in results], [ordinary['id']])
        self.assertNotIn(oversized['id'], [item['source_id'] for item in results])

    def test_only_returned_results_are_observed(self):
        self.source('First', 'needle')
        newest = self.source('Second', 'needle')
        run = self.store.create_run(self.pid, 'Observe selected evidence', ['demo'])
        result = self.store.search(self.pid, 'needle', 1, run['id'])
        with self.store.connect() as connection:
            observed = connection.execute('SELECT source_id,start_line,end_line FROM observations WHERE run_id=?',
                                          (run['id'],)).fetchall()
        self.assertEqual([tuple(row) for row in observed], [(newest['id'], result[0]['start_line'], result[0]['end_line'])])

    def test_peak_search_memory_does_not_scale_with_all_chunk_bodies(self):
        # Every source has 120 complete chunks. The larger database adds over
        # 15 MB of matching chunk text; result output remains twelve short spans.
        body = '\n'.join('needle ' + 'x' * 4096 for _ in range(120))
        for index in range(2):
            self.source('Evidence ' + str(index), body)

        def measured_search():
            gc.collect()
            tracemalloc.start()
            try:
                results = self.store.search(self.pid, 'needle', 12)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertEqual(len(results), 12)
            self.assertTrue(all(item['score'] == 1 for item in results))
            return peak

        small = measured_search()
        for index in range(2, 34):
            self.source('Evidence ' + str(index), body)
        large = measured_search()
        self.assertLess(large, small + 2 * 1024 * 1024,
                        f'Growing evidence should not retain all chunk bodies: {small=} {large=}')


if __name__ == '__main__':
    unittest.main()
