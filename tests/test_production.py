import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import agent_broker
import gateway
import champion_agent as agent
from cortex import Cortex
from http_support import request_json
from runtime_support import StateLock, atomic_json, read_artifact
from verify_result import finalize, record_submission


class ReceiptAndBrokerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / '.verified' / 'job-test.json'
        self.broker = agent_broker.AgentBroker()
        self.job = {'id': 'job-test', 'timeout': 300, 'meta': {'questions': [{'id': 'q1'}, {'id': 'q2'}]}}
        self.token = self.broker.register(self.job, self.root, 2)
        atomic_json(self.root / '.instances' / 'job-test.json', {'instance_id': 'inst-trusted'})

    def tearDown(self):
        self.tmp.cleanup()

    def test_forged_result_never_becomes_verified(self):
        candidate = self.root / 'result.json'
        atomic_json(candidate, {'solved': ['q1', 'q2'], 'answers': {'q1': 'fake', 'q2': 'fake'}, 'fully_solved': True})
        self.assertEqual(finalize(self.path, candidate)['solved'], [])

    def test_partial_success_survives_crash_without_claiming_completion(self):
        record_submission(self.path, 'q1', 'answer', {'correct': True}, {'q1', 'q2'})
        result = finalize(self.path, self.root / 'missing.json')
        self.assertEqual(result['solved'], ['q1'])
        self.assertFalse(result['fully_solved'])
        self.assertEqual(result['state'], 'no_result')

    def test_receipts_require_boolean_success_and_all_questions(self):
        record_submission(self.path, 'q1', 'fake', {'correct': 'true'}, {'q1', 'q2'})
        self.assertFalse(read_artifact(self.path)['solved'])
        record_submission(self.path, 'q1', 'ok', {'correct': True}, {'q1', 'q2'})
        result = record_submission(self.path, 'q2', 'ok', {'status': 'already_solved'}, {'q1', 'q2'})
        self.assertTrue(result['fully_solved'])

    def test_submission_scope_and_instance_are_fixed(self):
        platform = Mock(return_value={'correct': True})
        self.broker.handle(self.token, 'submit', {'question_id': 'q1', 'answer': 'ok'}, platform, lambda: '')
        self.assertEqual(platform.call_args.args[2]['instance_id'], 'inst-trusted')
        self.assertEqual(read_artifact(self.path)['solved'], ['q1'])
        for payload in [{'question_id': 'other', 'answer': 'ok'}, {'instance_id': 'other', 'question_id': 'q1', 'answer': 'x'}]:
            with self.assertRaises(agent_broker.BrokerError):
                self.broker.handle(self.token, 'submit', payload, platform, lambda: '')
        self.assertEqual(platform.call_count, 1)

    def test_expired_revoked_and_unknown_tokens_cannot_call(self):
        for token in ['', 'wrong']:
            with self.assertRaises(agent_broker.BrokerError):
                self.broker.handle(token, 'llm', {}, Mock(), Mock())
        self.broker.grants[self.token]['deadline'] = 0
        with self.assertRaises(agent_broker.BrokerError):
            self.broker.handle(self.token, 'llm', {}, Mock(), Mock())
        self.broker.revoke(self.token)
        self.assertFalse(self.broker.grants)

    def test_failed_model_calls_still_consume_fixed_budget(self):
        payload = {'messages': [{'role': 'user', 'content': 'x'}], 'max_tokens': 100}
        with patch.object(agent_broker, 'request_json', side_effect=OSError('unknown billing')) as request:
            for _ in range(2):
                with self.assertRaises(OSError):
                    self.broker.handle(self.token, 'llm', payload, Mock(), lambda: 'secret')
            with self.assertRaises(agent_broker.BrokerError):
                self.broker.handle(self.token, 'llm', payload, Mock(), lambda: 'secret')
        self.assertEqual(request.call_count, 2)

    def test_model_cannot_override_endpoint_model_or_output_cap(self):
        for payload in [{'messages': [], 'model': 'other'}, {'messages': [{'role': 'user', 'content': 'x'}], 'max_tokens': True}]:
            with self.assertRaises(agent_broker.BrokerError), patch.object(agent_broker, 'request_json') as request:
                self.broker.handle(self.token, 'llm', payload, Mock(), lambda: 'key')
            request.assert_not_called()

    def test_daily_budget_survives_broker_restart(self):
        ledger=self.root/'ledger.json'
        with patch.dict(os.environ,{'CORTEX_DAILY_MODEL_CALLS':'1'}):
            agent_broker.AgentBroker(ledger).reserve_daily_call()
            with self.assertRaises(agent_broker.BrokerError):
                agent_broker.AgentBroker(ledger).reserve_daily_call()

    def test_revoke_waits_for_inflight_receipt_writer(self):
        grant=self.broker.grants[self.token]
        grant['lock'].acquire()
        finished=threading.Event()
        thread=threading.Thread(target=lambda:(self.broker.revoke(self.token,wait=True),finished.set()))
        thread.start()
        self.assertFalse(finished.wait(.02))
        grant['lock'].release();thread.join(timeout=2)
        self.assertTrue(finished.is_set())


class RuntimeTests(unittest.TestCase):
    def test_state_lock_is_exclusive_and_releasable(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'lock'
            lock = StateLock(path)
            try:
                with self.assertRaises(RuntimeError): StateLock(path)
            finally: lock.close()
            StateLock(path).close()

    def test_artifact_limits_and_non_object(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'data'
            path.write_text('[]')
            with self.assertRaises(ValueError): read_artifact(path)
            path.write_text('{"large":"' + 'x' * 1000 + '"}')
            with self.assertRaises(ValueError): read_artifact(path, maximum=100)

    def test_malformed_blackboard_cannot_turn_success_into_gateway_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td)
            atomic_json(root/'blackboard.json',{'findings':{},'credentials':False,'hints':7})
            self.assertEqual(gateway._digest_blackboard(root)['findings'],[])

    def test_lesson_evidence_and_counter_rollback_together(self):
        with tempfile.TemporaryDirectory() as td:
            cx = Cortex(str(Path(td) / 'db'))
            try:
                lid = cx.upsert_lesson('jwt', 'method', 'harvested', 'C1')
                cx.conn.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON cortex_lesson BEGIN SELECT RAISE(ABORT,'test'); END")
                with self.assertRaises(Exception): cx.upsert_lesson('jwt', 'method', 'harvested', 'C2')
                self.assertEqual(cx.lesson(lid)['sample_count'], 1)
                self.assertEqual(cx.conn.execute('SELECT COUNT(*) FROM cortex_lesson_evidence').fetchone()[0], 1)
            finally: cx.close()

    def test_retention_preserves_active_and_pending_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = {}
            for jid, state in [('job-old', 'done'), ('job-live', 'running'), ('job-pending', 'failed')]:
                run = root / 'C1' / jid
                run.mkdir(parents=True)
                (run / 'log').write_text('x')
                jobs[jid] = {'id': jid, 'challenge_id': 'C1', 'state': state, 'finished_ts': 1}
            atomic_json(root / '.instances' / 'job-pending.json', {'instance_id': 'i1'})
            with patch.multiple(gateway, RUNS_DIR=root, jobs=jobs), patch.object(gateway, 'save_jobs'):
                gateway.prune_history(now=2_000_000)
            self.assertFalse((root / 'C1' / 'job-old').exists())
            self.assertTrue((root / 'C1' / 'job-live' / 'log').exists())
            self.assertTrue((root / 'C1' / 'job-pending' / 'log').exists())

    def test_redirect_does_not_forward_credentials(self):
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers.get('Authorization')))
                self.send_response(302)
                self.send_header('Location', '/destination')
                self.end_headers()
            def log_message(self, *args): pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        try:
            with self.assertRaises(urllib.error.HTTPError):
                request_json(f'http://127.0.0.1:{server.server_port}/start', 'private')
            self.assertEqual(len(calls), 1)
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_generated_shell_does_not_inherit_service_credentials(self):
        with tempfile.TemporaryDirectory() as td, patch.object(agent, 'WORK_DIR', Path(td)), patch.dict(os.environ, {'CTFY_TOKEN': 'private', 'CORTEX_AGENT_TOKEN': 'capability', 'CTFY_WORKER_MODE': '1'}):
            command = 'echo shell-ok'
            launches = []
            real_popen = agent.subprocess.Popen
            def capture_launch(*args, **kwargs):
                launches.append((args, kwargs.copy()))
                return real_popen(*args, **kwargs)
            with patch.object(agent.subprocess, 'Popen', side_effect=capture_launch):
                self.assertIn('shell-ok', agent.run_bash(command, 2))
            shell_env = next(kwargs['env'] for args, kwargs in launches
                             if args and isinstance(args[0], list)
                             and args[0][-1] == command)
            self.assertNotIn('CTFY_TOKEN', shell_env)
            self.assertNotIn('CORTEX_AGENT_TOKEN', shell_env)

    def test_prompt_uses_launcher_supplied_target_services(self):
        prompt=agent.build_system_prompt({'target_instance':'i1','attack_surface':{'services':[{'host':'target.internal','port':8080}]}},{},{})
        self.assertIn('target.internal',prompt)
        self.assertNotIn('$CTFY_TOKEN',prompt)

    def test_prompt_surfaces_the_router_mission_and_dossier(self):
        prompt=agent.build_system_prompt({
            'challenge':{'id':'C1','description':'demo'},
            'router_mission':{'hypothesis':'Map the web surface first.',
                              'technique':'web-surface:surface-map'},
            'dossier':{'confirmed_facts':['login exists'],
                       'ruled_out':['no robots.txt'],
                       'avoid_repeating':['blind sqli']},
        },{},{})
        self.assertIn('Router mission',prompt)
        self.assertIn('Map the web surface first.',prompt)
        self.assertIn('login exists',prompt)
        self.assertIn('blind sqli',prompt)


if __name__ == '__main__':
    unittest.main()
