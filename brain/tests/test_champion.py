from __future__ import annotations
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from aovs.service import Workbench
from aovs.util import AppError

GW_TOKEN = 'gwtok'
JOB_ID = 'job-123-abc'
DONE_JOB = {
    'id': JOB_ID, 'challenge_id': 'C1', 'state': 'done',
    'result': {'answers': {'flag': 'FLAG{x}'}, 'solved': ['flag'],
               'stop_reason': 'done', 'fully_solved': True},
    'blackboard_digest': {'findings': [{'type': 'url', 'value': 'http://t/'}],
                          'credentials': [], 'failed_paths': [], 'hints': []},
}


class GatewayStub(BaseHTTPRequestHandler):
    server: ThreadingHTTPServer

    def log_message(self, fmt, *args):
        pass

    def _authed(self):
        if self.headers.get('Authorization') != 'Bearer ' + GW_TOKEN:
            body = json.dumps({'error': 'bad_token'}).encode()
            self.send_response(401)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def _json(self, status, value):
        body = json.dumps(value).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authed():
            return
        u = urlsplit(self.path)
        if u.path == '/health':
            return self._json(200, {'ok': True, 'image': True, 'jobs_total': 1, 'running': 0, 'queued': 0})
        if u.path == '/jobs/' + JOB_ID:
            self.server.state['done'] = True
            return self._json(200, DONE_JOB)
        if u.path == '/jobs':
            return self._json(200, {'jobs': [DONE_JOB]})
        if u.path == '/knowledge':
            return self._json(200, {'solved': [], 'techniques': [{'pattern': 'jwt', 'worked': 'alg none'}],
                                    'credentials': [], 'failed': []})
        self._json(404, {'error': 'no_path'})

    def do_POST(self):
        if not self._authed():
            return
        u = urlsplit(self.path)
        if u.path == '/solve':
            length = int(self.headers.get('Content-Length', 0))
            payload = json.loads(self.rfile.read(length) or b'{}')
            if payload.get('challenge_id') != 'C1':
                return self._json(400, {'error': 'bad_challenge_id'})
            return self._json(200, {'job_id': JOB_ID, 'state': 'queued'})
        if u.path == '/knowledge':
            length = int(self.headers.get('Content-Length', 0))
            payload = json.loads(self.rfile.read(length) or b'{}')
            merged = sum(len(v) for v in payload.values() if isinstance(v, list))
            return self._json(200, {'merged': merged})
        if u.path == '/jobs/' + JOB_ID + '/cancel':
            return self._json(200, {'job_id': JOB_ID, 'state': 'cancelled'})
        self._json(404, {'error': 'no_path'})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.w = Workbench(self.root, lock=False)
        self.s = self.w.store
        self.pid = self.s.create_project('champion 测试', '允许联网', True)['id']
        self.rid = self.s.create_run(self.pid, '融合测试', ['demo'])['id']
        self.s.set_options(self.rid, {})
        self.s.update_run(self.rid, status='running')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), GatewayStub)
        self.server.state = {}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        env = patch.dict(os.environ, {
            'AOVS_CHAMPION_URL': 'http://127.0.0.1:%d' % self.server.server_address[1],
            'AOVS_CHAMPION_TOKEN': GW_TOKEN})
        env.start()
        self.addCleanup(env.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.w.close()
        self.tmp.cleanup()

    def champion(self, action, payload, opid='op-x'):
        return self.w.engine.tools.execute(self.rid, 'ctfy_action',
                                           {'action': 'champion',
                                            'payload_json': json.dumps({'action': action, **payload})},
                                           opid, self.s.project(self.pid)['revision'])


class ChampionToolTests(Base):
    def test_help_lists_actions_and_config_state(self):
        h = self.champion('help', {})
        self.assertIn('solve', h['actions'])
        self.assertIn('curate', h['actions'])
        self.assertTrue(h['configured'])
        self.assertIn('curate', h['note'])

    def test_successful_solve_without_job_id_requires_reconciliation(self):
        with patch('aovs.champion.champion_request', return_value={'state': 'queued'}):
            with self.assertRaises(AppError) as caught:
                self.champion('solve', {'challenge_id': 'C1'}, 'op-solve-missing-job-id')
        self.assertEqual(caught.exception.code, 'needs_reconciliation')

    def test_solve_creates_job_and_records_object(self):
        out = self.champion('solve', {'challenge_id': 'C1'}, 'op-solve')
        self.assertEqual(out['job_id'], JOB_ID)
        self.assertEqual(out['state'], 'queued')
        objs = [o for o in self.s.objects(self.pid, 'ctfy_champion_run')]
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0]['body']['challenge_id'], 'C1')
        self.assertEqual(objs[0]['body']['job_id'], JOB_ID)

    def test_solve_idempotent_per_operation(self):
        self.champion('solve', {'challenge_id': 'C1'}, 'op-solve')
        self.champion('solve', {'challenge_id': 'C1'}, 'op-solve')
        self.assertEqual(len(self.s.objects(self.pid, 'ctfy_champion_run')), 1)

    def test_status_updates_record_with_result_and_digest(self):
        self.champion('solve', {'challenge_id': 'C1'}, 'op-solve')
        out = self.champion('status', {'job_id': JOB_ID}, 'op-status')
        self.assertEqual(out['state'], 'done')
        objs = self.s.objects(self.pid, 'ctfy_champion_run')
        body = objs[0]['body']
        self.assertEqual(body['state'], 'done')
        self.assertEqual(body['result']['answers']['flag'], 'FLAG{x}')
        self.assertIn('findings', body['blackboard_digest'])

    def test_knowledge_roundtrip_and_curation_record(self):
        k = self.champion('knowledge', {}, 'op-knowledge')['knowledge']
        self.assertEqual(k['techniques'][0]['pattern'], 'jwt')
        out = self.champion('curate', {'techniques': [{'pattern': 'sqli', 'worked': 'union'}],
                                        'failed': [{'challenge': 'C1', 'approaches': 'x'}]}, 'op-curate')
        self.assertEqual(out['merged'], 2)
        objs = self.s.objects(self.pid, 'ctfy_champion_knowledge')
        self.assertEqual(len(objs), 1)
        self.assertEqual(objs[0]['body']['curated']['techniques'][0]['pattern'], 'sqli')

    def test_cancel_and_jobs_and_health(self):
        out = self.champion('cancel', {'job_id': JOB_ID}, 'op-cancel')
        self.assertEqual(out['state'], 'cancelled')
        self.assertIn('jobs', self.champion('jobs', {}, 'op-jobs'))
        self.assertTrue(self.champion('health', {}, 'op-health')['ok'])

    def test_bad_challenge_id_rejected_before_call(self):
        with self.assertRaises(AppError) as cm:
            self.champion('solve', {'challenge_id': 'bad id!'}, 'op-bad')
        self.assertIn('非法字符', str(cm.exception))

    def test_bad_job_id_rejected(self):
        with self.assertRaises(AppError):
            self.champion('status', {'job_id': '../etc'}, 'op-bad-job')

    def test_unknown_sub_action_and_fields_rejected(self):
        with self.assertRaises(AppError):
            self.champion('explode', {}, 'op-unknown')
        with self.assertRaises(AppError):
            self.champion('solve', {'challenge_id': 'C1', 'extra': 1}, 'op-extra')

    def test_missing_config_is_credential_error(self):
        with patch.dict(os.environ, {'AOVS_CHAMPION_URL': '', 'AOVS_CHAMPION_TOKEN': ''}):
            with self.assertRaises(AppError) as cm:
                self.champion('solve', {'challenge_id': 'C1'}, 'op-noconf')
            self.assertEqual(cm.exception.code, 'credential')

    def test_public_gateway_host_rejected(self):
        with patch.dict(os.environ, {'AOVS_CHAMPION_URL': 'http://8.8.8.8:8780'}):
            with self.assertRaises(AppError) as cm:
                self.champion('health', {}, 'op-public')
            self.assertIn('内网', str(cm.exception))

    def test_project_network_gate(self):
        pid2 = self.s.create_project('离线项目', 'x', False)['id']
        rid2 = self.s.create_run(pid2, 'g', ['demo'])['id']
        self.s.set_options(rid2, {})
        self.s.update_run(rid2, status='running')
        with self.assertRaises(AppError) as cm:
            self.w.engine.tools.execute(rid2, 'ctfy_action',
                                        {'action': 'champion', 'payload_json': '{"action":"health"}'},
                                        'op-net', self.s.project(pid2)['revision'])
        self.assertEqual(cm.exception.code, 'network_policy')

    def test_gateway_down_is_network_error(self):
        with patch.dict(os.environ, {'AOVS_CHAMPION_URL': 'http://127.0.0.1:1'}):
            with self.assertRaises(AppError) as cm:
                self.champion('health', {}, 'op-down')
            self.assertEqual(cm.exception.code, 'network')


if __name__ == '__main__':
    unittest.main()
