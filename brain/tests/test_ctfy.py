from __future__ import annotations
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from aovs.config import validate_ctfy
from aovs.service import Workbench
from aovs.util import AppError

TOKEN = 'testtoken'
CID = 'CTFCOMP1'
CHALLENGES = {
    'items': [
        {'id': 'C1', 'name': 'Stub One', 'category': 'web', 'difficulty': 'easy', 'solves_count': 5,
         'tags': ['a'], 'my_fully_solved': False, 'questions': [{'id': 'flag', 'prompt': 'Find it.', 'mode': 'dynamic'}],
         'attachments': [{'name': 'handout.txt'}], 'launch_ttl_s': 10800, 'internet': 'allow'},
        {'id': 'C2', 'name': 'Stub Two', 'category': 'web', 'difficulty': 'hard', 'solves_count': 0,
         'tags': [], 'my_fully_solved': True, 'questions': [], 'attachments': [], 'launch_ttl_s': 600, 'internet': 'deny'},
    ],
    'total': 2, 'limit': 100, 'offset': 0,
}
DETAIL = dict(CHALLENGES['items'][0], description='A stub challenge.\nSecond line.')
ATTACHMENT = b'attachment body\nsecond line'


class Stub(BaseHTTPRequestHandler):
    server: ThreadingHTTPServer

    def log_message(self, fmt, *args):
        pass

    def _authed(self):
        if self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            self._json(401, {'error': 'unauthorized'})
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
        if u.path == '/api/v1/challenges':
            return self._json(200, CHALLENGES)
        if u.path == '/api/v1/challenges/C1':
            self.server.state['detail_calls'] = self.server.state.get('detail_calls', 0) + 1
            detail = dict(DETAIL)
            if self.server.state['detail_calls'] > 1:
                detail['description'] = 'A stub challenge v2.\nChanged content.'
            return self._json(200, detail)
        if u.path == '/api/v1/challenges/C1/attachments/handout.txt':
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(ATTACHMENT)))
            self.end_headers()
            self.wfile.write(ATTACHMENT)
            return
        if u.path == '/api/v1/instances/INST1/status':
            self.server.state['status_calls'] += 1
            if self.server.state['status_calls'] == 1:
                return self._json(200, {'id': 'INST1', 'status': 'starting'})
            # Matches the real platform: status carries attack_surface but NO question list.
            body = {'id': 'INST1', 'status': 'ready',
                    'attack_surface': {'services': [{'service_type': 'https', 'host': 'stub.example', 'port': 443, 'path': '/', 'label': 'app'}]},
                    'expires_at': 123.5}
            if self.server.state.get('internal_topology'):
                body['attack_surface']['services'] = [{'service_type': 'http', 'host': 'x9z.internal', 'port': 80, 'path': '/', 'label': 'app'}]
                body['attack_surface']['vpn'] = {'proto': 'udp', 'host': 'node1.ctfy.run', 'port': 34108, 'config_url': ''}
            return self._json(200, body)
        if u.path == '/api/v1/instances':
            if self.server.state.get('instance_running'):
                return self._json(200, {'items': [{'id': 'INST1', 'challenge_id': 'C1', 'status': 'ready',
                                                   'expires_at': 123.5, 'services': []}], 'total': 1})
            return self._json(200, {'items': [], 'total': 0})
        self._json(404, {'error': 'not found'})

    def do_POST(self):
        if not self._authed():
            return
        length = int(self.headers.get('Content-Length', '0'))
        body = json.loads(self.rfile.read(length)) if length else {}
        if urlsplit(self.path).path == '/api/v1/instances':
            if self.server.state.get('instance_running'):
                return self._json(429, {'code': 'team_capacity_exceeded', 'detail': 'Max 1 concurrent instances per team (1 running)'})
            if body.get('challenge_id') != 'C1' or body.get('competition_id') != CID:
                return self._json(400, {'error': 'bad request'})
            self.server.state['instance_running'] = True
            return self._json(200, {'id': 'INST1', 'status': 'starting'})
        if urlsplit(self.path).path == '/api/v1/submissions':
            if set(body) != {'instance_id', 'question_id', 'answer'}:
                return self._json(400, {'error': 'bad request'})
            # Matches the real platform submission response shape.
            return self._json(200, {'correct': True, 'question_id': body['question_id'],
                                    'challenge_fully_solved': True, 'solve_time_s': 1.2, 'ranked': True})
        self._json(404, {'error': 'not found'})

    def do_DELETE(self):
        if not self._authed():
            return
        if urlsplit(self.path).path == '/api/v1/instances/INST1':
            self.server.state['instance_running'] = False
            return self._json(200, {'status': 'stopped', 'id': 'INST1'})
        self._json(404, {'error': 'not found'})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.w = Workbench(self.root, lock=False)
        self.s = self.w.store
        self.pid = self.s.create_project('ctfy 测试', '允许联网', True)['id']
        self.src = self.s.add_source(self.pid, '资料', '测试资料。\n第二行。', 'demo:src')
        self.rid = self.s.create_run(self.pid, 'ctfy 集成测试', ['demo'])['id']
        self.s.set_options(self.rid, {})
        self.s.update_run(self.rid, status='running')
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Stub)
        self.server.state = {'status_calls': 0}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.w.config.data['ctfy']['base_url'] = 'http://127.0.0.1:%d' % self.server.server_address[1]
        self.w.config.data['ctfy']['competition_id'] = CID
        env = patch.dict(os.environ, {'CTFY_TOKEN': TOKEN})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('AOVS_CTFY_COMPETITION', None)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.w.close()
        self.tmp.cleanup()

    def ctfy(self, action, payload, opid, project_revision=None):
        return self.w.engine.tools.execute(self.rid, 'ctfy_action',
                                           {'action': action, 'payload_json': json.dumps(payload)}, opid,
                                           project_revision if project_revision is not None else self.s.project(self.pid)['revision'])

    def runpy(self, code, timeout=30, opid='sandbox-op'):
        return self.w.engine.tools.execute(self.rid, 'run_python', {'code': code, 'timeout_seconds': timeout}, opid,
                                           self.s.project(self.pid)['revision'])


class CtfyClientTests(Base):
    def test_config_validation(self):
        with self.assertRaises(AppError):
            validate_ctfy({'base_url': 'http://example.com'})
        with self.assertRaises(AppError):
            validate_ctfy({'competition_id': 'a/b'})
        p = validate_ctfy({'base_url': 'https://ctfy.example/'})
        self.assertEqual(p['base_url'], 'https://ctfy.example')
        self.assertEqual(p['api_key_env'], 'CTFY_TOKEN')

    def test_missing_token_is_credential_error(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CTFY_TOKEN', None)
            with self.assertRaises(AppError) as cm:
                self.ctfy('list', {}, 'op-no-token')
            self.assertEqual(cm.exception.code, 'credential')

    def test_http_401_maps_to_credential(self):
        with patch.dict(os.environ, {'CTFY_TOKEN': 'wrongtoken'}):
            with self.assertRaises(AppError) as cm:
                self.ctfy('list', {}, 'op-401')
            self.assertEqual(cm.exception.code, 'credential')

    def test_competition_env_override(self):
        with patch.dict(os.environ, {'AOVS_CTFY_COMPETITION': 'OTHER1'}):
            settings, token = self.w.config.ctfy_settings()
            self.assertEqual(settings['competition_id'], 'OTHER1')

    def test_project_network_gate(self):
        pid2 = self.s.create_project('离线项目', 'x', False)['id']
        rid2 = self.s.create_run(pid2, 'g', ['demo'])['id']
        self.s.set_options(rid2, {})
        self.s.update_run(rid2, status='running')
        with self.assertRaises(AppError) as cm:
            self.w.engine.tools.execute(rid2, 'ctfy_action', {'action': 'list', 'payload_json': '{}'}, 'op-net',
                                        self.s.project(pid2)['revision'])
        self.assertEqual(cm.exception.code, 'network_policy')


class CtfyToolTests(Base):
    def test_help_and_list(self):
        h = self.ctfy('help', {}, 'op-help')
        self.assertIn('submit', h['actions'])
        rows = self.ctfy('list', {}, 'op-list')['challenges']
        self.assertEqual([r['id'] for r in rows], ['C1', 'C2'])
        self.assertFalse(rows[0]['my_fully_solved'])
        self.assertTrue(rows[1]['my_fully_solved'])

    def test_list_marks_local_correct_submissions(self):
        # A locally-recorded correct submission must flip the row even when the
        # platform team view has not caught up; this prevents re-solving.
        self.server.state['instance_running'] = True
        self.server.state['status_calls'] = 1
        self.ctfy('submit', {'challenge_id': 'C1', 'instance_id': 'INST1', 'answer': 'flag{stub}'}, 'op-seed')
        rows = self.ctfy('list', {}, 'op-list-marked')['challenges']
        row = [r for r in rows if r['id'] == 'C1'][0]
        self.assertTrue(row['solved_locally'])
        self.assertTrue(row['my_fully_solved'])

    def test_import_creates_versioned_source_with_attachment(self):
        out = self.ctfy('import', {'challenge_id': 'C1'}, 'op-import')
        self.assertEqual(len(out['sources']), 2)
        sources = [self.s.source(self.pid, x['id']) for x in self.s.sources(self.pid)]
        keys = {x['logical_key'] for x in sources}
        self.assertIn('ctfy:challenge:C1', keys)
        self.assertIn('ctfy:attach:C1:handout.txt', keys)
        before = [x for x in sources if x['logical_key'] == 'ctfy:challenge:C1'][0]
        self.ctfy('import', {'challenge_id': 'C1'}, 'op-import-2')
        after = [self.s.source(self.pid, x['id']) for x in self.s.sources(self.pid, include_inactive=True)]
        old = [x for x in after if x['id'] == before['id']][0]
        self.assertFalse(old['active'])
        current = [x for x in after if x['logical_key'] == 'ctfy:challenge:C1' and x['active']][0]
        self.assertNotEqual(current['id'], before['id'])

    def test_launch_status_submit_delete_cycle(self):
        launched = self.ctfy('launch', {'challenge_id': 'C1'}, 'op-launch')
        self.assertEqual(launched['status'], 'ready')
        self.assertEqual(launched['services'][0]['host'], 'stub.example')
        obj = self.s.object(self.pid, 'ctfy-inst:' + self.pid + ':C1')
        self.assertEqual(obj['kind'], 'ctfy_instance')
        self.assertEqual(obj['body']['instance_id'], 'INST1')
        listed = self.ctfy('instances', {}, 'op-instances')
        self.assertEqual([i['instance_id'] for i in listed['instances']], ['INST1'])
        status = self.ctfy('status', {'challenge_id': 'C1'}, 'op-status')
        self.assertEqual(status['body']['status'], 'ready')
        result = self.ctfy('submit', {'challenge_id': 'C1', 'answer': 'flag{stub}'}, 'op-submit')
        self.assertTrue(result['response']['correct'])
        subs = [x for x in self.s.objects(self.pid, 'ctfy_submission')]
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]['body']['answer'], 'flag{stub}')
        self.ctfy('delete', {'challenge_id': 'C1'}, 'op-delete')
        with self.assertRaises(AppError):
            self.ctfy('status', {'challenge_id': 'C1'}, 'op-status-2')

    def test_launch_warns_on_internal_vpn_topology(self):
        self.server.state['internal_topology'] = True
        out = self.ctfy('launch', {'challenge_id': 'C1'}, 'op-launch-vpn')
        self.assertIn('VPN', out['note'])
        self.assertIn('delete', out['note'])
        status = self.ctfy('status', {'challenge_id': 'C1'}, 'op-status-vpn')
        self.assertIn('topology_note', status)

    def test_launch_429_reports_blocking_instance(self):
        self.server.state['instance_running'] = True
        with self.assertRaises(AppError) as cm:
            self.ctfy('launch', {'challenge_id': 'C1'}, 'op-429')
        self.assertEqual(cm.exception.code, 'http_429')
        self.assertIn('INST1', str(cm.exception))
        self.assertIn('delete', str(cm.exception))

    def test_explicit_instance_id_adopts_into_project(self):
        self.server.state['instance_running'] = True
        self.server.state['status_calls'] = 1  # first poll would return 'starting'; jump to ready
        out = self.ctfy('status', {'challenge_id': 'C1', 'instance_id': 'INST1'}, 'op-adopt')
        self.assertEqual(out['body']['status'], 'ready')
        obj = self.s.object(self.pid, 'ctfy-inst:' + self.pid + ':C1')
        self.assertEqual(obj['body']['instance_id'], 'INST1')

    def test_created_instance_with_unusable_response_requires_reconciliation(self):
        with patch('aovs.ctfy.ctfy_request', return_value={'id': 'invalid/id'}):
            with self.assertRaises(AppError) as caught:
                self.ctfy('launch', {'challenge_id': 'C1'}, 'op-ambiguous-launch')
        self.assertEqual(caught.exception.code, 'needs_reconciliation')
        with self.s.connect() as connection:
            operation = connection.execute(
                "SELECT status,result FROM operations WHERE id='op-ambiguous-launch'"
            ).fetchone()
        self.assertEqual(operation['status'], 'unknown')
        self.assertTrue(json.loads(operation['result'])['side_effect_unknown'])

    def test_successful_submission_with_failed_local_record_requires_reconciliation(self):
        with patch('aovs.ctfy.ctfy_request', return_value={'correct': True}), \
                patch.object(self.s, 'put_object', side_effect=AppError('local ledger unavailable')):
            with self.assertRaises(AppError) as caught:
                self.ctfy('submit', {'challenge_id': 'C1', 'instance_id': 'I1',
                                     'question_id': 'Q1', 'answer': 'flag{x}'}, 'op-submit-ledger-failure')
        self.assertEqual(caught.exception.code, 'needs_reconciliation')

    def test_instance_records_are_project_scoped(self):
        pid2 = self.s.create_project('二号项目', 'x', True)['id']
        rid2 = self.s.create_run(pid2, 'g', ['demo'])['id']
        self.s.set_options(rid2, {})
        self.s.update_run(rid2, status='running')
        self.ctfy('launch', {'challenge_id': 'C1'}, 'op-launch-a')
        self.ctfy('delete', {'challenge_id': 'C1'}, 'op-del-a')
        tools = self.w.engine.tools
        out = tools.execute(rid2, 'ctfy_action',
                            {'action': 'launch', 'payload_json': json.dumps({'challenge_id': 'C1'})}, 'op-launch-b',
                            self.s.project(pid2)['revision'])
        self.assertEqual(out['status'], 'ready')
        obj2 = self.s.object(pid2, 'ctfy-inst:' + pid2 + ':C1')
        self.assertEqual(obj2['body']['instance_id'], 'INST1')
        self.assertTrue(self.s.object(self.pid, 'ctfy-inst:' + self.pid + ':C1')['body']['instance_id'] == 'INST1')

    def test_submit_requires_launch_first(self):
        with self.assertRaises(AppError):
            self.ctfy('submit', {'challenge_id': 'C2', 'answer': 'x'}, 'op-submit-noinst')

    def test_submit_with_explicit_instance_id_without_stored_record(self):
        # The instance belongs to another project (e.g. an earlier smoke): submit must
        # still work with an explicit instance_id, inferring the question from detail.
        self.server.state['instance_running'] = True
        result = self.ctfy('submit', {'challenge_id': 'C1', 'instance_id': 'INST1', 'answer': 'flag{stub}'}, 'op-submit-explicit')
        self.assertTrue(result['response']['correct'])
        subs = [x for x in self.s.objects(self.pid, 'ctfy_submission')]
        self.assertEqual(subs[0]['body']['instance_id'], 'INST1')
        self.assertEqual(subs[0]['body']['question_id'], 'flag')

    def test_submit_guard_blocks_redundant_resubmission(self):
        self.ctfy('launch', {'challenge_id': 'C1'}, 'op-guard-launch')
        first = self.ctfy('submit', {'challenge_id': 'C1', 'answer': 'flag{stub}'}, 'op-guard-1')
        self.assertTrue(first['response']['correct'])
        again = self.ctfy('submit', {'challenge_id': 'C1', 'answer': 'flag{stub}'}, 'op-guard-2')
        self.assertTrue(again['already_solved'])
        self.assertEqual(again['previous_submission']['response']['correct'], True)
        self.assertEqual(len([x for x in self.s.objects(self.pid, 'ctfy_submission')]), 1)
        forced = self.ctfy('submit', {'challenge_id': 'C1', 'answer': 'flag{stub}', 'force': True}, 'op-guard-3')
        self.assertTrue(forced['response']['correct'])
        self.assertEqual(len([x for x in self.s.objects(self.pid, 'ctfy_submission')]), 2)

    def test_unknown_action_and_fields_rejected(self):
        with self.assertRaises(AppError):
            self.ctfy('bogus', {}, 'op-bogus')
        with self.assertRaises(AppError) as cm:
            self.ctfy('import', {'challenge_id': 'C1', 'extra': 1}, 'op-extra')
        self.assertIn('challenge_id', str(cm.exception))
        self.assertIn('extra', str(cm.exception))


@unittest.skipUnless(__import__('os').environ.get('AOVS_TEST_DOCKER') == '1',
                     'requires opt-in AOVS_TEST_DOCKER=1 and prepared Docker image')
class SandboxTests(Base):
    def test_env_has_no_secrets(self):
        result = self.runpy('import os\nprint(sorted(os.environ))\n')
        self.assertEqual(result['exit_code'], 0)
        self.assertNotIn('CTFY_TOKEN', result['output'])
        self.assertNotIn('RESEARCH_API_KEY', result['output'])

    def test_workspace_readable_and_output_returned(self):
        (self.w.workspace.root(self.pid) / 'data.txt').write_text('hello-ws', encoding='utf-8')
        result = self.runpy('print(open("./workspace/data.txt").read())\n')
        self.assertIn('hello-ws', result['output'])

    def test_timeout_kills(self):
        start = time.monotonic()
        result = self.runpy('import time\ntime.sleep(60)\n', timeout=5)
        self.assertTrue(result['timed_out'])
        self.assertLess(time.monotonic() - start, 25)

    def test_output_truncated(self):
        result = self.runpy('print("A"*300000)\n')
        self.assertTrue(result['truncated'] or len(result['output']) <= 100000)
        self.assertLessEqual(len(result['output']), 100000)

    def test_unicode_output(self):
        result = self.runpy('print("中文输出测试")\n')
        self.assertIn('中文输出测试', result['output'])

    def test_service_paths_are_not_mounted(self):
        result = self.runpy('import os; print(any(os.path.exists(p) for p in ["/data", "/run/secrets", "/opt/aovs"]))')
        self.assertEqual(result['output'].strip(), 'False')

    def test_admin_api_is_in_another_network_namespace(self):
        result = self.runpy('import socket; s=socket.socket(); print(s.connect_ex(("127.0.0.1",8765)) != 0)')
        self.assertEqual(result['output'].strip(), 'True')


class MissionGuardTests(Base):
    def setUp(self):
        super().setUp()
        self.m = self.w.missions

    def _mission(self, **policy):
        self.s.update_run(self.rid, status='paused')
        return self.m.create(self.pid, {'goal': '解题', 'policy': {'min_call_interval_seconds': 0, 'interval_seconds': 1,
                                                                   'total_max_calls': 40, **policy}})

    def _running(self, mid):
        with self.s.transaction() as c:
            c.execute('INSERT OR REPLACE INTO mission_runs VALUES(?,?,?,?)', (self.rid, mid, 1, time.time()))
            c.execute("UPDATE missions SET state='running' WHERE id=?", (mid,))

    def test_ctfy_action_denied_without_policy(self):
        m = self._mission()
        self._running(m['id'])
        with self.assertRaises(AppError) as cm:
            self.m.guard_tool(self.rid, 'ctfy_action', {'action': 'list'})
        self.assertEqual(cm.exception.code, 'mission_permission')
        self.assertEqual(self.m.get(m['id'])['state'], 'attention')

    def test_ctfy_action_allowed_with_policy(self):
        m = self._mission(allow_ctfy=True)
        self._running(m['id'])
        self.m.guard_tool(self.rid, 'ctfy_action', {'action': 'submit'})

    def test_delegated_paid_solver_requires_live_authorization(self):
        m=self._mission(allow_ctfy=True,allow_live=False)
        self._running(m['id'])
        with self.assertRaises(AppError):
            self.m.guard_tool(self.rid,'ctfy_action',{'action':'champion','payload_json':'{"action":"solve","challenge_id":"C1"}'})

    def test_run_python_denied_without_policy(self):
        m = self._mission()
        self._running(m['id'])
        with self.assertRaises(AppError):
            self.m.guard_tool(self.rid, 'run_python', {})

    def test_run_python_allowed_with_policy(self):
        m = self._mission(allow_code_execution=True)
        self._running(m['id'])
        self.m.guard_tool(self.rid, 'run_python', {})

    def test_mission_create_validates_new_flags(self):
        with self.assertRaises(AppError):
            self._mission(allow_ctfy='yes')
        m = self._mission(allow_ctfy=True, allow_code_execution=True)
        self.assertTrue(m['policy']['allow_ctfy'])

    def test_context_packet_reflects_grants(self):
        m = self._mission(allow_ctfy=True, allow_code_execution=True)
        self._running(m['id'])
        packet = self.m.context_packet(self.rid)
        self.assertIn('ctfy 平台操作', packet['authority'])
        self.assertIn('run_python', packet['authority'])
        self.assertIn('不得写工作区', packet['authority'])
        self.assertEqual(m['policy']['authority'], 'explicit_user_authorized_drafts')

    def test_context_packet_carries_solved_list(self):
        # Context rebuilds must not erase the authoritative solved memory.
        m = self._mission(allow_ctfy=True)
        self._running(m['id'])
        self.s.put_object(self.pid, 'ctfy_submission',
                          {'challenge_id': 'C1', 'question_id': 'flag', 'answer': 'x',
                           'response': {'correct': True}, 'submitted_at': '2026-11-05T00:00:00Z'}, self.rid, 'reported')
        packet = self.m.context_packet(self.rid)
        self.assertEqual(packet.get('ctfy_solved_challenges'), ['C1'])

    def test_context_packet_no_solved_list_without_ctfy_grant(self):
        m = self._mission()
        self._running(m['id'])
        self.s.put_object(self.pid, 'ctfy_submission',
                          {'challenge_id': 'C1', 'question_id': 'flag', 'answer': 'x',
                           'response': {'correct': True}, 'submitted_at': '2026-11-05T00:00:00Z'}, self.rid, 'reported')
        packet = self.m.context_packet(self.rid)
        self.assertNotIn('ctfy_solved_challenges', packet)

    def test_context_packet_read_only_without_grants(self):
        m = self._mission()
        self._running(m['id'])
        packet = self.m.context_packet(self.rid)
        self.assertNotIn('run_python', packet['authority'])
        self.assertNotIn('ctfy 平台操作', packet['authority'])
        self.assertIn('不得写工作区', packet['authority'])
        self.assertEqual(m['policy']['authority'], 'explicit_user_read_only_drafts')
