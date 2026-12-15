import os
import tempfile
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from adapters.ctf import champion_agent as agent
from adapters.ctf.cortex import Cortex
from adapters.ctf.http_support import request_json
from oi_core.storage.atomic import StateLock, read_artifact
from adapters.ctf.platform_receipts import record_submission


class ReceiptTests(unittest.TestCase):
    def test_receipts_require_boolean_success_and_all_questions(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'job-test.json'
            record_submission(path, 'q1', 'fake', {'correct': 'true'}, {'q1', 'q2'})
            self.assertFalse(read_artifact(path)['solved'])
            record_submission(path, 'q1', 'ok', {'correct': True}, {'q1', 'q2'})
            result = record_submission(path, 'q2', 'ok', {'status': 'already_solved'}, {'q1', 'q2'})
            self.assertTrue(result['fully_solved'])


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
