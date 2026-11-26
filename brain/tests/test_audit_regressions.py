import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from aovs.sandbox import run_python
from aovs.champion import champion_request
from aovs.ctfy import ctfy_request
from aovs.util import AppError


class IsolationTests(unittest.TestCase):
    def test_no_docker_never_starts_same_user_python(self):
        with patch('aovs.sandbox.shutil.which', return_value=None), patch('aovs.sandbox.subprocess.Popen') as proc:
            with self.assertRaises(AppError) as caught:
                run_python(MagicMock(), 'R1', 'print(1)')
            self.assertEqual(caught.exception.code, 'sandbox_unavailable')
            proc.assert_not_called()

    def test_container_has_only_readonly_bundle_no_host_network_or_secrets(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tools = MagicMock()
            tools.store.run.return_value = {'project_id': 'P1'}
            tools.workspace.files.return_value = []
            tools.workspace.root.return_value = Path(td)
            proc = MagicMock()
            proc.poll.return_value = 0
            proc.returncode = 0
            with patch('aovs.sandbox.shutil.which', return_value='docker'), \
                    patch('aovs.sandbox.subprocess.run') as run, \
                    patch('aovs.sandbox.subprocess.Popen', return_value=proc) as launch:
                run.return_value.returncode = 0
                result = run_python(tools, 'R1', 'print(1)')
            cmd = launch.call_args.args[0]
            for flag in ['--network=none', '--read-only', '--user=65534:65534', '--cap-drop=ALL', '--pull=never']:
                self.assertIn(flag, cmd)
            self.assertEqual(cmd.count('--mount'), 1)
            self.assertIn('readonly', cmd[cmd.index('--mount')+1])
            self.assertEqual(run.call_args.args[0][1:3], ['rm', '-f'])
            self.assertEqual(result['exit_code'], 0)


class ProtocolTests(unittest.TestCase):
    def test_package_token_cost_is_computed_once(self):
        from aovs.retrieval import select_packages
        packages=[{'id':str(i),'body':{'i':i},'score':i,'mandatory':False,'terms':[str(i)]} for i in range(50)]
        size=MagicMock(return_value=10)
        chosen,omitted,_=select_packages(packages,1000,size)
        self.assertEqual(len(chosen),50)
        self.assertFalse(omitted)
        self.assertEqual(size.call_count,50)
    def test_provider_malformed_envelopes_are_protocol_errors(self):
        from aovs.providers import parse_result, _usage
        for protocol, data in [('responses', []), ('responses', {'status':'completed','output':[1]}),
                               ('chat', {'choices':[1]}), ('chat', {'choices':[{'finish_reason':'stop','message':{'tool_calls':[1]}}]})]:
            with self.assertRaises(AppError) as caught:parse_result(protocol, data)
            self.assertEqual(caught.exception.code,'protocol')
        self.assertEqual(_usage({'usage':{'input_tokens':True,'output_tokens':-1}}),(None,None))
    def test_malformed_json_is_protocol_error_for_both_clients(self):
        conn = MagicMock()
        conn.getresponse.return_value.status = 200
        conn.getresponse.return_value.read.return_value = b'{broken'
        with patch('http.client.HTTPConnection', return_value=conn):
            for call in [lambda: champion_request('http://127.0.0.1', 'token', 'GET', '/health'),
                         lambda: ctfy_request({'base_url': 'http://127.0.0.1'}, 'token', 'GET', '/api/v1/me')]:
                with self.assertRaises(AppError) as caught:
                    call()
                self.assertEqual(caught.exception.code, 'protocol')

    def test_gateway_rejects_base_path_instead_of_silently_dropping_it(self):
        with self.assertRaises(AppError):
            champion_request('http://127.0.0.1/hidden', 'token', 'GET', '/health')


class RemoteAcceptanceTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from aovs.service import Workbench
        self.tmp=tempfile.TemporaryDirectory()
        self.w=Workbench(Path(self.tmp.name),lock=False)
        self.pid=self.w.store.create_project('remote test')['id']
        self.rid=self.w.store.create_run(self.pid,'verify',['demo'])['id']
        self.w.store.update_run(self.rid,status='paused')
        (self.w.workspace.root(self.pid)/'hello.py').write_text('answer=42',encoding='utf-8')

    def tearDown(self):
        self.w.close();self.tmp.cleanup()

    def test_workspace_tests_use_gateway_with_approved_snapshot(self):
        import os
        payload=self.w.workspace.request_tests(self.rid,'test-remote')['payload']
        if isinstance(payload,str):payload=json.loads(payload)
        with patch.dict(os.environ,{'AOVS_EXECUTION_GATEWAY':'1'}), patch('aovs.sandbox.remote_python',return_value={
            'exit_code':0,'timed_out':False,'truncated':False,'output':'AOVS_TEST_COUNT=1'}) as remote:
            result=self.w.workspace._tests(self.pid,payload)
        self.assertEqual(result['observed_test_count'],1)
        self.assertEqual(remote.call_args.args[0]['hello.py'],b'answer=42')

    def test_protected_checks_and_submission_are_separate_in_gateway_snapshot(self):
        import os
        acceptance=self.w.workspace.acceptance
        suite=acceptance.install(self.pid,{'title':'checks','python_tests':{'test_x.py':'import unittest'}})
        payload=acceptance.request_docker(self.rid,suite['id'],'verify-remote')['payload']
        if isinstance(payload,str):payload=json.loads(payload)
        with patch.dict(os.environ,{'AOVS_EXECUTION_GATEWAY':'1'}), patch('aovs.sandbox.remote_python',return_value={
            'exit_code':0,'timed_out':False,'truncated':False,'output':'AOVS_TEST_COUNT=1'}) as remote:
            result=acceptance.docker(self.pid,self.rid,payload)
        self.assertTrue(result['passed'])
        self.assertEqual(set(remote.call_args.args[0]),{'submission/hello.py','checks/test_x.py'})

    def test_gateway_test_refuses_workspace_changed_after_approval(self):
        import os
        payload=self.w.workspace.request_tests(self.rid,'test-stale')['payload']
        if isinstance(payload,str):payload=json.loads(payload)
        (self.w.workspace.root(self.pid)/'hello.py').write_text('answer=0')
        with patch.dict(os.environ,{'AOVS_EXECUTION_GATEWAY':'1'}), patch('aovs.sandbox.remote_python') as remote:
            with self.assertRaises(AppError):self.w.workspace._tests(self.pid,payload)
        remote.assert_not_called()

    def test_context_rejected_by_final_budget_records_no_read_evidence(self):
        from aovs.context import ContextBuilder
        from aovs.config import DEFAULT_PROFILE
        source=self.w.store.add_source(self.pid,'test source','source evidence')
        ref={'source_id':source['id'],'start_line':1,'end_line':1,'sha':source['sha']}
        package={'id':'test','body':{'text':'source evidence'},'refs':[ref],'score':1,'mandatory':False,'terms':[]}
        def size(profile,request):
            return 10**6 if 'handoff_contract' in json.dumps(request) else 100
        with patch('aovs.context.count_request',side_effect=size), patch('aovs.context.evidence_packages',return_value=[package]), patch.object(self.w.store,'observe') as observe:
            with self.assertRaises(AppError):ContextBuilder(self.w.store).build(self.w.store.run(self.rid),DEFAULT_PROFILE,[])
        observe.assert_not_called()
