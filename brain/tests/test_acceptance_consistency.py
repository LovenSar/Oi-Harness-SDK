import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aovs.service import Workbench
from aovs.util import AppError, atomic_json, digest, dumps
from aovs.verification import tree_hash


class AcceptanceConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = Workbench(Path(self.temp.name), lock=False)
        self.pid = self.app.store.create_project('acceptance races')['id']
        self.rid = self.app.store.create_run(self.pid, 'verify', ['demo'])['id']
        self.app.store.update_run(self.rid, status='paused')
        self.source = self.app.workspace.root(self.pid)
        (self.source / 'answer.py').write_bytes(b'answer=42')
        self.acceptance = self.app.workspace.acceptance
        self.suite = self.acceptance.install(self.pid, {
            'title': 'protected suite', 'python_tests': {'test_answer.py': 'import unittest'}})

    def tearDown(self):
        self.app.close()
        self.temp.cleanup()

    def approval(self, candidate_id=None):
        payload = self.acceptance.request_docker(self.rid, self.suite['id'],
                                                  'verify-' + str(candidate_id), candidate_id)['payload']
        return json.loads(payload) if isinstance(payload, str) else payload

    def response(self, output='AOVS_TEST_COUNT=1'):
        return {'exit_code': 0, 'timed_out': False, 'truncated': False, 'output': output}

    def execute(self, payload, callback):
        with patch.dict(os.environ, {'AOVS_EXECUTION_GATEWAY': '1'}), \
                patch('aovs.sandbox.remote_python', side_effect=callback):
            return self.acceptance.docker(self.pid, self.rid, payload)

    def candidate(self):
        candidate = self.app.store.put_object(self.pid, 'candidate', {'content': 'approved answer'}, self.rid)
        folder = self.app.directory / 'branches' / candidate['id'] / 'workspace'
        folder.mkdir(parents=True)
        (folder / 'answer.py').write_bytes(b'answer=42')
        return candidate

    def test_suite_changed_during_execution_cannot_pass(self):
        payload = self.approval()
        def changed(*args):
            obj, suite = self.acceptance.load(self.pid, self.suite['id'])
            suite['title'] = 'replacement suite'
            atomic_json(self.acceptance.root / self.pid / obj['body']['filename'], suite)
            self.app.store.put_object(self.pid, 'acceptance_suite',
                {**obj['body'], 'sha': digest(dumps(suite))}, status='active', oid=obj['id'])
            return self.response()
        result = self.execute(payload, changed)
        self.assertFalse(result['passed'])
        self.assertFalse(result['snapshot_current'])

    def test_candidate_report_changed_after_approval_refuses_execution(self):
        candidate = self.candidate()
        payload = self.approval(candidate['id'])
        self.app.store.put_object(self.pid, 'candidate', {'content': 'changed answer'}, self.rid, oid=candidate['id'])
        with patch.dict(os.environ, {'AOVS_EXECUTION_GATEWAY': '1'}), \
                patch('aovs.sandbox.remote_python') as remote:
            with self.assertRaises(AppError) as caught:
                self.acceptance.docker(self.pid, self.rid, payload)
        self.assertEqual(caught.exception.status, 409)
        remote.assert_not_called()

    def test_candidate_report_changed_during_execution_cannot_pass(self):
        candidate = self.candidate()
        payload = self.approval(candidate['id'])
        def changed(*args):
            self.app.store.put_object(self.pid, 'candidate', {'content': 'changed answer'}, self.rid, oid=candidate['id'])
            return self.response()
        result = self.execute(payload, changed)
        self.assertFalse(result['passed'])
        self.assertFalse(result['snapshot_current'])

    def test_candidate_approval_keeps_content_and_workspace_identity(self):
        candidate = self.candidate()
        payload = self.approval(candidate['id'])
        result = self.execute(payload, lambda *args: self.response())
        self.assertTrue(result['passed'])
        self.assertEqual(result['candidate_report_sha'], digest('approved answer'))
        self.assertEqual(result['candidate_workspace_sha'], payload['candidate_sha'])

    def test_invalidated_workspace_records_failed_result_after_execution(self):
        payload = self.approval()
        def changed(*args):
            (self.source / 'answer.py').write_bytes(b'x' * 2_000_001)
            return self.response()
        result = self.execute(payload, changed)
        self.assertFalse(result['passed'])
        self.assertFalse(result['snapshot_current'])

    def test_local_copy_changed_during_capture_is_rejected_before_launch(self):
        payload = self.approval()
        _, suite = self.acceptance.load(self.pid, self.suite['id'])
        original = __import__('aovs.verification', fromlist=['read_bytes_limited']).read_bytes_limited
        def read(path, *args):
            return b'answer=0' if path == self.source / 'answer.py' else original(path, *args)
        with patch('aovs.verification.read_bytes_limited', side_effect=read), \
                patch('aovs.verification.subprocess.Popen') as launch:
            with self.assertRaises(AppError) as caught:
                self.acceptance._local_docker(self.source, suite, payload, 'fake-container')
        self.assertEqual(caught.exception.status, 409)
        launch.assert_not_called()

    def test_oversized_and_embedded_test_counts_cannot_certify_success(self):
        payload = self.approval()
        for output in ['AOVS_TEST_COUNT=' + '9' * 5000, 'prefix AOVS_TEST_COUNT=1', 'AOVS_TEST_COUNT=1suffix']:
            with self.subTest(output=output[:40]):
                result = self.execute(payload, lambda *args: self.response(output))
                self.assertFalse(result['passed'])
                self.assertEqual(result['test_count'], 0)

    def test_tree_hash_rejects_oversized_file_without_unbounded_read(self):
        (self.source / 'answer.py').write_bytes(b'x' * 2_000_001)
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('unbounded read')):
            with self.assertRaises(AppError) as caught:
                tree_hash(self.source)
        self.assertEqual(caught.exception.status, 413)


if __name__ == '__main__':
    unittest.main()
